"""
M91-15 (GPT-127): signal entries written by v0.5.9 (no expiry of their own) after the upgrade.
Under v0.5.9's rules such an entry expired with its registry entry: once that is gone it never
wins over a fresh payload; while it is still announced it is delivered as before.
The old producer is v0.5.9's core/signals.py, unchanged (tests/v059_signals.py).
"""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from test_auditor2_progress import REDIS_URL, TEST_DB, redis, sh, signals, SignalWorker, worker, register, sweep, state


def _v059():
    spec = importlib.util.spec_from_file_location("gleitzeit.core._v059_signals_upgrade",
                                                  Path(__file__).with_name("v059_signals.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _received(r, wf, task):
    return json.loads(await r.hget(sh.get_task_key(task, wf), "result"))["payload"]["seq"]


@pytest.mark.redis
async def test_a_still_valid_old_entry_is_delivered():
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    wf = "workflow-upgrade-valid"
    try:
        await r.hset(sh.get_workflow_key("state", wf), "status", "running")
        sw = worker(SignalWorker, "signal", r)
        assert await _v059().deliver(r, wf, "wanted", {"seq": 1}, registry_ttl=60)
        await sweep(sw)
        await register(r, wf, "waiter")
        await sweep(sw)
        assert await state(r, wf, "waiter") == b"completed"
        assert await _received(r, wf, "waiter") == 1
    finally:
        await r.aclose()


@pytest.mark.redis
@pytest.mark.parametrize("swept", [True, False])
async def test_an_expired_old_entry_never_beats_a_fresh_payload(swept):
    """`swept`: the SignalWorker noticed the expiry before the new signal (else only the new send)."""
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    wf = f"workflow-upgrade-expired-{int(swept)}"
    key = f"signal:registry:{wf}:wanted"
    try:
        await r.hset(sh.get_workflow_key("state", wf), "status", "running")
        sw = worker(SignalWorker, "signal", r)
        assert await _v059().deliver(r, wf, "wanted", {"seq": 1}, registry_ttl=1)
        for _ in range(60):
            if not await r.exists(key):
                break
            await asyncio.sleep(.05)
        assert not await r.exists(key)
        if swept:
            await sweep(sw)
        assert await signals.deliver(r, wf, "wanted", {"seq": 2}, registry_ttl=60)
        await register(r, wf, "waiter")
        await sweep(sw)
        assert await _received(r, wf, "waiter") == 2
    finally:
        await r.aclose()
