"""Small runs start while a large finished run is still being finalised, on one dependency worker.

When a run finishes, the dependency worker that finished it also computes its checks and its
evidence seal (archive.mark_finished), on the same event loop that dispatches every other run's
tasks. Finalising a large run used to keep that loop busy until the seal was written: a run
submitted meanwhile waited, with its tasks ready, until then.

Through `gleitzeit serve` in the isolated stack, with its one dependency worker: a large run - a map
whose every item is a four-step body of JSON validations - completes. From that moment until both its
seal is written and its checks are stored - finalisation has ended - a small probe run of three
steps is submitted every PROBE_EVERY seconds. The test records, from Redis, when the large run
completed and was sealed, when its checks were first seen stored (polled, so no earlier than they
were), and for every probe when it was submitted and when each of its steps started and
completed. Two measures, each with its own assertion: every probe submitted at least MARGIN
seconds before the seal must have started its first step before the seal was written, and every
probe submitted at least MARGIN seconds before finalisation ended must have started before it
ended; for each there must be at least one such probe. The size is GLEITZEIT_TEST_FINALISE_ITEMS (default 240 items, 961
tasks); the record is printed and, if GLEITZEIT_TEST_FINALISE_RECORD is set, written there.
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
PROBE_EVERY = 0.25          # seconds between probe submissions
MARGIN = 0.5                # a probe submitted this long before the seal must start before it
MAX_PROBES = 400
FINAL = ("completed", "failed", "cancelled")


def _check(name, data, deps=()):
    return {"name": name, "type": "json", "method": "json/validate", "depends_on": list(deps),
            "params": {"data": data, "schema": {"type": "object"}}}


def large(items):
    body = [_check("fetch", {"n": "${item}"}), _check("version", "${fetch.json}", ["fetch"]),
            _check("model", "${version.json}", ["version"]), _check("check", "${model.json}", ["model"])]
    return {"name": "finalise-large", "tasks": [{"name": "each", "map": list(range(items)),
                                                  "max_items": items, "tasks": body}]}


def small(n):
    return {"name": f"finalise-probe-{n}", "tasks": [
        _check("s1", {"probe": n}), _check("s2", "${s1.json}", ["s1"]), _check("s3", "${s2.json}", ["s2"])]}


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
        out[t["name"]] = {"status": task.get("status"),
                          "started_at": _when(task.get("started_at") or task.get("executed_at")),
                          "completed_at": _when(task.get("completed_at"))}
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
async def test_small_runs_start_while_a_large_finished_run_is_still_finalised():
    r = aioredis.from_url(REDIS_URL)
    record: dict = {"items": ITEMS, "tasks": ITEMS * 4 + 1, "probe_every_s": PROBE_EVERY, "margin_s": MARGIN}
    runs = []
    try:
        workers = [k async for k in r.scan_iter(match=b"{shard:0}:worker:registry:dependency:*")]
        record["dependency_workers"] = len(workers)
        assert len(workers) == 1, f"{len(workers)} dependency workers - the test needs exactly one"
        async with GleitzeitClient(API_URL) as c:
            record["large_submitted"] = time.time()
            big = (await c.submit_workflow(large(ITEMS))).workflow_id
            runs.append(big)

            async def big_final():
                status = (await _state(r, big)).get("status")
                return status if status in FINAL else None
            status = await _wait(big_final, RUN_TIMEOUT, every=0.02)
            record.update(large_status=status, large_final_seen=time.time())
            assert status == "completed", f"the large run ended {status!r}"

            probes = []                                       # (run id, submitted at)
            deadline = time.monotonic() + RUN_TIMEOUT
            while len(probes) < MAX_PROBES and time.monotonic() < deadline:
                st = await _state(r, big)
                if st.get("checks") and "checks_seen" not in record:
                    record["checks_seen"] = time.time()
                if st.get("sealed_at") and st.get("checks"):
                    break
                submitted = time.time()
                run = (await c.submit_workflow(small(len(probes)))).workflow_id
                runs.append(run)
                probes.append((run, submitted))
                await asyncio.sleep(PROBE_EVERY)

            async def big_finalised():
                st = await _state(r, big)
                if st.get("checks") and "checks_seen" not in record:
                    record["checks_seen"] = time.time()
                return st if st.get("sealed_at") and st.get("checks") else None
            big_state = await _wait(big_finalised, RUN_TIMEOUT, every=0.05) or {}

            async def probes_done():
                for run, _ in probes:
                    if (await _state(r, run)).get("status") not in FINAL:
                        return None
                return True
            await _wait(probes_done, 300, every=0.25)
            seen = []
            for run, submitted in probes:
                steps = await _steps(c, r, run)
                starts = [s["started_at"] for s in steps.values() if s["started_at"]]
                seen.append({"run": run, "submitted": submitted, "status": (await _state(r, run)).get("status"),
                             "first_started": min(starts) if starts else None, "steps": steps})
            history: dict = await c.get_workflow_history(big, verify=True)  # type: ignore[assignment]
        sealed = _when(big_state.get("sealed_at"))
        record.update(large_completed_at=_when(big_state.get("completed_at")), large_sealed_at=sealed,
                      large_checks=big_state.get("checks"), large_verified=history.get("verified"),
                      probes=seen)
        for p in seen:
            p["latency_s"] = (p["first_started"] - p["submitted"]) if p["first_started"] else None
            p["before_seal_s"] = (sealed - p["submitted"]) if sealed else None
        ended = max(sealed or 0, record.get("checks_seen") or 0) or None
        record["finalisation_ended"] = ended
        for p in seen:
            p["before_end_s"] = (ended - p["submitted"]) if ended else None
        # before the seal - the first measure, unchanged - and before finalisation ended (seal and checks)
        owed_seal = [p for p in seen if sealed and p["submitted"] <= sealed - MARGIN]
        late_seal = [p for p in owed_seal if not p["first_started"] or p["first_started"] >= sealed]
        owed = [p for p in seen if ended and p["submitted"] <= ended - MARGIN]
        late = [p for p in owed if not p["first_started"] or p["first_started"] >= ended]
        record.update(probes_submitted=len(seen),
                      seal_probes_owed=len(owed_seal), seal_probes_late=len(late_seal),
                      seal_max_latency_owed_s=max((p["latency_s"] or 0 for p in owed_seal), default=None),
                      probes_owed=len(owed), probes_late=len(late),
                      max_latency_owed_s=max((p["latency_s"] or 0 for p in owed), default=None))
        print("FINALISE_RECORD " + json.dumps(record, sort_keys=True))
        if os.environ.get("GLEITZEIT_TEST_FINALISE_RECORD"):
            with open(os.environ["GLEITZEIT_TEST_FINALISE_RECORD"], "a") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")

        assert sealed, "the large run was not sealed"
        assert record.get("checks_seen"), "the large run's checks were not stored"
        assert record["large_verified"] is True
        assert all(p["status"] == "completed" for p in seen), "a probe run did not complete"
        assert owed_seal, ("no probe was submitted at least %.1f s before the large run's seal - "
                           "finalisation was too short to show anything at this size" % MARGIN)
        assert not late_seal, (f"{len(late_seal)} of {len(owed_seal)} probes submitted before the large run's "
                               f"seal started only after it: "
                               f"{[(round(p['before_seal_s'], 2), p['latency_s']) for p in late_seal][:10]}")
        assert owed, ("no probe was submitted at least %.1f s before the large run's finalisation ended - "
                      "finalisation was too short to show anything at this size" % MARGIN)
        assert not late, (f"{len(late)} of {len(owed)} probes submitted before the large run's finalisation "
                          f"ended started only after it: "
                          f"{[(round(p['before_end_s'], 2), p['latency_s']) for p in late][:10]}")
    finally:
        async with GleitzeitClient(API_URL) as c:
            for run in runs:
                try:
                    if (await _state(r, run)).get("status") not in FINAL:
                        await c.cancel_workflow(run)
                except Exception as e:                       # settle what can be settled
                    print("SETTLE could not cancel", run, e)
        await r.aclose()
