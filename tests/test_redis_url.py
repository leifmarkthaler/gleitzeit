"""Workers connect with the whole Redis URL: user, password, database, TLS.

They used to keep only host:port of it - a Redis with a password, another
database than 0 or rediss:// (TLS) could not be used.
"""

import pytest
from redis.asyncio.connection import SSLConnection

from gleitzeit.core.redis_cluster import GleitzeitRedisCluster, RedisConfig, redis_node


async def _connection_kwargs(**kw):
    cluster = GleitzeitRedisCluster(**kw)
    client = await cluster.initialize()          # no connection is opened until a command
    try:
        return client.connection_pool.connection_kwargs, client.connection_pool.connection_class
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_credentials_and_database_reach_the_client():
    kwargs, _ = await _connection_kwargs(redis_url="redis://alice:s3cret@redis.example:6380/3")
    assert (kwargs["host"], kwargs["port"]) == ("redis.example", 6380)
    assert (kwargs["username"], kwargs["password"], kwargs["db"]) == ("alice", "s3cret", 3)
    assert kwargs["socket_timeout"] == 30            # the other settings still apply


@pytest.mark.asyncio
async def test_rediss_uses_tls_and_the_port_defaults_to_6379():
    kwargs, connection_class = await _connection_kwargs(redis_url="rediss://:pw@redis.example")
    assert issubclass(connection_class, SSLConnection)
    assert (kwargs.get("port", 6379), kwargs["password"]) == (6379, "pw")


@pytest.mark.asyncio
async def test_from_env_keeps_the_url(monkeypatch):
    # serve sets both for its workers; REDIS_CLUSTER_NODES is only host:port
    monkeypatch.setenv("REDIS_URL", "redis://:pw@localhost:6379/15")
    monkeypatch.setenv("REDIS_CLUSTER_NODES", "localhost:6379")
    config = RedisConfig.from_env()
    assert config.url == "redis://:pw@localhost:6379/15"
    kwargs, _ = await _connection_kwargs(config=config)
    assert (kwargs["password"], kwargs["db"]) == ("pw", 15)


def test_redis_node_drops_credentials():
    assert redis_node("redis://alice:s3cret@redis.example:6380/3") == "redis.example:6380"
    assert redis_node("rediss://redis.example") == "redis.example:6379"
    with pytest.raises(ValueError):
        redis_node("http://example.com")
