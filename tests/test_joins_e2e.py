"""Join rules end to end (core/joins.py) against a running Gleitzeit."""

import asyncio

import pytest

from gleitzeit.client import GleitzeitClient
from conftest import API_URL
from test_e2e import _needs_file, _resumed, _wait_status, finish, py, run

pytestmark = pytest.mark.api

FAIL = "raise ValueError('no')"


def check(id_, dep, expression):
    return {"name": id_, "type": "validation", "method": "validation/evaluate", "depends_on": [dep],
            "params": {"conditions": [{"expression": expression, "name": id_}], "mode": "all",
                       "on_failure": "skip", "context": {"v": "${" + dep + ".v}"}}}


@pytest.mark.asyncio
async def test_any_succeeded_merges_after_a_choice():
    status, tasks = await run([
        py("data", "result = {'v': 10}"),
        check("is_big", "data", "v > 5"), check("is_small", "data", "v <= 5"),
        py("big", "result = 'big'", deps=["is_big"]), py("small", "result = 'small'", deps=["is_small"]),
        py("merge", "result = [inputs.get('big'), inputs.get('small'), inputs['_join']]",
           deps=["big", "small"], join="any_succeeded"),
        py("after", "result = inputs['merge'][0]", deps=["merge"]),
    ])
    assert status == "completed_with_skips"
    assert tasks["small"]["status"] == "skipped"
    big, small, summary = tasks["merge"]["result"]
    assert (big, small) == ("big", None)
    assert summary == {"completed": ["big"], "skipped": ["small"]}
    assert tasks["after"]["result"] == "big"


@pytest.mark.asyncio
async def test_min_succeeded_runs_without_waiting_and_absorbs_a_failure():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "quorum", "tasks": [
            py("a", "result = 1"), py("b", FAIL), py("c", "result = 3"),
            # long enough to still run when the quorum is met - also on a slow
            # CI runner (4 s with 3.5 s to wait was not, on GitHub's)
            py("slow", "import time; time.sleep(15); result = 4"),
            py("quorum", "result = sorted(k for k in inputs if not k.startswith('_'))",
               deps=["a", "b", "c", "slow"], join={"min_succeeded": 2}),
        ]})).workflow_id
        tasks = {}
        for _ in range(48):
            tasks = {t["name"]: t for t in await c.get_workflow_tasks(wf)}
            if tasks.get("quorum", {}).get("status") == "completed":
                break
            await asyncio.sleep(0.25)
        assert tasks["quorum"]["status"] == "completed" and tasks["slow"]["status"] != "completed"
        status, tasks = await finish(c, wf)
    assert status == "completed_with_failures"
    assert tasks["quorum"]["result"] == ["a", "c"]
    assert tasks["slow"]["status"] == "completed"           # not cancelled - that comes with cancel_remaining


@pytest.mark.asyncio
async def test_all_done_runs_after_a_failure():
    status, tasks = await run([
        py("ok", "result = 1"), py("bad", FAIL),
        py("report", "result = inputs['_join']", deps=["ok", "bad"], join="all_done"),
    ])
    assert status == "completed_with_failures"
    assert tasks["report"]["result"] == {"completed": ["ok"], "failed": ["bad"]}


@pytest.mark.asyncio
async def test_a_merge_with_nothing_succeeded_is_blocked():
    status, tasks = await run([
        py("x", FAIL), py("y", FAIL),
        py("merge", "result = 1", deps=["x", "y"], join="any_succeeded"),
        py("after", "result = 1", deps=["merge"]),
    ])
    assert status == "failed"
    assert tasks["merge"]["status"] == "blocked" and tasks["after"]["status"] == "blocked"


@pytest.mark.asyncio
async def test_optional_task_may_fail():
    status, tasks = await run([py("main", "result = 1"), py("extra", FAIL, optional=True)])
    assert status == "completed_with_failures" and tasks["main"]["status"] == "completed"


@pytest.mark.asyncio
async def test_without_join_rules_a_failure_still_fails_the_run():
    status, tasks = await run([
        py("bad", FAIL),
        py("strict", "result = 1", deps=["bad"]),
        py("tolerant", "result = 1", deps=["bad"], join="all_done"),
    ])
    assert status == "failed"                              # one dependent does not tolerate it
    assert tasks["strict"]["status"] == "blocked"


@pytest.mark.asyncio
async def test_resume_unblocks_a_merge(tmp_path):
    marker = tmp_path / "ready"
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "resume-merge", "tasks": [
            py("x", _needs_file(marker)), py("y", FAIL),
            py("merge", "result = inputs['x']", deps=["x", "y"], join="any_succeeded"),
        ]})).workflow_id
        await _wait_status(c, wf, "failed")
        _, tasks = await finish(c, wf)
        assert tasks["merge"]["status"] == "blocked"
        marker.write_text("x")
        await c.retry_task(tasks["x"]["task_id"])
        await _resumed(c, wf)
        status, tasks = await finish(c, wf)
    assert status == "completed_with_failures"              # y stays failed, absorbed by the merge
    assert tasks["merge"]["result"] == "ok"


@pytest.mark.parametrize("task,error", [
    (py("m", "result = 1", join="any_succeeded"), "needs dependencies"),
    (py("m", "result = 1", deps=["a"], join="most"), "unknown join"),
    (py("m", "result = 1", deps=["a"], join={"min_succeeded": 2}), "only 1 dependencies"),
    (py("m", "result = 1", deps=["a"], join="any_succeeded", cancel_remaining=True), "needs join"),
    (py("m", "result = 1", optional="yes"), "optional must be true or false"),
])
def test_invalid_join_rules_are_rejected(task, error):
    from gleitzeit.api.routes.workflows import _check_workflow     # what validate and the loader check
    _, errors, _ = asyncio.run(_check_workflow({"name": "bad-join", "tasks": [py("a", "result = 1"), task]}))
    assert any(error in e for e in errors), errors


def test_a_result_reference_under_a_tolerant_join_warns():
    from gleitzeit.api.routes.workflows import _check_workflow
    _, errors, warnings = asyncio.run(_check_workflow({"name": "w", "tasks": [
        py("a", "result = {'v': 1}"), py("b", "result = 1"),
        {"name": "m", "type": "python", "depends_on": ["a", "b"], "join": "any_succeeded",
         "params": {"code": "result = v", "v": "${a.v}"}}]}))
    assert any("inputs['_join']" in w for w in warnings), (errors, warnings)


# ---------------------------------------------------------------- cancel (per task)

async def _cancel(c, wf, name):
    tasks = {t["name"]: t for t in await c.get_workflow_tasks(wf)}
    return await c._request("POST", f"/tasks/{tasks[name]['task_id']}/cancel")


@pytest.mark.asyncio
async def test_a_cancel_a_merge_tolerates_lets_the_run_complete():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "cancel-merge", "tasks": [
            py("fast", "result = 1"),
            py("slow", "import time; time.sleep(6); result = 2"),
            py("merge", "result = inputs['_join']", deps=["fast", "slow"], join="any_succeeded"),
        ]})).workflow_id
        await asyncio.sleep(1.5)
        await _cancel(c, wf, "slow")
        status, tasks = await finish(c, wf, timeout=15)
    assert status == "completed_with_skips"           # the cancel was absorbed
    assert tasks["merge"]["result"] == {"completed": ["fast"], "cancelled": ["slow"]}


@pytest.mark.asyncio
async def test_first_succeeded_with_cancel_remaining_stops_the_others(tmp_path):
    marker = tmp_path / "slow-finished"
    status, tasks = await run([
        py("quick", "import time; time.sleep(0.5); result = 'quick'"),
        # long enough that the cancel reaches it under load too (5 s did not always)
        py("slow", f"import time, pathlib\ntime.sleep(15)\npathlib.Path({str(marker)!r}).write_text('x')\nresult = 1"),
        py("waiting", "result = 0", deps=["slow"]),          # needs slow: cancelled with it
        py("winner", "result = inputs['quick']", deps=["quick", "slow"],
           join="first_succeeded", cancel_remaining=True),
    ], timeout=30)
    await asyncio.sleep(1)
    assert tasks["winner"]["result"] == "quick"
    assert tasks["slow"]["status"] == "cancelled" and not marker.exists()
    assert tasks["waiting"]["status"] == "cancelled"
    assert status == "cancelled"        # waiting's cancel was not absorbed (validation warns about this)


@pytest.mark.asyncio
async def test_quorum_with_cancel_remaining_completes():
    status, tasks = await run([
        py("a", "result = 1"), py("b", "result = 2"),
        py("c", "import time; time.sleep(8); result = 3"),
        py("tally", "result = sum(v for k, v in inputs.items() if not k.startswith('_'))",
           deps=["a", "b", "c"], join={"min_succeeded": 2}, cancel_remaining=True),
    ], timeout=20)
    assert status == "completed_with_skips" and tasks["tally"]["result"] == 3
    assert tasks["c"]["status"] == "cancelled"


def test_cancel_remaining_shared_dependency_warns():
    from gleitzeit.api.routes.workflows import _check_workflow
    _, errors, warnings = asyncio.run(_check_workflow({"name": "w", "tasks": [
        py("a", "result = 1"), py("b", "result = 2"), py("uses_b", "result = 1", deps=["b"]),
        py("w", "result = 1", deps=["a", "b"], join="first_succeeded", cancel_remaining=True)]}))
    assert not errors and any("cancel_remaining may cancel b" in w for w in warnings), warnings
