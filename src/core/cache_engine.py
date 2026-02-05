"""Core cache engine with ML-driven eviction and intelligent prefetching."""

import asyncio
import logging
import json
import pickle
import time
from typing import Optional, Dict, Any, List, Tuple
from datetime import datetime, timedelta
import uuid

import numpy as np
import redis.asyncio as redis
from dataclasses import dataclass, asdict

from .errors import (
    CacheError, 
    ValidationError, 
    CacheErrorType, 
    ConnectionError, 
    SerializationError, 
    MemoryPressureError
)
from .circuit_breaker import CircuitBreaker, CircuitBreakerConfig
from .retry import with_retry, RetryConfig
from .ttl_optimizer import TTLOptimizer
from ..ml.predictor import AccessPatternPredictor, EmbeddingFeatures
from ..config.redis_config import RedisConfig
from ..metrics.collector import MetricsCollector
from .index import QuantizedIndex

logger = logging.getLogger(__name__)

@dataclass
class CacheEntry:
    """Cache entry with metadata for ML optimization."""
    key: str
    vector: np.ndarray
    metadata: Dict[str, Any]
    created_at: float
    last_accessed: float
    access_count: int
    ttl: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "vector": self.vector.tobytes(),
            "dtype": str(self.vector.dtype),
            "shape": self.vector.shape,
            "metadata": self.metadata,
            "created_at": self.created_at,
            "last_accessed": self.last_accessed,
            "access_count": self.access_count,
            "ttl": self.ttl
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'CacheEntry':
        vector = np.frombuffer(data['vector'], dtype=data['dtype']).reshape(data['shape'])
        return cls(
            key=data['key'],
            vector=vector,
            metadata=data['metadata'],
            created_at=data['created_at'],
            last_accessed=data['last_accessed'],
            access_count=data['access_count'],
            ttl=data['ttl']
        )

class VectorCacheEngine:
    """Intelligent cache engine with ML-driven optimization."""
    
    def __init__(
        self, 
        config: RedisConfig, 
        predictor: AccessPatternPredictor,
        metrics_collector: Optional[MetricsCollector] = None
    ):
        self.config = config
        self.predictor = predictor
        self.metrics = metrics_collector
        self.redis_client: Optional[redis.Redis] = None
        self.ttl_optimizer = TTLOptimizer()
        
        # New: In-memory Quantized Index
        self.index = QuantizedIndex()
        
        # Circuit breaker for Redis operations
        self.circuit_breaker = CircuitBreaker(
            CircuitBreakerConfig(
                failure_threshold=5,
                recovery_timeout=30.0,
                expected_exception=redis.RedisError
            )
        )
        
        # Retry configuration
        self.retry_config = RetryConfig(
            max_attempts=3,
            base_delay=0.1,
            max_delay=1.0
        )

    async def initialize(self) -> None:
        """Initialize Redis connection pool and rebuild index."""
        try:
            self.redis_client = redis.Redis(
                host=self.config.host,
                port=self.config.port,
                db=self.config.db,
                password=self.config.password,
                max_connections=self.config.max_connections,
                retry_on_timeout=True,
                socket_connect_timeout=self.config.socket_connect_timeout,
                socket_timeout=self.config.socket_timeout
            )
            
            # Test connection
            await self._ping_redis()
            
            # Rebuild index from Redis on startup (in background to not block startup)
            asyncio.create_task(self._rebuild_index())
            
            logger.info("Cache engine initialized successfully")
            
        except Exception as e:
            logger.error(f"Failed to initialize cache engine: {e}")
            if self.metrics:
                self.metrics.record_cache_eviction("initialization_failure") 
            raise CacheError("Cache initialization failed", CacheErrorType.CONNECTION_FAILED, metrics_collector=self.metrics) from e
    
    async def _rebuild_index(self):
        """Rebuild in-memory index from Redis keys."""
        try:
            keys = await self.redis_client.keys("vector:*")
            for key in keys:
                data = await self.redis_client.get(key)
                if data:
                    try:
                        entry = CacheEntry.from_dict(pickle.loads(data))
                        self.index.add(entry.key, entry.vector)
                    except:
                        pass
            logger.info(f"Index rebuilt with {len(keys)} items")
        except Exception as e:
            logger.error(f"Failed to rebuild index: {e}")

    @with_retry(RetryConfig(max_attempts=3), None)
    async def _ping_redis(self) -> None:
        """Test Redis connection."""
        if not self.redis_client:
            raise CacheError("Redis client not initialized", CacheErrorType.CONNECTION_FAILED, metrics_collector=self.metrics)
        await self.redis_client.ping()

    async def store_vector(
        self, 
        key: str, 
        vector: np.ndarray, 
        metadata: Optional[Dict[str, Any]] = None,
        ttl: Optional[int] = None
    ) -> bool:
        """Store vector with ML-driven optimization."""
        start_time = time.time()
        try:
            if not self.redis_client:
                raise ConnectionError("Redis client not initialized", key, self.metrics)

            # 1. Update In-Memory Index first (fast)
            self.index.add(key, vector)

            # 2. Calculate optimal TTL if not provided
            if ttl is None:
                ttl = self.ttl_optimizer.calculate_optimal_ttl(key)
            
            # 3. Prepare entry
            entry = CacheEntry(
                key=key,
                vector=vector,
                metadata=metadata or {},
                created_at=time.time(),
                last_accessed=time.time(),
                access_count=1,
                ttl=ttl
            )
            
            # 4. Serialize
            try:
                serialized_data = pickle.dumps(entry.to_dict())
            except Exception as e:
                raise SerializationError(f"Failed to serialize vector: {e}", key, self.metrics)

            # 5. Check memory pressure and evict if needed
            info = await self.redis_client.info('memory')
            used_memory = info.get('used_memory', 0)
            
            # 1GB limit default
            MAX_MEMORY = 1024 * 1024 * 1024 
            if used_memory > MAX_MEMORY * 0.9:
                 await self._trigger_eviction(required_space=len(serialized_data))

            # 6. Store in Redis
            await self.circuit_breaker.call(
                self.redis_client.setex,
                f"vector:{key}",
                ttl,
                serialized_data
            )
            
            # 7. Update metrics
            if self.metrics:
                self.metrics.record_cache_insertion()
                self.metrics.record_lookup_duration(time.time() - start_time, operation="store")
            
            return True

        except Exception as e:
            logger.error(f"Failed to store vector {key}: {e}")
            if isinstance(e, CacheError):
                raise
            raise CacheError(f"Storage failed: {e}", CacheErrorType.SERIALIZATION_ERROR, key, self.metrics) from e

    async def get_vector(self, key: str) -> Optional[Tuple[np.ndarray, Dict[str, Any]]]:
        """Retrieve vector and update access stats."""
        start_time = time.time()
        try:
            if not self.redis_client:
                raise ConnectionError("Redis client not initialized", key, self.metrics)

            data = await self.circuit_breaker.call(self.redis_client.get, f"vector:{key}")
            
            if not data:
                if self.metrics:
                    self.metrics.record_cache_miss()
                return None

            try:
                entry_dict = pickle.loads(data)
                entry = CacheEntry.from_dict(entry_dict)
            except Exception as e:
                raise SerializationError(f"Failed to deserialize vector: {e}", key, self.metrics)

            # Update access stats
            entry.last_accessed = time.time()
            entry.access_count += 1
            self.ttl_optimizer.record_access(key)
            
            # Predict next access pattern in background
            asyncio.create_task(self._update_prediction(entry))
            
            # Resave with updated stats
            new_ttl = self.ttl_optimizer.calculate_optimal_ttl(key)
            entry.ttl = new_ttl
            
            await self.circuit_breaker.call(
                self.redis_client.setex,
                f"vector:{key}",
                new_ttl,
                pickle.dumps(entry.to_dict())
            )

            if self.metrics:
                self.metrics.record_cache_hit()
                self.metrics.record_lookup_duration(time.time() - start_time, operation="get")

            return entry.vector, entry.metadata

        except Exception as e:
            logger.error(f"Failed to get vector {key}: {e}")
            if isinstance(e, CacheError):
                raise
            raise CacheError(f"Retrieval failed: {e}", CacheErrorType.CONNECTION_FAILED, key, self.metrics) from e

    async def similarity_search(
        self, 
        query_vector: np.ndarray, 
        top_k: int = 10, 
        threshold: float = 0.7
    ) -> List[Dict[str, Any]]:
        """Perform search using Quantized Index candidates + Redis fetch."""
        start_time = time.time()
        try:
            # 1. Use In-Memory Index for approximate search (Top-N * 10 candidates)
            candidates_k = top_k * 10
            index_results = self.index.search(query_vector, top_k=candidates_k)
            
            if not index_results:
                return []
            
            candidate_keys = [res[0] for res in index_results]
            
            # 2. Fetch full vectors for candidates from Redis (Pipeline this!)
            if not self.redis_client:
                 raise ConnectionError("Redis client not initialized", metrics_collector=self.metrics)
            
            # MGET usually works if cluster support is not needed, else use pipeline
            # Keys must be prefixed
            redis_keys = [f"vector:{k}" for k in candidate_keys]
            
            # Using pipeline for fetching candidates
            pipeline = self.redis_client.pipeline()
            for rk in redis_keys:
                pipeline.get(rk)
            results_data = await pipeline.execute()
            
            # 3. Re-rank with precise Cosine Similarity
            final_results = []
            for data in results_data:
                if not data:
                    continue
                try:
                    entry = CacheEntry.from_dict(pickle.loads(data))
                    similarity = self._cosine_similarity(query_vector, entry.vector)
                    
                    if similarity >= threshold:
                        final_results.append({
                            "key": entry.key,
                            "similarity": float(similarity),
                            "metadata": entry.metadata
                        })
                except:
                    continue
            
            final_results.sort(key=lambda x: x["similarity"], reverse=True)
            
            if self.metrics:
                self.metrics.record_lookup_duration(time.time() - start_time, operation="search")
                
            return final_results[:top_k]

        except Exception as e:
            logger.error(f"Search failed: {e}")
            raise CacheError(f"Search failed: {e}", CacheErrorType.CONNECTION_FAILED, metrics_collector=self.metrics) from e

    async def delete_vector(self, key: str) -> bool:
        """Delete vector from cache."""
        try:
            if not self.redis_client:
                raise ConnectionError("Redis client not initialized", key, self.metrics)
            
            # 1. Remove from Index
            self.index.remove(key)

            # 2. Delete from Redis
            result = await self.circuit_breaker.call(
                self.redis_client.delete, 
                f"vector:{key}"
            )
            
            if result == 0:
                return False
                
            # 3. Update stats
            if self.metrics:
                self.metrics.record_cache_eviction("manual_delete")
                
            return True
            
        except Exception as e:
            logger.error(f"Failed to delete vector {key}: {e}")
            raise CacheError(f"Deletion failed: {e}", CacheErrorType.CONNECTION_FAILED, key, self.metrics) from e

    def _cosine_similarity(self, vec1: np.ndarray, vec2: np.ndarray) -> float:
        norm1 = np.linalg.norm(vec1)
        norm2 = np.linalg.norm(vec2)
        if norm1 == 0 or norm2 == 0:
            return 0.0
        return np.dot(vec1, vec2) / (norm1 * norm2)

    async def _update_prediction(self, entry: CacheEntry) -> None:
        """Update ML model with access pattern."""
        try:
            features = EmbeddingFeatures(
                vector_id=entry.key,
                access_count_1h=entry.access_count,
                access_count_24h=entry.access_count,
                access_count_7d=entry.access_count, # Simplified
                time_since_creation=(time.time() - entry.created_at) / 3600,
                time_since_last_access=(time.time() - entry.last_accessed) / 3600,
                avg_access_interval=0.0,
                access_variance=0.0,
                vector_dimension=entry.vector.shape[0],
                memory_size_kb=entry.vector.nbytes / 1024,
                cache_hit_ratio=1.0,
                similar_vectors_accessed=0
            )
            await self.predictor.predict(features)
        except Exception as e:
            logger.warning(f"Failed to update prediction for {entry.key}: {e}")

    async def _trigger_eviction(self, required_space: int) -> None:
        """Evict items to free space."""
        # 1. Get all keys
        keys = await self.redis_client.keys("vector:*")
        
        candidates = []
        for key in keys:
            data = await self.redis_client.get(key)
            if data:
                entry = CacheEntry.from_dict(pickle.loads(data))
                candidates.append(entry)
        
        # 2. Score candidates using predictor
        scored_candidates = []
        for entry in candidates:
             features = EmbeddingFeatures(
                vector_id=entry.key,
                access_count_1h=entry.access_count, # Simplified
                access_count_24h=entry.access_count, # Simplified
                access_count_7d=entry.access_count, # Simplified
                time_since_creation=(time.time() - entry.created_at) / 3600,
                time_since_last_access=(time.time() - entry.last_accessed) / 3600,
                avg_access_interval=0.0,
                access_variance=0.0,
                vector_dimension=entry.vector.shape[0],
                memory_size_kb=entry.vector.nbytes / 1024,
                cache_hit_ratio=1.0,
                similar_vectors_accessed=0
            )
             try:
                 pred = await self.predictor.predict(features)
                 score = pred.eviction_priority
             except:
                 score = 0.5 
             
             scored_candidates.append((entry, score))
        
        # 3. Sort by eviction priority (descending)
        scored_candidates.sort(key=lambda x: x[1], reverse=True)
        
        # 4. Evict until space reclaimed
        freed = 0
        for entry, score in scored_candidates:
            if freed >= required_space:
                break
            
            await self.delete_vector(entry.key) # Reuse delete logic (removes from index too)
            freed += entry.vector.nbytes
            
            if self.metrics:
                self.metrics.record_cache_eviction("ml_policy")