import pytest
import asyncio
import numpy as np
from typing import AsyncGenerator
from fastapi.testclient import TestClient
from src.main import app
from src.core.cache_engine import VectorCacheEngine
from src.ml.predictor import AccessPatternPredictor
from src.metrics.collector import MetricsCollector
from src.config.redis_config import RedisConfig
import fakeredis.aioredis

@pytest.fixture(scope="session")
def event_loop():
    """Create an instance of the default event loop for each test case."""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()

@pytest.fixture
async def mock_redis():
    """Create a fake redis client."""
    client = fakeredis.aioredis.FakeRedis(decode_responses=False)
    yield client
    await client.close()

@pytest.fixture
def redis_config():
    return RedisConfig(
        host="localhost",
        port=6379,
        db=0
    )

@pytest.fixture
def predictor():
    return AccessPatternPredictor()

@pytest.fixture
def metrics_collector():
    return MetricsCollector(port=8002) # Different port for tests

@pytest.fixture
async def cache_engine(mock_redis, redis_config, predictor, metrics_collector):
    engine = VectorCacheEngine(
        config=redis_config,
        predictor=predictor,
        metrics_collector=metrics_collector
    )
    # Inject mock redis
    engine.redis_client = mock_redis
    return engine

@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c

@pytest.fixture
def sample_vector():
    return np.random.rand(768).astype(np.float32)
