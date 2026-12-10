"""
Stopping single workers: exact worker id, a command the worker acts on itself,
and `gleitzeit serve` not restarting a worker that was stopped on request.

Regression: POST /workers/stop matched names by substring - an empty name
stopped every Docker container on the machine and every Gleitzeit process.
"""

import asyncio
import json
import uuid
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis
from click.testing import CliRunner

from conftest import REDIS_URL
from gleitzeit.core.worker_commands import EXIT_STOPPED, command_key, send_worker_command
from gleitzeit.core.worker_registry import register as register_worker, unregister as unregister_worker


@pytest.fixture
async def registry():
    """A Redis client plus a helper registering fake workers (removed afterwards)."""
    client = aioredis.from_url(REDIS_URL)
    keys = []

    async def register(worker_type):
        worker_id = f"zz{uuid.uuid4().hex[:6]}_{worker_type}-0"
        await register_worker(client, worker_type, worker_id, {"worker_id": worker_id, "worker_type": worker_type})
        registered.append((worker_type, worker_id))
        keys.append(command_key(worker_id))
        return worker_id

    registered = []
    yield client, register
    for worker_type, worker_id in registered:
        await unregister_worker(client, worker_type, worker_id)
    if keys:
        await client.delete(*keys)
    await client.aclose()


@pytest.mark.redis
class TestSendWorkerCommand:

    async def test_stop_sends_command_to_exactly_that_worker(self, registry):
        client, register = registry
        worker_id = await register("timer")

        result = await send_worker_command(client, worker_id, "stop", "test")

        assert result["status"] == "sent" and result["worker_type"] == "timer"
        command = json.loads(await client.get(command_key(worker_id)))
        assert command["command"] == "stop" and command["reason"] == "test"
        assert 0 < await client.ttl(command_key(worker_id)) <= 60

    @pytest.mark.parametrize("worker_id", ["", "timer", "zz-does-not-exist-0"])
    async def test_no_exact_match_is_not_found(self, registry, worker_id):
        client, register = registry
        await register("timer")
        with pytest.raises(LookupError):
            await send_worker_command(client, worker_id, "stop")

    @pytest.mark.parametrize("worker_type", ["api", "ui"])
    async def test_api_and_ui_cannot_be_stopped(self, registry, worker_type):
        client, register = registry
        worker_id = await register(worker_type)
        with pytest.raises(ValueError, match="gleitzeit stop"):
            await send_worker_command(client, worker_id, "stop")
        assert await send_worker_command(client, worker_id, "restart")  # restart is fine

    async def test_unknown_command(self, registry):
        client, register = registry
        worker_id = await register("timer")
        with pytest.raises(ValueError):
            await send_worker_command(client, worker_id, "explode")


@pytest.mark.redis
def test_cli_reports_errors(registry):
    from gleitzeit.cli.main import cli

    result = CliRunner().invoke(cli, ["--redis-url", REDIS_URL, "worker", "stop", "zz-nope-0"])
    assert result.exit_code != 0 and "not found" in result.output


def test_cli_requires_a_worker_id():
    from gleitzeit.cli.main import cli

    result = CliRunner().invoke(cli, ["worker", "stop"])
    assert result.exit_code != 0 and "WORKER_ID" in result.output


async def test_stop_command_makes_worker_exit_with_stopped_code():
    from gleitzeit.workers.base import WorkerConfig
    from gleitzeit.workers.timer_worker import TimerWorker

    worker = TimerWorker(WorkerConfig(worker_type="timer", worker_id="timer-9", consumer_group="g"))
    worker.redis = AsyncMock()
    worker._running = True

    await worker._handle_stop_command({"reason": "test"})

    assert worker._running is False and worker.exit_code == EXIT_STOPPED
    key = worker.redis.hset.call_args.args[0]
    assert key == b"{shard:0}:worker:registry:timer:timer-9"   # the real registry entry


async def test_serve_does_not_restart_a_stopped_worker(monkeypatch):
    from test_serve_startup import _service_manager

    class Dead:
        processes = {}

        async def monitor_processes(self):
            return {"worker_timer-0": {"status": "dead", "exit_code": EXIT_STOPPED},
                    "worker_dependency-0": {"status": "dead", "exit_code": 1}}

    mgr = _service_manager()
    mgr.worker_specs = {"worker_timer-0": ({"worker_type": "timer"}, 0),
                        "worker_dependency-0": ({"worker_type": "dependency"}, 0)}
    mgr.process_manager = Dead()
    restarted = []

    async def fake_start_worker(config, index=0):
        restarted.append(config["worker_type"])

    mgr.start_worker = fake_start_worker

    async def one_poll(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", one_poll)
    with pytest.raises(asyncio.CancelledError):
        await mgr.monitor_loop()

    assert restarted == ["dependency"]   # the crashed one, not the stopped one


# --------------------------------------------------------------------------- draining

@pytest.mark.redis
async def test_a_stopping_worker_stays_alive_until_its_tasks_are_done():
    """Audit 0.5.6, E1: `worker stop` / `--restart` stopped the heartbeat at
    once; the registry entry expired while a task still ran, and another
    worker claimed the task and ran it a second time. The heartbeat now goes
    on - status `stopping` - until the running messages are done, and the
    worker still ends then."""
    from conftest import TEST_DB
    from gleitzeit.core.worker_registry import is_alive
    from gleitzeit.workers.base import BaseWorker, WorkerConfig

    stream = f"zz-drain-{uuid.uuid4().hex[:6]}"
    started, release = asyncio.Event(), asyncio.Event()

    class Slow(BaseWorker):
        async def on_initialize(self):
            pass

        def get_base_streams(self):
            return [stream]

        async def process_message(self, stream_name, message_id, data):
            started.set()
            await release.wait()                     # "the task runs" until the test lets it end
            return True

    worker_id = f"zzdrain-{uuid.uuid4().hex[:6]}"
    worker = Slow(WorkerConfig(worker_type="zzdrain", worker_id=worker_id, consumer_group=f"{stream}-group",
                               redis_url=f"{REDIS_URL}/{TEST_DB}", assigned_shards=[0],
                               block_timeout=200, heartbeat_interval=1))
    await worker.initialize()
    client = aioredis.from_url(f"{REDIS_URL}/{TEST_DB}")
    key = f"{{shard:0}}:worker:registry:zzdrain:{worker_id}".encode()
    try:
        running = asyncio.create_task(worker.run())
        await asyncio.sleep(0.5)                     # the group exists, the worker reads
        await client.xadd(f"{{shard:0}}:{stream}".encode(), {b"x": b"1"})
        await asyncio.wait_for(started.wait(), 10)

        await worker._handle_stop_command({"reason": "test"})
        await asyncio.sleep(1.2)                     # a heartbeat that was due anyway has passed
        await client.expire(key, 3)                  # the entry ends unless a heartbeat renews it
        await asyncio.sleep(4)                       # the task still runs
        assert not running.done(), "the worker ended with a task still running"
        assert await is_alive(client, "zzdrain", worker_id), "no heartbeat while draining - taken for dead"
        assert await client.ttl(key) > 10            # renewed to the full 60 s
        assert (await client.hget(key, b"status")) == b"stopping"

        release.set()                                # the task ends - so does the worker
        await asyncio.wait_for(running, 15)
        assert worker.exit_code == EXIT_STOPPED
    finally:
        release.set()
        if not running.done():
            running.cancel()
        await unregister_worker(client, "zzdrain", worker_id)
        await client.delete(f"{{shard:0}}:{stream}".encode(), command_key(worker_id))
        await client.aclose()
