"""A run's result (`result:`) and its report (docs/decisions/reports.md): the
result from the definition or the leaves, the report computed from the run -
live and archived - and as Markdown."""

import asyncio

import pytest

from gleitzeit.client import GleitzeitClient
from gleitzeit.core import run_result
from conftest import API_URL
from test_e2e import finish, py


# ---------------------------------------------------------------- result: (no server)

def test_leaves_are_the_tasks_nothing_depends_on():
    tasks = [{"id": "1", "key": "a"}, {"id": "2", "key": "b", "dependencies": ["1"]},
             {"id": "3", "key": "c", "dependencies": ["1"]}]
    assert run_result.leaves(tasks) == ["b", "c"]
    assert run_result.spec_of({"tasks": tasks}) == {"from": "leaves", "spec": {"b": "${b}", "c": "${c}"}}
    assert run_result.spec_of({"tasks": tasks, "result": "${a}"}) == {"from": "result", "spec": "${a}"}


@pytest.mark.parametrize("spec,ok", [
    ("${b}", True), ("${b.x.0}", True), ({"one": "${a}", "two": "${b.y}"}, True),
    ("b", False), ("${nope}", False), ({}, False), ("${a} and ${b}", False), ({"x": "text"}, False),
])
def test_result_references_are_checked(spec, ok):
    assert (run_result.problems(spec, ["a", "b"]) == []) is ok


def test_evaluate_a_reference_a_field_and_a_mapping():
    tasks = {"a": {"status": "completed", "result": {"x": [1, 2]}}, "b": {"status": "failed"},
             "c": {"status": "running"}}

    async def load(v):
        return v
    ev = lambda spec: asyncio.run(run_result.evaluate(spec, tasks, load))
    assert ev("${a.x.1}") == {"available": True, "value": 2}
    assert ev("${a.y}") == {"available": False, "reason": "a has no 'y'"}
    assert ev("${b}") == {"available": False, "reason": "b failed"}
    assert ev("${c}") == {"available": False, "reason": "c not finished"}
    both = ev({"first": "${a.x.0}", "second": "${b}"})
    assert both == {"available": False, "value": {"first": 1, "second": None}, "missing": {"second": "b failed"}}


# ---------------------------------------------------------------- end to end

async def submit(definition, timeout=60):
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow(definition)).workflow_id
        status, tasks = await finish(c, wf, timeout)
        report = await c.get_workflow_report(wf)
        md = await c.get_workflow_report(wf, format="markdown")
    return wf, status, report, md


@pytest.mark.api
async def test_result_from_the_definition_and_the_report():
    definition = {"name": "rep", "tasks": [
        py("numbers", "result = list(range(10))"),
        py("stats", "result = {'total': sum(inputs['numbers']), 'n': len(inputs['numbers'])}", deps=["numbers"]),
    ], "result": {"total": "${stats.total}", "first": "${numbers.0}"}}
    wf, status, report, md = await submit(definition)
    assert status == "completed"
    assert report["report"] == 1 and report["run"]["id"] == wf and report["run"]["status"] == "completed"
    assert report["result"] == {"from": "result", "reference": {"total": "${stats.total}", "first": "${numbers.0}"},
                                "available": True, "value": {"total": 45, "first": 0}, "size": 25}
    assert report["outcome"]["tasks"] == 2 and report["outcome"]["completed"] == 2 and report["outcome"]["errors"] == []
    assert [t["name"] for t in report["tasks"]] == ["numbers", "stats"]
    assert report["history"]["verified"] and report["describes"]["head"].startswith("sha256:")
    # exactly what was submitted - the history's v0 object, not the loaded form converted back
    # (that said `protocol: python/v1` where the author wrote `type: python`)
    assert report["definition"]["as_submitted"] == definition
    assert report["definition"]["address"].startswith("sha256:")
    assert md.startswith("# rep\n") and "## Result" in md and '"total": 45' in md
    async with GleitzeitClient(API_URL) as c:                          # computed: the same again
        again = await c.get_workflow_report(wf)

    # - except what finishing goes on doing in the background: the seal is made
    # and anchored, the history backed up (an intermittent failure in the 0.5.6
    # release check: "pending" in one report, "anchored" in the next)
    def settled(r):
        return {k: v for k, v in r.items() if k != "evidence"} | {
            "history": {k: v for k, v in r["history"].items() if k != "backup"}}
    assert settled(again) == settled(report)
    for r in (report, again):
        assert r["evidence"]["state"] in ("pending", "sealed", "anchored", "verified")


@pytest.mark.api
async def test_without_result_the_leaves_are_the_result():
    _, _, report, _ = await submit({"name": "leaves", "tasks": [
        py("a", "result = 1"), py("b", "result = inputs['a'] + 1", deps=["a"]),
        py("c", "result = inputs['a'] + 2", deps=["a"])]})
    assert report["result"]["from"] == "leaves" and report["result"]["value"] == {"b": 2, "c": 3}


@pytest.mark.api
async def test_a_failed_run_says_why_and_what_is_missing():
    _, status, report, md = await submit({"name": "fails", "tasks": [
        py("ok", "result = 1"),
        py("broken", "raise ValueError('no good')", deps=["ok"], retry={"max_attempts": 1})],
        "result": "${broken}"})
    assert status == "failed"
    assert report["result"]["available"] is False and report["result"]["reason"] == "broken failed"
    [err] = report["outcome"]["errors"]
    assert err["task"] == "broken" and "no good" in err["error"] and err["attempts"] == 1
    assert "Not available: broken failed" in md and "no good" in md


@pytest.mark.api
async def test_a_map_as_result_and_its_instances():
    _, _, report, _ = await submit({"name": "mapped", "tasks": [
        {"name": "square", "type": "python", "map": [1, 2, 3], "max_items": 5,
         "params": {"code": "result = inputs['n'] ** 2", "inputs": {"n": "${item}"}}}],
        "result": "${square}"})
    assert report["result"]["value"] == [1, 4, 9]
    instances = [t for t in report["tasks"] if t["name"].startswith("square[")]
    assert len(instances) == 3 and instances[1]["added_by"] == "map"
    assert instances[1]["scope"] == [{"kind": "map", "task": "square", "item_index": 1}]
    assert report["history"]["versions"] == 2                          # submitted, the map


@pytest.mark.api
async def test_a_large_result_is_a_preview_with_its_size():
    _, _, report, _ = await submit({"name": "large", "tasks": [py("text", "result = 'x' * 100000")],
                                    "result": "${text}"})
    result = report["result"]
    assert result["available"] and "value" not in result and result["size"] == 100002
    assert result["preview"].startswith("xxx") and "more characters" in result["preview"]


@pytest.mark.api
async def test_a_run_refused_by_validation_has_a_report_saying_why():
    """Submitting only enqueues; the loader validates - a wrong `result:` refuses
    the run, and its report says why (a refused workflow is part of the record)."""
    _, status, report, md = await submit({"name": "bad", "tasks": [py("a", "result = 1")], "result": "${nope}"})
    assert status == "failed"
    [err] = report["outcome"]["errors"]
    assert err["task"] == "(workflow)" and "names no task" in err["error"]
    assert report["result"]["available"] is False and report["run"]["rejected"] is True
    assert report["definition"]["as_submitted"]["result"] == "${nope}"           # what was refused
    assert "names no task" in md


@pytest.mark.api
async def test_a_replay_has_its_own_report_with_its_origin():
    wf, _, _, _ = await submit({"name": "orig", "tasks": [py("a", "result = 2")], "result": "${a}"})
    async with GleitzeitClient(API_URL) as c:
        new = (await c.replay_workflow(wf))["workflow_id"]
        await finish(c, new, 60)
        report = await c.get_workflow_report(new)
        original = await c.get_workflow_report(wf)
    assert report["run"]["replay_of"] == wf and report["result"]["value"] == 2
    assert new in original["lineage"]["replays"]


@pytest.mark.api
async def test_unknown_run_and_format():
    async with GleitzeitClient(API_URL) as c:
        with pytest.raises(Exception, match="404|not found"):
            await c.get_workflow_report("workflow-does-not-exist")
        with pytest.raises(Exception, match="format"):
            await c._request("GET", "/workflows/x/report", params={"format": "pdf"})


@pytest.mark.api
async def test_task_events_say_which_task():
    """Stored events carry the task's id; the events route dropped it - no event
    could be put with its task (the new workflow page's timeline needs it)."""
    wf, _, _, _ = await submit({"name": "events", "tasks": [py("load", "result = 1"),
                                                            py("parse", "result = 2", deps=["load"])]})
    async with GleitzeitClient(API_URL) as c:
        events = (await c._request("GET", f"/workflows/{wf}/events"))["events"]
    started = [e for e in events if e["type"] == "task:started"]
    assert sorted(e["task_name"] for e in started) == ["load", "parse"]
    assert all(e["task_id"] for e in started)


@pytest.mark.api
async def test_the_whole_result_where_the_report_has_a_preview():
    """GET /workflows/{id}/result: the run's result in full; raw=true: only the
    value - a text as text, anything else as JSON - to open or save."""
    import aiohttp
    from gleitzeit.core.api_token import load_token
    wf, _, report, _ = await submit({"name": "large", "tasks": [py("text", "result = 'x' * 100000"),
                                                                py("data", "result = {'n': list(range(3))}")],
                                     "result": {"text": "${text}", "data": "${data}"}})
    assert "preview" in report["result"]                           # the report: a preview
    async with GleitzeitClient(API_URL) as c:
        full = await c._request("GET", f"/workflows/{wf}/result")
    assert full["available"] and full["value"]["text"] == "x" * 100000 and full["value"]["data"] == {"n": [0, 1, 2]}
    headers = {"X-API-Key": load_token()}
    async with aiohttp.ClientSession(headers=headers) as s:
        async with s.get(f"{API_URL}/workflows/{wf}/result", params={"raw": "true"}) as r:
            assert r.status == 200 and r.content_type == "application/json"
            assert (await r.json())["text"] == "x" * 100000
        async with s.get(f"{API_URL}/workflows/nope/result") as r:
            assert r.status == 404


@pytest.mark.api
async def test_raw_text_and_a_result_that_is_not_there():
    import aiohttp
    from gleitzeit.core.api_token import load_token
    ok, _, _, _ = await submit({"name": "text", "tasks": [py("t", "result = 'hello'")], "result": "${t}"})
    bad, _, _, _ = await submit({"name": "fails", "tasks": [py("t", "raise ValueError('x')", retry={"max_attempts": 1})],
                                 "result": "${t}"})
    async with aiohttp.ClientSession(headers={"X-API-Key": load_token()}) as s:
        async with s.get(f"{API_URL}/workflows/{ok}/result", params={"raw": "true"}) as r:
            assert r.status == 200 and r.content_type == "text/plain" and await r.text() == "hello"
        async with s.get(f"{API_URL}/workflows/{bad}/result", params={"raw": "true"}) as r:
            assert r.status == 404 and "t failed" in await r.text()


@pytest.mark.api
async def test_a_tasks_definition_is_its_node_in_the_run_graph():
    """GET /tasks/{id}/definition (the task page's Definition tab): parameters as
    written, dependencies; for a map instance its scope; 404 for an unknown task."""
    import aiohttp
    from gleitzeit.core.api_token import load_token
    wf, _, report, _ = await submit({"name": "defs", "tasks": [
        py("nums", "result = [1, 2]"),
        {"name": "sq", "type": "python", "depends_on": ["nums"], "map": "${nums}", "max_items": 5,
         "params": {"code": "result = inputs['n'] * 2", "inputs": {"n": "${item}"}}},
        {"name": "total", "type": "python", "depends_on": ["sq"],
         "params": {"code": "result = sum(inputs['sq'])", "inputs": {"sq": "${sq}"}}}]})
    ids = {t["name"]: t["task_id"] for t in report["tasks"]}
    async with GleitzeitClient(API_URL) as c:
        total = (await c._request("GET", f"/tasks/{ids['total']}/definition"))["definition"]
        inst = (await c._request("GET", f"/tasks/{ids['sq[1]']}/definition"))["definition"]
    assert total["params"]["inputs"] == {"sq": "${sq}"} and total["dependencies"] == [ids["sq"]]
    assert inst["scope"][0]["task"] == "sq" and inst["scope"][0]["item_index"] == 1
    async with aiohttp.ClientSession(headers={"X-API-Key": load_token()}) as s:
        async with s.get(f"{API_URL}/tasks/nope/definition") as r:
            assert r.status == 404


@pytest.mark.api
async def test_a_result_preview_for_a_list():
    """GET /workflows/{id}/result?preview=N: the beginning instead of the value
    (text as it is, anything else as compact JSON), the whole size, kind, cut -
    the Results list shows a line per run without loading large results."""
    wf, _, _, _ = await submit({"name": "pv", "tasks": [py("text", "result = 'x' * 5000"),
                                                        py("data", "result = {'a': [1, 2]}")],
                               "result": {"text": "${text}", "data": "${data}"}})
    txt, _, _, _ = await submit({"name": "pv-text", "tasks": [py("t", "result = 'hello'")], "result": "${t}"})
    bad, _, _, _ = await submit({"name": "pv-bad", "tasks": [py("t", "raise ValueError('x')", retry={"max_attempts": 1})],
                                 "result": "${t}"})
    async with GleitzeitClient(API_URL) as c:
        p = await c._request("GET", f"/workflows/{wf}/result", params={"preview": 50})
        t = await c._request("GET", f"/workflows/{txt}/result", params={"preview": 50})
        b = await c._request("GET", f"/workflows/{bad}/result", params={"preview": 50})
        big = await c._request("GET", f"/workflows/{wf}/result", params={"preview": 99999})
    assert "value" not in p and p["kind"] == "json" and p["cut"] is True and len(p["preview"]) == 50
    assert p["preview"].startswith('{"text": "xxx') and p["size"] > 5000
    assert t == {**t, "kind": "text", "preview": "hello", "cut": False, "size": 5, "available": True}
    assert b["available"] is False and "value" not in b and "preview" not in b and "t failed" in str(b.get("reason") or b.get("missing"))
    assert len(big["preview"]) == 2000                  # at most 2000 characters
