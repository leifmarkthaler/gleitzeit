"""The workers' Redis client must wait longer than their blocking reads.

With redis-py 8.x a client without socket_timeout fails every XREADGROUP that
blocks as long as the read (5 s) with "Timeout reading from ...". The setting
existed but was never passed to the client (only redis-py 6.4, pinned in
uv.lock, hid it - `pip install gleitzeit` gets the newest redis-py).
"""

import pytest

from conftest import REDIS_URL
from gleitzeit.core.redis_cluster import GleitzeitRedisCluster
from gleitzeit.workers.base import WorkerConfig

pytestmark = pytest.mark.redis


async def test_worker_client_waits_longer_than_blocking_reads():
    cluster = GleitzeitRedisCluster(redis_url=REDIS_URL)
    client = await cluster.initialize()
    try:
        timeout = client.connection_pool.connection_kwargs.get("socket_timeout")
        block_seconds = WorkerConfig(worker_type="t", worker_id="t", consumer_group="g").block_timeout / 1000
        assert timeout is not None and timeout > block_seconds * 2
    finally:
        await client.aclose()
