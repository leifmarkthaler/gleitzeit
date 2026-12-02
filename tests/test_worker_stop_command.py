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
