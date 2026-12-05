import logging
from typing import Optional
import redis as sync_redis
from redis.asyncio import Redis, ConnectionPool
from redis.exceptions import ConnectionError, TimeoutError
from app.core.config import settings

logger = logging.getLogger("TaskFlowRedis")

# Global Redis Async Connection Pool
pool = ConnectionPool(
    host=settings.REDIS_HOST,
    port=settings.REDIS_PORT,
    db=settings.REDIS_DB,
    password=settings.REDIS_PASSWORD or None,
    decode_responses=True,
    max_connections=50,
    socket_timeout=5.0,
    socket_connect_timeout=5.0,
    retry_on_timeout=True
)

async def get_redis() -> Redis:
    """FastAPI dependency for async Redis client."""
    return Redis(connection_pool=pool)

def get_async_redis_client() -> Redis:
    """Create a standalone async Redis client using the shared pool."""
    return Redis(connection_pool=pool)

def get_sync_redis_client() -> sync_redis.Redis:
    """Create a synchronous Redis client for worker daemons."""
    return sync_redis.Redis(
        host=settings.REDIS_HOST,
        port=settings.REDIS_PORT,
        db=settings.REDIS_DB,
        password=settings.REDIS_PASSWORD or None,
        decode_responses=True,
        socket_timeout=5.0,
        socket_connect_timeout=5.0,
        retry_on_timeout=True,
    )

async def ping_redis(client: Redis) -> bool:
    """Helper method to verify active Redis connectivity."""
    try:
        return await client.ping()
    except (ConnectionError, TimeoutError) as e:
        logger.warning(f"Redis connectivity check failed: {e}")
        return False
