"""What stands out in a run, found from its record without a model
(core/run_checks.py) - the cases met running real models: timeouts, a busy
model refused by the circuit breaker, gaps in a tolerant map, answers that do
not fit their schema, tasks waiting for a slot, a lost attempt."""

import json

from gleitzeit.core.run_checks import find, summary


def entry(key, status, attempts=(), **state):
    return {"task_id": key, "key": key, "state": {"status": status, **state},
            "attempts": [{"attempt": i + 1, **a} for i, a in enumerate(attempts)]}


def nodes_of(*entries, **extra):
    nodes = {e["task_id"]: {"id": e["task_id"], "key": e["key"]} for e in entries}
    for key, fields in extra.items():
        nodes[key].update(fields)
    return nodes


def kinds(checks):
    return [(c["severity"], c["kind"], c["task"]) for c in checks]


def test_a_clean_run_has_no_checks():
    a = entry("a", "completed", [{"status": "completed"}])
    assert find([a], nodes_of(a)) == []


def test_retries_say_why_the_earlier_attempts_did_not_count():
    e = entry("extract", "completed", [{"status": "failed", "error": "Task timed out after 600s"},
                                       {"status": "completed"}])
    lost = entry("fetch", "completed", [{"status": "lost", "error": "Task attempt lost: ..."}, {"status": "completed"}])
    busy = entry("categorize", "completed", [
        {"status": "failed", "error": "[PROVIDER_NOT_AVAILABLE] Ollama ... (circuit breaker open)"},
        {"status": "invalid_json", "error": "no valid JSON in the answer"}, {"status": "completed"}])
    checks = find([e, lost, busy], nodes_of(e, lost, busy))
    assert kinds(checks) == [("warning", "lost", "fetch"), ("warning", "timeout", "extract"),
                             ("warning", "unavailable", "categorize"), ("info", "invalid_json", "categorize")]
    assert "completed on attempt 2" in checks[1]["evidence"]


def test_a_failed_task_is_one_problem_not_also_a_retry():
    f = entry("summary", "failed", [{"status": "failed", "error": "FileNotFoundError: output/x"}],
              error="[TASK_EXECUTION_FAILED] FileNotFoundError: output/x")
    assert kinds(find([f], nodes_of(f))) == [("problem", "failed", "summary")]


def test_a_gap_in_a_tolerant_map_counts_items_not_tasks():
    """An item whose middle step failed is None in the result - its last step is only blocked."""
    papers = entry("papers", "completed")
    tasks = [papers]
    extra = {"papers": {"map": "${items}", "join": "all_done"}}
    for i in range(3):
        mid = entry(f"categorize[{i}]", "failed" if i == 1 else "completed")
        last = entry(f"combine[{i}]", "blocked" if i == 1 else "completed")
        tasks += [mid, last]
        extra[mid["key"]] = {"template": "papers", "item_index": i, "item_final": False}
        extra[last["key"]] = {"template": "papers", "item_index": i, "item_final": True}
    checks = find(tasks, nodes_of(*tasks, **extra))
    gap = next(c for c in checks if c["kind"] == "gap")
    assert gap["severity"] == "problem" and gap["task"] == "papers"
    assert gap["evidence"].startswith("1 of 3 items incomplete") and "categorize[1]" in gap["evidence"]
    assert ("info", "blocked", "combine[1]") in kinds(checks)


def test_data_not_valid_against_its_schema():
    ok = entry("checked[0]", "completed", result=json.dumps({"valid": True, "json": {}, "errors": []}))
    bad = entry("checked[1]", "completed", result=json.dumps({"valid": False, "json": {},
                                                              "errors": ["study_type: should be one of ..."]}))
    checks = find([ok, bad], nodes_of(ok, bad, **{k: {"method": "json/validate"} for k in ("checked[0]", "checked[1]")}))
    assert kinds(checks) == [("warning", "invalid", "checked[1]")]
    assert "study_type" in checks[0]["evidence"]


def test_instances_of_one_step_are_combined():
    waits = [entry(f"extract[{i}]", "completed", queued_s=str(100 * i)) for i in range(1, 8)]
    checks = find(waits, nodes_of(*waits))
    assert len(checks) == 1
    (c,) = checks
    assert (c["kind"], c["task"], c["count"]) == ("queued", "extract[*]", 7)
    assert "up to 700 s" in c["evidence"] and "(2 more)" in c["evidence"]


def test_short_waits_and_reuse():
    short = entry("a", "completed", queued_s="3.5")
    reused = entry("b", "completed", reused_from="workflow-1/task-b")
    assert kinds(find([short, reused], nodes_of(short, reused))) == [("info", "reused", "b")]


def test_a_history_that_does_not_verify():
    checks = find([], {}, {"verified": False, "problems": ["v2: content changed"]})
    assert kinds(checks) == [("problem", "history", "(run)")]


def test_summary_counts_by_severity():
    f = entry("x", "failed", error="boom")
    t = entry("y", "completed", [{"status": "failed", "error": "Task timed out"}, {"status": "completed"}])
    assert summary(find([f, t], nodes_of(f, t))) == {"problem": 1, "warning": 1, "info": 0}


def test_the_summary_kept_in_a_runs_state():
    from gleitzeit.core.run_checks import stored
    assert stored({"checks": json.dumps({"problem": 1, "warning": 0, "info": 2})}) == {"problem": 1, "warning": 0, "info": 2}
    assert stored({}) is None and stored({"checks": "not json"}) is None


import pytest  # noqa: E402


@pytest.mark.api
async def test_a_finished_run_has_its_checks_in_the_lists():
    """The checks are computed once when the run finishes and kept with it - the
    lists show them without building every run's report."""
    import asyncio
    from gleitzeit.client import GleitzeitClient
    from conftest import API_URL
    from test_e2e import finish, py
    from test_map_e2e import body_map, step
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "checks-in-lists", "tasks": [
            py("items", "result = [1, 2, 3]"),
            body_map("each", "${items}", [step("work", "assert inputs['n'] != 2\nresult = inputs['n']",
                                               n="${item}")], deps=["items"], join="all_done"),
        ]})).workflow_id
        status, _ = await finish(c, wf)
        assert status == "completed_with_failures"                              # a failure absorbed by the join
        for _ in range(40):
            runs = (await c._request("GET", "/workflows/list", params={"limit": 50, "exclude_label": ""}))["workflows"]
            entry = next((w for w in runs if w["workflow_id"] == wf), {})
            if entry.get("checks"):
                break
            await asyncio.sleep(0.25)
    assert entry["checks"]["problem"] == 2              # work[1] failed, and the gap it leaves in each


@pytest.mark.redis
async def test_the_checks_never_bring_back_a_runs_deleted_state():
    """Computed in the background: the run may be archived (its keys deleted)
    meanwhile - writing the summary made its state again, the run looked live."""
    import redis.asyncio as aioredis
    from conftest import REDIS_URL, TEST_DB
    from gleitzeit.core import run_checks
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await r.flushdb()
    try:
        await r.eval(run_checks._SET_IF_THERE, 1, b"{shard:1}:workflow:state:gone", '{"problem": 1}')
        assert await r.exists(b"{shard:1}:workflow:state:gone") == 0
        await r.hset(b"{shard:1}:workflow:state:here", b"status", b"completed")
        await r.eval(run_checks._SET_IF_THERE, 1, b"{shard:1}:workflow:state:here", '{"problem": 1}')
        assert await r.hget(b"{shard:1}:workflow:state:here", b"checks") == b'{"problem": 1}'
    finally:
        await r.flushdb()
        await r.aclose()
