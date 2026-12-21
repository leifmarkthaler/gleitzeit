"""Cancel against retry, at the two Redis scripts that decide it, and seals of archived runs.

A task cancelled while it waits for a retry stays cancelled: the retry decision schedules nothing
over the cancel, and a retry timer that falls due puts nothing back in the queue. The archived
runs in tests/data were made and sealed by earlier code, before a seal named its input rules: they
still verify, and their decisions keep their verdicts.
"""

import asyncio
import copy
import json
import uuid
from pathlib import Path

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit import decisions
from gleitzeit.core import evidence
from gleitzeit.workers import retry_worker, timer_worker

DATA = Path(__file__).parent / "data"


def _archived_runs():
    runs = json.loads((DATA / "decision_contract1_archives.json").read_text())
    for name in ("decision_contract1_typed_archive.json", "decision_contract1_rank_archive.json"):
        loaded = json.loads((DATA / name).read_text())
        runs.extend(loaded if isinstance(loaded, list) else [loaded])
    return {m["name"]: m for m in runs}


async def _script(script, keys, args, setup):
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)
    try:
        await setup(r)
        result = await r.eval(script, len(keys), *keys, *args)
        return result, r
    except Exception:
        await r.aclose()
        raise


@pytest.mark.redis
@pytest.mark.parametrize("status, scheduled", [("cancelled", 0), ("failed", 1), ("completed", 0)])
def test_a_retry_decision_leaves_a_cancelled_task_alone(status, scheduled):
    tag = uuid.uuid4().hex
    task, timer, index, pending, seen = (f"test-retry:{tag}:{k}".encode()
                                         for k in ("task", "timer", "due", "pending", "seen"))

    async def go():
        async def setup(r):
            await r.hset(task, mapping={b"status": status.encode()})
        result, r = await _script(retry_worker._SCHEDULE_RETRY, [task, timer, index, pending, seen],
                                  [b"t", b"100", 1, b"", b"status", b"scheduled", b"timer_type", b"retry"], setup)
        try:
            return result, (await r.hget(task, b"status")).decode(), await r.exists(timer)
        finally:
            await r.delete(task, timer, index, pending, seen)
            await r.aclose()
    result, now, timer_exists = asyncio.run(go())
    assert result == scheduled
    if scheduled == 0:
        assert now == status and not timer_exists, "a retry was scheduled over a final status"


@pytest.mark.redis
@pytest.mark.parametrize("status, requeued", [("cancelled", 0), ("scheduled", 1), ("completed", 0)])
def test_a_due_retry_timer_never_requeues_a_cancelled_task(status, requeued):
    tag = uuid.uuid4().hex
    task, stream = f"test-retry:{tag}:task".encode(), f"test-retry:{tag}:ready".encode()

    async def go():
        async def setup(r):
            await r.hset(task, mapping={b"status": status.encode()})
        result, r = await _script(timer_worker._REQUEUE_RETRY, [task, stream],
                                  [b"workflow_id", b"wf", b"task_id", b"t"], setup)
        try:
            return result, (await r.hget(task, b"status")).decode(), await r.xlen(stream)
        finally:
            await r.delete(task, stream)
            await r.aclose()
    result, now, queued = asyncio.run(go())
    assert result == requeued
    if requeued == 0:
        assert now == status and queued == 0, "a final task went back into the queue"


@pytest.mark.redis
@pytest.mark.parametrize("name", sorted(_archived_runs()))
def test_an_archived_seal_still_verifies_under_its_own_rules(name):
    manifest = _archived_runs()[name]
    assert all("input_fingerprint" not in s["envelope"] for s in manifest["seals"])
    check = asyncio.run(evidence.verify(copy.deepcopy(manifest)))
    assert check["chain_verified"] and check["verified"], check.get("problems")


@pytest.mark.parametrize("name", sorted(_archived_runs()))
def test_an_archived_runs_decisions_keep_their_verdicts(name):
    manifest = _archived_runs()[name]
    before = json.dumps(manifest, sort_keys=True)
    report = asyncio.run(decisions.check(copy.deepcopy(manifest)))
    assert report["decisions"]
    print("ARCHIVED", name, {d["task"]: (d["verdict"], d.get("status")) for d in report["decisions"]})
    assert all(d["verdict"] in ("verified", "reused") for d in report["decisions"]), report
    assert json.dumps(manifest, sort_keys=True) == before
