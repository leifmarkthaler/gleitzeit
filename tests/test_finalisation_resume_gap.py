"""A resume, the archiver's start and the gap before the resumed run says `running`.

The dependency worker resumes a finished run in steps (workers/dependency_worker.py,
handle_workflow_resume): archive.unmark_finished (off the finished list; checks removed and the
finish generation moved on, in one step), then a few more writes, then the status `running`. In the
gap between the two the status still shows the earlier finish. This is the exact order:

  1. unmark_finished returns;
  2. the archiver's index_finished_runs scans the run - status `failed`, the new generation - and
     lists it as finished;
  3. the archiver's checks backfill runs to its end: the run is listed, its generation is current,
     its status final - it stores checks;
  4. the dependency worker writes `running`.

Nothing after step 4 removes the list entry or the checks. Once the resume has completed, the run
must be neither listed as finished nor carry checks of the earlier finish.

Adapted with the correction (archive.publish_resume): the worker now undoes the finish and writes
`running` in one step, so the gap of steps 1-4 no longer exists on its path. Step 1 is that step
here, and the setup assertion that used to check the gap (status still `failed` after step 1) now
checks the resumed state; steps 2 and 3 and the end-state assertions are unchanged. The version
with the gap, and its red run, are in the history (commit 0d3680826, step 9f).

Against the isolated Redis (database TEST_DB).
"""

import asyncio
import json

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import archive, run_checks
from gleitzeit.core.sharding import default_sharding as sh

pytestmark = pytest.mark.redis
RUN = "run-resume-gap"


async def _failed_run(r):
    tasks = [{"id": f"{RUN}-a", "key": "a", "dependencies": [], "params": {"value": "a"},
              "protocol": "python/v1", "method": "python/execute"}]
    await r.hset(sh.get_workflow_key("data", RUN), "workflow", json.dumps({"name": "gap", "tasks": tasks}))
    await r.hset(sh.get_workflow_key("state", RUN), mapping={
        "status": "failed", "name": "gap", "finish_generation": "1", "graph_head": "head-1",
        "completed_at": "2026-12-22T00:00:00"})
    await r.hset(sh.get_task_key(f"{RUN}-a", RUN), mapping={"status": "failed", "error": "boom"})
    await r.zadd(archive.finished_index_key(sh.get_shard(RUN)), {RUN: 1.0})


def test_after_a_resume_completes_the_run_is_neither_listed_nor_given_checks():
    async def main():
        r = aioredis.from_url(REDIS_URL, db=TEST_DB)
        await r.flushdb()
        try:
            await _failed_run(r)
            state = sh.get_workflow_key("state", RUN)
            assert await archive.publish_resume(r, RUN, {b"status": b"running"})   # 1 (with 4)
            before = await r.hgetall(state)
            indexed = await archive.index_finished_runs(r)                 # 2
            backfilled = await run_checks.backfill(r)                      # 3
                                                                           # 4: written in step 1
            listed = await r.zscore(archive.finished_index_key(sh.get_shard(RUN)), RUN)
            return before, indexed, backfilled, listed, await r.hgetall(state)
        finally:
            await r.flushdb()
            await r.aclose()
    before, indexed, backfilled, listed, after = asyncio.run(main())
    assert before[b"status"] == b"running" and before[b"finish_generation"] == b"2"   # no gap any more
    assert after[b"status"] == b"running"
    assert listed is None, (f"the resumed run is listed as finished (indexed {indexed}, "
                            f"backfilled {backfilled})")
    assert b"checks" not in after, "the resumed run carries checks of the earlier finish"
