"""Finishing work after a run ends - its seal and its checks - runs a bounded number at a time.

When a run finishes, archive.mark_finished starts two background jobs on the worker's event loop:
the checks (core/run_checks.record) and the seal (core/evidence.seal_when_settled). Each builds the
run's whole manifest. Finishing several large runs at once ran all of them side by side. Now each
job takes a place from a small per-loop allowance before it builds anything and gives it back when
it is done, also when it fails. A seal waiting for its run to settle holds no place while it waits.
No services: the jobs' work is replaced by stand-ins that record how many ran at once.
"""

import asyncio
import logging

import pytest

from gleitzeit.core import archive, evidence, run_checks


class Overlap:
    def __init__(self):
        self.now = self.most = 0
        self.order = []

    async def work(self, name, seconds=0.02):
        self.now += 1
        self.most = max(self.most, self.now)
        self.order.append(("start", name))
        try:
            await asyncio.sleep(seconds)
        finally:
            self.now -= 1
            self.order.append(("end", name))


@pytest.fixture
def overlap(monkeypatch):
    seen = Overlap()

    async def seal(redis, workflow_id, retrospective=False, archive=None):
        await seen.work(f"seal {workflow_id}")
        return {"outcome": "sealed"}

    async def record(redis, workflow_id, generation=None):        # as core/run_checks.record
        await seen.work(f"checks {workflow_id}")
        return {}
    monkeypatch.setattr(evidence, "seal", seal)
    monkeypatch.setattr(run_checks, "record", record)
    return seen


def test_finishing_jobs_of_several_runs_run_one_at_a_time(overlap, caplog):
    async def main():
        jobs = [archive._seal(None, f"run-{i}") for i in range(3)]
        jobs += [archive._record_checks(None, f"run-{i}", i + 1) for i in range(3)]
        await asyncio.gather(*jobs)
    with caplog.at_level(logging.WARNING, logger=archive.logger.name):
        asyncio.run(main())
    assert len(jobs_named := {name for _, name in overlap.order}) == 6, jobs_named
    for i in range(3):                                      # each job started and ended once
        for kind in ("seal", "checks"):
            name = f"{kind} run-{i}"
            assert overlap.order.count(("start", name)) == 1 and overlap.order.count(("end", name)) == 1, name
    assert len(overlap.order) == 12
    assert not [r for r in caplog.records if "Could not compute the checks" in r.getMessage()], \
        [r.getMessage() for r in caplog.records]
    assert overlap.most <= evidence.FINALISING_AT_ONCE == 1, f"{overlap.most} finishing jobs ran at once"


def test_a_seal_waiting_for_its_run_to_settle_holds_no_place(monkeypatch):
    seen = Overlap()
    calls = {"slow": 0}

    async def seal(redis, workflow_id, retrospective=False, archive=None):
        if workflow_id == "slow":
            calls["slow"] += 1
            if calls["slow"] == 1:
                return {"outcome": "not_settled"}            # waits a second, then tries again
        await seen.work(f"seal {workflow_id}")
        return {"outcome": "sealed"}
    monkeypatch.setattr(evidence, "seal", seal)

    async def main():
        slow = asyncio.ensure_future(evidence.seal_when_settled(None, "slow", timeout=10))
        await asyncio.sleep(0.1)                             # "slow" is waiting to settle now
        quick = await asyncio.wait_for(evidence.seal_when_settled(None, "quick", timeout=10), 0.5)
        return quick, await slow
    quick, slow = asyncio.run(main())
    assert quick == {"outcome": "sealed"} and slow == {"outcome": "sealed"}
    assert seen.order[0] == ("start", "seal quick")


def test_a_failing_seal_reports_its_error_and_gives_its_place_back(monkeypatch):
    async def seal(redis, workflow_id, retrospective=False, archive=None):
        if workflow_id == "broken":
            raise RuntimeError("synthetic failure")
        return {"outcome": "sealed"}
    monkeypatch.setattr(evidence, "seal", seal)

    async def main():
        broken = await evidence.seal_when_settled(None, "broken", timeout=1)
        after = await asyncio.wait_for(evidence.seal_when_settled(None, "next", timeout=1), 0.5)
        return broken, after
    broken, after = asyncio.run(main())
    assert broken == {"outcome": "error", "error": "synthetic failure"}
    assert after == {"outcome": "sealed"}


def test_each_event_loop_has_its_own_allowance(overlap):
    for _ in range(2):                                       # a new loop: no place carried over
        asyncio.run(archive._seal(None, "run"))
    assert overlap.most == 1 and len(overlap.order) == 4
