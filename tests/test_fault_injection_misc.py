"""Every write position of the remaining multi-write scripts (criterion C4):
the seal commit, pause and resume, reconciliation's status changes, leader
election, the concurrency limiter, log lines and retry bookkeeping - a failure
right after a write, then the operation again, must leave a consistent state."""

import asyncio

import pytest
import redis.asyncio as aioredis

from conftest import TEST_REDIS_URL, open_run
from fault_injection import inject, redelivery_equivalent
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.workers.base import WorkerConfig
from test_archive import make_run

pytestmark = pytest.mark.redis
WF = "workflow-fi-misc"


@pytest.fixture
async def r():
    client = aioredis.from_url(TEST_REDIS_URL)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


async def test_a_seal_committed_again(r):
    """A seal recorded and not appended is appended by the next seal call; the
    seal list and the run's record of it agree."""
    from gleitzeit.core import evidence

    from gleitzeit.core import archive as A

    async def settled():
        """make_run's background work (the seal, the run's checks): done, so both
        states are compared after it - it finished at different times (CI, 3.11)"""
        await asyncio.gather(*list(A._BACKGROUND), return_exceptions=True)

    async def setup():
        await make_run(r, WF)
        await settled()
        for _ in range(100):                       # make_run's own background seal - wait it out, then undo
            if await r.llen(sh.get_workflow_key("seals", WF)):
                break
            await asyncio.sleep(0.02)
        await r.delete(sh.get_workflow_key("seals", WF))
        await r.hdel(sh.get_workflow_key("state", WF), "sealed_generation", "evidence_seal", "evidence_version",
                     "sealed_at", "evidence_state")

    async def seal():
        await evidence.seal(r, WF)
        await settled()
    await redelivery_equivalent(r, evidence._COMMIT_SEAL, setup, seal)


async def test_a_pause_and_a_resume_done_again(r):
    from gleitzeit.core import pause

    async def running():
        await open_run(r, WF, status="running")
        await r.zadd(f"{{shard:{sh.get_shard(WF)}}}:workflows:by_status:running", {WF: 1})

    async def pause_it():
        await pause.pause_run(r, WF, by="t")
    await redelivery_equivalent(r, pause._PAUSE, running, pause_it)

    async def paused():
        await running()
        await pause.pause_run(r, WF, by="t")
        await r.hset(sh.get_workflow_key("paused:parked", WF), "t1", '{"task_id": "t1", "workflow_id": "%s"}' % WF)

    async def resume_it():
        try:
            await pause.resume_run(r, WF, by="t")
        except pause.PauseError:
            pass                                     # resumed by the first, failed call's writes already
    def same_resume(state):
        """The resume event's count of parked tasks sent says what that call
        sent - the first, failed call sent them; the state is the same."""
        import re
        from fault_injection import _normal
        return re.sub(r'"parked_tasks_sent": \d+', '"parked_tasks_sent": <n>', _normal(state))
    await redelivery_equivalent(r, pause._RESUME, paused, resume_it, normalize=same_resume)


@pytest.mark.parametrize("method,marker", [("mark_workflow_failed", "Add to failed index"),
                                           ("mark_workflow_completed", "Add to completed index"),
                                           ("mark_workflow_waiting", "Add to waiting index"),
                                           ("mark_workflow_scheduled", "Add to scheduled index")])
async def test_a_reconciliation_status_change_done_again(r, method, marker):
    from gleitzeit.workers.reconciliation_worker import WorkflowReconciliationWorker
    shard = sh.get_shard(WF)

    async def setup():
        await open_run(r, WF, status="running")
        await r.zadd(f"{{shard:{shard}}}:workflows:by_status:running", {WF: 1})

    async def change():
        w = WorkflowReconciliationWorker(WorkerConfig(worker_type="reconciliation", worker_id="rec-fi",
                                                      consumer_group="g"))
        w.redis = r
        args = (WF, shard, "lost") if method == "mark_workflow_failed" else (WF, shard)
        await getattr(w, method)(*args)
        from gleitzeit.core import archive as A
        await asyncio.gather(*list(A._BACKGROUND), return_exceptions=True)     # its seal and checks, done
    await redelivery_equivalent(r, lambda text: marker in text, setup, change)


async def test_leader_election_again(r):
    from gleitzeit.core.leader_election import LeaderElection
    ELECT_SCRIPT = LeaderElection.ELECT_SCRIPT

    async def setup():
        pass

    async def elect():
        await LeaderElection(r, "fi-leader", "node-1", ttl=30).try_elect()
    await redelivery_equivalent(r, ELECT_SCRIPT, setup, elect)


async def test_a_concurrency_slot_taken_again(r):
    """A slot whose taking failed part way: its holder entry carries its own
    expiry (the score) - taken again, the limit still holds."""
    from gleitzeit.core import concurrency
    slots = concurrency.Slots()
    slots.attach_redis(r)
    for k in (1, 2, 3):
        await r.flushdb()
        async with inject(r, concurrency._ACQUIRE, k) as inj:
            try:
                async with slots.slot("fi-endpoint", 1, timeout=5):
                    pass
            except Exception as e:
                assert "gz-injected" in str(e)
        if not inj.fired:
            break
        async with slots.slot("fi-endpoint", 1, timeout=5):          # taken again
            held = await r.zcard(concurrency.PREFIX + "fi-endpoint")
            assert held <= 2                                          # the failed one expires by its score
        assert await r.ttl(concurrency.PREFIX + "fi-endpoint") != -1 or held == 0


async def test_a_log_line_written_again(r):
    """A log line whose script failed part way is written again: the run's
    stream holds it (at least once - log lines are not deduplicated)."""
    from gleitzeit.core.stateless_log_service import StatelessLogService as Logs, _WRITE
    for k in range(1, 8):
        await r.flushdb()
        await open_run(r, WF)
        async with inject(r, _WRITE, k) as inj:
            try:
                await Logs.log_info(r, "a line", workflow_id=WF, component="fi")
            except Exception as e:
                assert "gz-injected" in str(e)
        if not inj.fired:
            break
        await Logs.log_info(r, "a line", workflow_id=WF, component="fi")
        lines = await Logs.query_logs(r, "INFO", workflow_id=WF)
        assert [e["message"] for e in lines][:1] == ["a line"]


@pytest.mark.parametrize("script", ["CONSUME_BUDGET_SCRIPT", "INCREMENT_METRICS_SCRIPT"])
async def test_retry_bookkeeping_again(r, script):
    """The retry budget and metrics: counters. A failure part way can leave a
    count one off (a token taken without its refill time, a metric short) -
    never negative, never blocking a later retry; exactness is not claimed."""
    from gleitzeit.core.stateless_retry_service import RetryContext, StatelessRetryService
    service = StatelessRetryService(r, {})
    text = getattr(StatelessRetryService, script)
    context = RetryContext(task_id="t1", workflow_id=WF, error_type="Exception", error_msg="x", current_attempt=1)
    for k in range(1, 8):
        await r.flushdb()
        async with inject(r, text, k) as inj:
            try:
                if script == "CONSUME_BUDGET_SCRIPT":
                    await service._check_budget(context)
                else:
                    await service._record_retry_attempt(context)
            except Exception as e:
                assert "gz-injected" in str(e)
        if not inj.fired:
            break
        if script == "CONSUME_BUDGET_SCRIPT":
            assert await service._check_budget(context) is True             # a later retry still allowed
            tokens = float(await r.get(f"retry:budget:workflow:{WF}") or 0)
            assert tokens >= 0
        else:
            await service._record_retry_attempt(context)
            total = int((await r.hget(f"retry:metrics:{WF}", "total_retries")) or 0)
            assert 1 <= total <= 2
