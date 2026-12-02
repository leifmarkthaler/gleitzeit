"""
Shared dependencies for FastAPI routes
"""

import redis.asyncio as aioredis


async def get_redis() -> aioredis.Redis:
    """The API's Redis connection (from app state)"""
    from .main import app
    return app.state.redis


async def get_sharding():
    """Get sharding configuration"""
    from .main import app
    return app.state.sharding
