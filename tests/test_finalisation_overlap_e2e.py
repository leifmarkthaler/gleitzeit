"""A small run starts while a large finished run is still being finalised, on one dependency worker.

When a run finishes, the dependency worker that finished it also computes its checks and its
evidence seal (archive.mark_finished), on the same event loop that dispatches every other run's
tasks. Finalising a large run used to keep that loop busy until the seal was written: a run
submitted meanwhile waited, with its tasks ready, until then.

Through `gleitzeit serve` in the isolated stack, with its one dependency worker: a large run - a map
whose every item is a four-step body of JSON validations - completes; a small run of three steps is
submitted the moment it does. The test records, from Redis, when the large run completed, when its
seal was written, and when each of the small run's steps started and completed, and requires the
small run's first step to have started before the large run's seal was written. The size is
GLEITZEIT_TEST_FINALISE_ITEMS (default 240 items, 961 tasks); the record is written to
GLEITZEIT_TEST_FINALISE_RECORD if set.
"""

import asyncio
import json
import os
import time
from datetime import datetime

import pytest
import redis.asyncio as aioredis

from conftest import API_URL, REDIS_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core.sharding import default_sharding as sh

pytestmark = pytest.mark.api

ITEMS = int(os.environ.get("GLEITZEIT_TEST_FINALISE_ITEMS", "240"))
RUN_TIMEOUT = int(os.environ.get("GLEITZEIT_TEST_FINALISE_TIMEOUT", "600"))
FINAL = ("completed", "failed", "cancelled")


def _check(name, data, deps=()):
    return {"name": name, "type": "json", "method": "json/validate", "depends_on": list(deps),
            "params": {"data": data, "schema": {"type": "object"}}}


def large(items):
    body = [_check("fetch", {"n": "${item}"}), _check("version", "${fetch.json}", ["fetch"]),
            _check("model", "${version.json}", ["version"]), _check("check", "${model.json}", ["model"])]
    return {"name": "finalise-large", "tasks": [{"name": "each", "map": list(range(items)),
                                                  "max_items": items, "tasks": body}]}


def small():
    return {"name": "finalise-small", "tasks": [
        _check("s1", {"step": 1}), _check("s2", "${s1.json}", ["s1"]), _check("s3", "${s2.json}", ["s2"])]}


def _text(v):
    return v.decode() if isinstance(v, bytes) else v


def _when(value):
    return datetime.fromisoformat(value).timestamp() if value else None


async def _state(r, run):
    raw = await r.hgetall(sh.get_workflow_key("state", run).encode())
    return {_text(k): _text(v) for k, v in raw.items()}


async def _steps(c, r, run):
    out = {}
    for t in await c.get_workflow_tasks(run):
        t = t if isinstance(t, dict) else t.__dict__
        raw = await r.hgetall(sh.get_task_key(t["task_id"], run).encode())
        task = {_text(k): _text(v) for k, v in raw.items()}
        out[t["name"]] = {"status": task.get("status"), "started_at": task.get("started_at") or task.get("executed_at"),
                          "completed_at": task.get("completed_at")}
    return out


async def _wait(predicate, timeout, every=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = await predicate()
        if found:
            return found
        await asyncio.sleep(every)
    return None


@pytest.mark.asyncio
async def test_a_small_run_starts_while_a_large_finished_run_is_still_finalised():
    r = aioredis.from_url(REDIS_URL)
    record: dict = {"items": ITEMS, "tasks": ITEMS * 4 + 1}
    runs = []
    try:
        workers = [k async for k in r.scan_iter(match=b"{shard:0}:worker:registry:dependency:*")]
        record["dependency_workers"] = len(workers)
        assert len(workers) == 1, f"{len(workers)} dependency workers - the test needs exactly one"
        async with GleitzeitClient(API_URL) as c:
            t0 = time.time()
            big = (await c.submit_workflow(large(ITEMS))).workflow_id
            runs.append(big)

            async def big_final():
                status = (await _state(r, big)).get("status")
                return status if status in FINAL else None
            status = await _wait(big_final, RUN_TIMEOUT, every=0.02)
            seen_final = time.time()
            little = (await c.submit_workflow(small())).workflow_id
            runs.append(little)
            submitted = time.time()
            record.update(large_status=status, large_submitted=t0, large_final_seen=seen_final,
                          small_submitted=submitted)
            assert status == "completed", f"the large run ended {status!r}"

            async def small_done():
                st = (await _state(r, little)).get("status")
                return st if st in FINAL else None
            small_status = await _wait(small_done, 300)

            async def big_sealed():
                st = await _state(r, big)
                return st if st.get("sealed_at") else None
            big_state = await _wait(big_sealed, 600, every=0.2)
            steps = await _steps(c, r, little)
            history: dict = await c.get_workflow_history(big, verify=True)  # type: ignore[assignment]
        record.update(small_status=small_status, small_steps=steps,
                      large_completed_at=_when((big_state or {}).get("completed_at")),
                      large_sealed_at=_when((big_state or {}).get("sealed_at")),
                      large_checks=(big_state or {}).get("checks"),
                      large_verified=history.get("verified"))
        first_start = min((_when(s["started_at"]) for s in steps.values() if s["started_at"]), default=None)
        record["small_first_started_at"] = first_start
        if record["large_sealed_at"] and first_start:
            record["small_started_before_large_seal_s"] = record["large_sealed_at"] - first_start
        print("FINALISE_RECORD " + json.dumps(record, sort_keys=True))
        if os.environ.get("GLEITZEIT_TEST_FINALISE_RECORD"):
            with open(os.environ["GLEITZEIT_TEST_FINALISE_RECORD"], "a") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")

        assert small_status == "completed" and all(s["status"] == "completed" for s in steps.values())
        assert big_state is not None, "the large run was not sealed"
        assert record["large_verified"] is True
        assert first_start is not None and first_start < record["large_sealed_at"], (
            "the small run's first step started only after the large run's seal was written: "
            f"{record.get('small_started_before_large_seal_s')}")
    finally:
        async with GleitzeitClient(API_URL) as c:
            for run in runs:
                try:
                    if (await _state(r, run)).get("status") not in FINAL:
                        await c.cancel_workflow(run)
                except Exception as e:                       # settle what can be settled
                    print("SETTLE could not cancel", run, e)
        await r.aclose()
