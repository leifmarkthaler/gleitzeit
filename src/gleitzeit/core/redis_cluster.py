"""
The Redis client of Gleitzeit's workers - one Redis (with its URL's
credentials, database and TLS).

Redis Cluster is not supported yet - planned for a later release. The keys
are laid out for it already: a run's keys carry a hash tag (`{shard:N}`), so
they would share a cluster slot and its Lua scripts and transactions keep
working. (A multi-node branch here was never reachable or tested - removed
in 0.5.6.)
"""

import os
import logging
from typing import Dict, List, Optional, Any, Union
from dataclasses import dataclass
import redis.asyncio as aioredis

logger = logging.getLogger(__name__)


def _node_of(redis_url: str) -> Dict[str, Any]:
    """{"host", "port"} of a redis:// / rediss:// / unix:// URL (port 6379 if not given)."""
    import urllib.parse
    parsed = urllib.parse.urlparse(redis_url)
    if parsed.scheme not in ("redis", "rediss", "unix") or not (parsed.hostname or parsed.path):
        raise ValueError(f"Invalid Redis URL: {redis_url}")
    return {"host": parsed.hostname or "localhost", "port": parsed.port or 6379}


def redis_node(redis_url: str) -> str:
    """host:port of a Redis URL - without credentials (for logs)."""
    node = _node_of(redis_url)
    return f"{node['host']}:{node['port']}"


@dataclass
class RedisConfig:
    """How to reach Redis: `cluster_nodes` holds its one node (host, port)."""
    cluster_nodes: List[Dict[str, Any]]
    max_connections_per_node: int = 50
    socket_keepalive: bool = True
    decode_responses: bool = False
    skip_full_coverage_check: bool = False
    socket_connect_timeout: int = 5
    # Must be well above the longest blocking command: workers XREADGROUP with
    # block_timeout (5s by default). With socket_timeout == block time the read
    # races the server's reply and fails with "Timeout reading from ..." on
    # every idle poll (seen with redis-py 8.x).
    socket_timeout: int = 30
    retry_on_timeout: bool = True
    health_check_interval: int = 30
    # The full Redis URL of a single node: kept so its username, password,
    # database and rediss:// (TLS) reach the client (only host:port did once)
    url: Optional[str] = None

    @classmethod
    def from_env(cls) -> 'RedisConfig':
        """From REDIS_URL, else the configuration file - the whole URL
        (credentials, database, TLS), not only host:port."""
        redis_url = os.getenv("REDIS_URL")
        if not redis_url:
            from ..core.config_manager import ConfigurationManager
            config_manager = ConfigurationManager(os.environ.get('GLEITZEIT_CONFIG', 'gleitzeit.yaml'), {})
            redis_url = config_manager.get_redis_url()
        return cls(
            cluster_nodes=[_node_of(redis_url)],
            url=redis_url,
            max_connections_per_node=int(os.getenv("REDIS_MAX_CONNECTIONS", "50")),
            socket_keepalive=os.getenv("REDIS_KEEPALIVE", "true").lower() == "true",
            decode_responses=False,  # Always use bytes for Gleitzeit
            health_check_interval=int(os.getenv("REDIS_HEALTH_CHECK_INTERVAL", "30"))
        )


class GleitzeitRedisCluster:
    """The Redis client of a worker: one Redis node (Redis Cluster - planned,
    see the module). Proxies every command to redis-py's client."""

    def __init__(self, config: RedisConfig = None, redis_url: str = None):
        """
        The client for `redis_url` (else `config`, else REDIS_URL / the
        configuration file).

        Args:
            config: Redis configuration (optional override)
            redis_url: Redis URL to use (optional override, e.g. from environment)
        """
        if redis_url:
            self.config = RedisConfig(cluster_nodes=[_node_of(redis_url)], decode_responses=False,
                                      url=redis_url)
        elif config:
            self.config = config
        else:
            # ALWAYS use from_env which uses ConfigurationManager
            self.config = RedisConfig.from_env()

        self.client: Optional[aioredis.Redis] = None
        self._initialized = False

    async def initialize(self):
        """Connect (once) and return the client."""
        if self._initialized:
            return self.client
        node = self.config.cluster_nodes[0]
        self.client = await aioredis.from_url(
            self.config.url or f"redis://{node['host']}:{node['port']}",
            decode_responses=self.config.decode_responses,
            socket_keepalive=self.config.socket_keepalive,
            socket_connect_timeout=self.config.socket_connect_timeout,
            # passed on: it used to be set here but never given to the
            # client, so redis-py 8.x timed out every blocking XREADGROUP
            socket_timeout=self.config.socket_timeout,
            max_connections=self.config.max_connections_per_node,
        )
        logger.info(f"Redis initialized at {node['host']}:{node['port']}")
        self._initialized = True
        return self.client

    async def close(self):
        """Close all connections"""
        if self.client:
            await self.client.close()
            await self.client.connection_pool.disconnect()
            self._initialized = False
            logger.info("Redis connections closed")

    def pipeline(self, transaction: bool = False):
        """
        Create a pipeline for batch operations.

        (For Redis Cluster, later: a transaction's keys must share a hash
        slot - the {shard:N} key format.)
        """
        if not self._initialized:
            raise RuntimeError("Redis client not initialized. Call initialize() first")
        return self.client.pipeline(transaction=transaction)

    async def execute_lua(self, script: str, keys: List[str], args: List[Any] = None):
        """
        Run a Lua script. (For Redis Cluster, later: its keys must share a
        hash slot - the {shard:N} key format.)
        """
        if not self._initialized:
            raise RuntimeError("Redis client not initialized. Call initialize() first")

        return await self.client.eval(script, len(keys), *keys, *(args or []))

    async def healthcheck(self) -> bool:
        """Check Redis health"""
        try:
            await self.client.ping()
            return True
        except Exception as e:
            logger.error(f"Health check failed: {e}")
            return False

    # Proxy all Redis commands to the client
    def __getattr__(self, name):
        """Proxy all other attributes to the underlying client"""
        if not self._initialized:
            raise RuntimeError("Redis client not initialized. Call initialize() first")
        return getattr(self.client, name)


# Global cluster instance for convenience
_global_cluster: Optional[GleitzeitRedisCluster] = None


async def get_redis_cluster() -> GleitzeitRedisCluster:
    """
    Get or create the global Redis cluster instance.

    Returns:
        Initialized GleitzeitRedisCluster instance
    """
    global _global_cluster
    if _global_cluster is None:
        _global_cluster = GleitzeitRedisCluster()
        await _global_cluster.initialize()
    return _global_cluster


async def close_redis_cluster():
    """Close the global Redis cluster instance"""
    global _global_cluster
    if _global_cluster:
        await _global_cluster.close()
        _global_cluster = None