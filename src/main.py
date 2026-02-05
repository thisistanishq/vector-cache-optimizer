import asyncio
import time
from contextlib import asynccontextmanager
from typing import Dict, List, Optional, Any, Tuple
from datetime import datetime

import uvicorn
import numpy as np
from fastapi import FastAPI, HTTPException, BackgroundTasks
from pydantic import BaseModel, validator
import structlog

from src.core.cache_engine import VectorCacheEngine
from src.core.errors import CacheError, CacheErrorType
from src.config.redis_config import RedisConfig
from src.ml.predictor import AccessPatternPredictor
from src.metrics.collector import MetricsCollector
from src.ml.trainer import ModelTrainer

# Configure structured logging
structlog.configure(
    processors=[
        structlog.stdlib.filter_by_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.UnicodeDecoder(),
        structlog.processors.JSONRenderer()
    ],
    context_class=dict,
    logger_factory=structlog.stdlib.LoggerFactory(),
    cache_logger_on_first_use=True,
)

logger = structlog.get_logger()

# --- API Models ---

class VectorQuery(BaseModel):
    """Vector query request model"""
    query_vector: List[float]
    top_k: int = 10
    similarity_threshold: float = 0.7
    
    @validator('query_vector')
    def validate_vector_dimensions(cls, v):
        if len(v) != 768:  # Standard embedding dimension
            raise ValueError('Vector must be 768 dimensions')
        return v
    
    @validator('top_k')
    def validate_top_k(cls, v):
        if v <= 0 or v > 100:
            raise ValueError('top_k must be between 1 and 100')
        return v

class VectorStore(BaseModel):
    """Vector storage request model"""
    key: str
    vector: List[float]
    metadata: Optional[Dict[str, Any]] = None
    ttl: Optional[int] = None
    
    @validator('vector')
    def validate_vector_dimensions(cls, v):
        if len(v) != 768:
            raise ValueError('Vector must be 768 dimensions')
        return v

# --- Global Components ---
cache_engine: Optional[VectorCacheEngine] = None
metrics_collector: Optional[MetricsCollector] = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager"""
    global cache_engine, metrics_collector
    
    logger.info("Starting vector cache optimizer service")
    
    # 1. Initialize Configuration
    redis_config = RedisConfig()

    # 2. Initialize Metrics
    metrics_collector = MetricsCollector(port=8001)
    await metrics_collector.start()
    
    # 3. Initialize ML Predictor
    predictor = AccessPatternPredictor()
    
    # 4. Initialize Cache Engine
    cache_engine = VectorCacheEngine(
        config=redis_config,
        predictor=predictor,
        metrics_collector=metrics_collector
    )
    
    await cache_engine.initialize()
    
    # 5. Initialize & Start Trainer
    trainer = ModelTrainer(predictor, cache_engine.redis_client)
    await trainer.start()
    
    logger.info("Service initialized successfully")
    
    yield
    
    # Shutdown
    logger.info("Shutting down service")
    if trainer:
        await trainer.stop()
    if metrics_collector:
        await metrics_collector.stop()

app = FastAPI(
    title="Vector Cache Optimizer",
    description="Intelligent embedding cache with ML-driven eviction policies",
    version="2.0.0",
    lifespan=lifespan
)

@app.get("/health")
async def health_check() -> Dict[str, str]:
    """Health check endpoint"""
    if not cache_engine:
        raise HTTPException(status_code=503, detail="Service not initialized")
    try:
        await cache_engine._ping_redis()
        return {"status": "healthy", "timestamp": datetime.utcnow().isoformat()}
    except Exception as e:
        logger.error("Health check failed", error=str(e))
        raise HTTPException(status_code=503, detail="Service unhealthy")

@app.get("/metrics")
async def get_metrics() -> Dict[str, Any]:
    """Get cache performance metrics"""
    if not metrics_collector:
        raise HTTPException(status_code=500, detail="Metrics collector not initialized")
    
    try:
        return {
            "metrics": metrics_collector.get_current_metrics(),
            "timestamp": datetime.utcnow().isoformat()
        }
    except Exception as e:
        logger.error("Failed to get metrics", error=str(e))
        raise HTTPException(status_code=500, detail=f"Metrics retrieval failed: {str(e)}")

@app.post("/vectors")
async def store_vector(vector_data: VectorStore, background_tasks: BackgroundTasks) -> Dict[str, Any]:
    """Store a vector embedding with optional metadata"""
    if not cache_engine:
        raise HTTPException(status_code=503, detail="Cache engine not initialized")
    
    try:
        vector_array = np.array(vector_data.vector, dtype=np.float32)
        
        success = await cache_engine.store_vector(
            key=vector_data.key,
            vector=vector_array,
            metadata=vector_data.metadata,
            ttl=vector_data.ttl
        )
        
        if not success:
            raise HTTPException(status_code=500, detail="Failed to store vector")
            
        return {
            "message": "Vector stored successfully",
            "key": vector_data.key,
            "dimension": len(vector_data.vector),
            "timestamp": datetime.utcnow().isoformat()
        }
        
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except CacheError as e:
        logger.error("Vector storage failed", key=vector_data.key, error=str(e))
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        logger.error("Unexpected error storing vector", key=vector_data.key, error=str(e))
        raise HTTPException(status_code=500, detail="Internal server error")

@app.get("/vectors/{key}")
async def get_vector(key: str) -> Dict[str, Any]:
    """Retrieve a vector embedding and metadata"""
    if not cache_engine:
        raise HTTPException(status_code=503, detail="Cache engine not initialized")
    
    try:
        result = await cache_engine.get_vector(key)
        
        if not result:
            raise HTTPException(status_code=404, detail="Vector not found")
        
        vector, metadata = result
        
        return {
            "key": key,
            "vector": vector.tolist(),
            "metadata": metadata,
            "dimension": len(vector),
            "timestamp": datetime.utcnow().isoformat()
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to retrieve vector", key=key, error=str(e))
        raise HTTPException(status_code=500, detail="Internal server error")

@app.post("/search")
async def similarity_search(query: VectorQuery) -> Dict[str, Any]:
    """Perform similarity search across cached vectors"""
    if not cache_engine:
        raise HTTPException(status_code=503, detail="Cache engine not initialized")
    
    try:
        query_vector = np.array(query.query_vector, dtype=np.float32)
        
        results = await cache_engine.similarity_search(
            query_vector=query_vector,
            top_k=query.top_k,
            threshold=query.similarity_threshold
        )
        
        return {
            "results": results,
            "query_dimension": len(query.query_vector),
            "total_results": len(results),
            "timestamp": datetime.utcnow().isoformat()
        }
        
    except Exception as e:
        logger.error("Similarity search failed", error=str(e))
        raise HTTPException(status_code=500, detail=f"Search failed: {str(e)}")

@app.delete("/vectors/{key}")
async def delete_vector(key: str) -> Dict[str, str]:
    """Delete a vector from cache"""
    if not cache_engine:
        raise HTTPException(status_code=503, detail="Cache engine not initialized")
    
    try:
        success = await cache_engine.delete_vector(key)
        
        if not success:
            raise HTTPException(status_code=404, detail="Vector not found")
        
        return {
            "message": "Vector deleted successfully",
            "key": key,
            "timestamp": datetime.utcnow().isoformat()
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to delete vector", key=key, error=str(e))
        raise HTTPException(status_code=500, detail="Internal server error")

@app.post("/evict")
async def trigger_eviction(background_tasks: BackgroundTasks) -> Dict[str, str]:
    """Manually trigger cache eviction process"""
    if not cache_engine:
        raise HTTPException(status_code=503, detail="Cache engine not initialized")
    
    try:
        # Trigger eviction for 10% of estimated cache size (simplified)
        background_tasks.add_task(cache_engine._trigger_eviction, 1024 * 1024 * 10) 
        
        return {
            "message": "Eviction process triggered",
            "timestamp": datetime.utcnow().isoformat()
        }
        
    except Exception as e:
        logger.error("Failed to trigger eviction", error=str(e))
        raise HTTPException(status_code=500, detail="Internal server error")

if __name__ == "__main__":
    uvicorn.run(
        "src.main:app",
        host="0.0.0.0",
        port=8000,
        log_config=None,
        access_log=False
    )