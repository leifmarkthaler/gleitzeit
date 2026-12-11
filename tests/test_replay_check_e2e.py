"""Reuse decided by input in replays (docs/decisions/replay.md, section 3) -
against a running `gleitzeit serve`: what follows a validation that decides as
before is reused, a changed decision skips it, a changed input runs it; a
field a task does not read; from_task forces; replay: always; a missing blob
is never reused."""

import asyncio
import json

import pytest
import redis.asyncio as aioredis

from conftest import API_URL, REDIS_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core.sharding import default_sharding as sh
from test_e2e import finish, py

pytestmark = pytest.mark.api


def gated(load_code="result = {'n': 5, 'url': 'u'}", report_code="result = f'r {inputs[\"pick\"]}'",
          pick_extra=None):
    pick = py("pick", "result = inputs['load']['n'] * 10", deps=["gate", "load"])  # stands for a model call
    pick.update(pick_extra or {})
    return {"name": "replay-check", "tasks": [
        py("load", load_code),
        {"name": "gate", "type": "validation", "depends_on": ["load"],
         "params": {"context": "${load}", "conditions": ["n > 1"], "on_failure": "skip"}},
        pick,
        py("report", report_code, deps=["pick"]),
        {"name": "echo", "type": "shell", "depends_on": ["load"],                 # reads load.url only
         "params": {"command": "echo", "args": ["${load.url}"]}},
    ]}


async def records(wf):
    """{task name: its state} - status, replay_decision, reused_from."""
    r = aioredis.from_url(REDIS_URL)
    try:
        out = {}
        async with GleitzeitClient(API_URL) as c:
            for t in await c.get_workflow_tasks(wf):
                t = t if isinstance(t, dict) else t.__dict__
                h = await r.hgetall(sh.get_task_key(t["task_id"], wf).encode())
                out[t["name"]] = {k.decode(): v.decode() for k, v in h.items() if k != b"result"}
        return out
    finally:
        await r.aclose()


async def original_and_replay(replay_kwargs, original=None):
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow(original or gated())).workflow_id
        assert (await finish(c, wf))[0] == "completed"
        r = await c.replay_workflow(wf, **replay_kwargs)
        status, tasks = await finish(c, r["workflow_id"])
        return wf, r, status, tasks, await records(r["workflow_id"])


def test_a_validation_deciding_as_before_keeps_what_follows():
    """Only the report changed: the gate is evaluated again and decides as
    before - pick (the model call) is reused, not asked again."""
    _, plan, status, tasks, rec = asyncio.run(original_and_replay(
        {"workflow": gated(report_code="result = f'report {inputs[\"pick\"]}'")}))
    assert plan["check"] == ["pick"] and set(plan["rerun"]) == {"gate", "report"}
    assert status == "completed" and tasks["report"]["result"] == "report 50"
    assert rec["pick"]["replay_decision"] == "checked-reused" and rec["pick"]["reused_from"]
    assert rec["load"]["replay_decision"] == "reused" and "reused_from" not in rec["report"]


def test_a_changed_decision_skips_and_a_changed_input_runs():
    _, _, status, tasks, rec = asyncio.run(original_and_replay(
        {"workflow": gated(load_code="result = {'n': 0, 'url': 'u'}")}))
    assert rec["pick"]["status"] == "skipped" and "reused_from" not in rec["pick"]   # never reused
    _, _, status, tasks, rec = asyncio.run(original_and_replay(
        {"workflow": gated(load_code="result = {'n': 7, 'url': 'u'}")}))
    assert status == "completed" and tasks["pick"]["result"] == 70
    assert rec["pick"]["replay_decision"].startswith("checked-ran: input differs at inputs.load")
    assert rec["report"]["replay_decision"].startswith("checked-ran")


def test_a_field_the_task_does_not_read():
    """load.n changed, load.url not: the shell task reading ${load.url} is reused."""
    _, plan, status, tasks, rec = asyncio.run(original_and_replay(
        {"workflow": gated(load_code="result = {'n': 6, 'url': 'u'}")}))
    assert "echo" in plan["check"] and status == "completed"
    assert rec["echo"]["replay_decision"] == "checked-reused"
    assert rec["pick"]["replay_decision"].startswith("checked-ran")


def test_from_task_forces_everything_after_it():
    _, plan, status, _, rec = asyncio.run(original_and_replay({"from_task": "load"}))
    assert plan["check"] == [] and status == "completed"
    assert all("reused_from" not in rec[k] for k in ("load", "pick", "report", "echo"))


def test_replay_always_runs_and_its_dependents_are_checked():
    always = gated(pick_extra={"replay": "always"})
    _, plan, status, _, rec = asyncio.run(original_and_replay(
        {"workflow": gated(report_code="result = 1", pick_extra={"replay": "always"})}, original=always))
    assert "pick" in plan["rerun"] and status == "completed"
    assert "reused_from" not in rec["pick"]                              # ran, though its input is the same


def test_a_missing_blob_is_never_reused():
    """A large result whose blob is gone: the task runs instead of completing
    without its value."""
    big = "result = 'x' * 100000"
    definition = {"name": "replay-blob", "tasks": [py("big", big), py("tail", "result = len(inputs['big'])", deps=["big"]),
                                                   py("other", "result = 1")]}

    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow(definition)).workflow_id
            assert (await finish(c, wf))[0] == "completed"
            r = aioredis.from_url(REDIS_URL)
            try:                                                         # lose the original's blob
                for key in [k async for k in r.scan_iter(match=f"*blob:{wf}:*".encode())]:
                    await r.delete(key)
            finally:
                await r.aclose()
            changed = json.loads(json.dumps(definition))
            changed["tasks"][2]["params"]["code"] = "result = 2"
            replay = await c.replay_workflow(wf, workflow=changed)
            status, tasks = await finish(c, replay["workflow_id"])
            return replay, status, tasks, await records(replay["workflow_id"])
    from unittest import mock
    with mock.patch("gleitzeit.core.archive.get_archive", return_value=None):
        replay, status, tasks, rec = asyncio.run(go())
    assert set(replay["reused"]) == {"big", "tail"}                      # planned...
    assert status == "completed" and tasks["tail"]["result"] == 100000
    assert "reused_from" not in rec["big"]                               # ...but ran: no evidence


def test_an_archived_original_is_checked_the_same_way():
    """The original moved to the archive before the replay: the check reads it
    from its manifest - the same decisions as from Redis, map items included."""
    def mapped_def(report_code):
        return {"name": "replay-check-archived", "tasks": [
            py("load", "result = [1, 2, 3]"),
            {"name": "square", "type": "python", "depends_on": ["load"], "map": "${load}", "max_items": 10,
             "params": {"code": "result = inputs['item'] ** 2", "inputs": {"item": "${item}"}}},
            {"name": "gate", "type": "validation", "depends_on": ["square"],
             "params": {"context": {"s": "${square}"}, "conditions": ["len(s) == 3"], "on_failure": "skip"}},
            py("pick", "result = sum(inputs['square'])", deps=["gate", "square"]),
            py("report", report_code, deps=["pick"])]}

    async def go():
        from gleitzeit.core.archive import archive_now, get_archive
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow(mapped_def("result = inputs['pick']"))).workflow_id
            assert (await finish(c, wf))[0] == "completed"
            r = aioredis.from_url(REDIS_URL)
            try:
                assert (await archive_now(r, get_archive(), [wf]))["archived"] == [wf]
            finally:
                await r.aclose()
            replay = await c.replay_workflow(wf, workflow=mapped_def("result = inputs['pick'] + 1"))
            status, tasks = await finish(c, replay["workflow_id"])
            # load's code changes, its output not: the map runs again, its items
            # are compared one by one with the archived original's
            same_output = mapped_def("result = inputs['pick']")
            same_output["tasks"][0]["params"]["code"] = "result = [1, 2, 3]  # same output"
            again = await c.replay_workflow(wf, workflow=same_output)
            assert (await finish(c, again["workflow_id"]))[0] == "completed"
            return replay, status, tasks, await records(replay["workflow_id"]), await records(again["workflow_id"])
    replay, status, tasks, rec, items = asyncio.run(go())
    assert status == "completed" and tasks["report"]["result"] == 15
    assert rec["pick"]["replay_decision"] == "checked-reused"               # from the archived manifest
    assert all(items[f"square[{i}]"].get("reused_from") for i in range(3)), items


def test_a_plain_replay_runs_map_items_unless_reuse_items():
    definition = {"name": "replay-items", "tasks": [
        py("load", "result = [1, 2]"),
        {"name": "square", "type": "python", "depends_on": ["load"], "map": "${load}", "max_items": 5,
         "params": {"code": "result = inputs['item'] ** 2", "inputs": {"item": "${item}"}}}]}

    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow(definition)).workflow_id
            assert (await finish(c, wf))[0] == "completed"
            out = {}
            for reuse in (False, True):
                r = await c.replay_workflow(wf, reuse_items=reuse)
                assert (await finish(c, r["workflow_id"]))[0] == "completed"
                out[reuse] = (r, await records(r["workflow_id"]))
            return out
    out = asyncio.run(go())
    assert not any(out[False][1][f"square[{i}]"].get("reused_from") for i in range(2))      # forced: run
    assert out[True][0]["reuse_items"] and all(out[True][1][f"square[{i}]"].get("reused_from") for i in range(2))
    assert not out[True][1]["square"].get("reused_from")                                     # the map itself ran


def test_a_replay_of_a_replay_points_to_the_run_that_produced_the_result():
    """A -> B (report changed: pick reused from A) -> C, a replay of B: C's
    pick names A as where it was produced, B as where it was taken from."""
    async def go():
        async with GleitzeitClient(API_URL) as c:
            a = (await c.submit_workflow(gated())).workflow_id
            assert (await finish(c, a))[0] == "completed"
            b = (await c.replay_workflow(a, workflow=gated(report_code="result = 'b'")))["workflow_id"]
            assert (await finish(c, b))[0] == "completed"
            cc = (await c.replay_workflow(b, workflow=gated(report_code="result = 'c'")))["workflow_id"]
            assert (await finish(c, cc))[0] == "completed"
            return a, b, await records(a), await records(b), await records(cc)
    a, b, ra, rb, rc = asyncio.run(go())
    assert rb["pick"]["reused_from"].startswith(f"{a}/") and "reused_via" not in rb["pick"]
    assert rc["pick"]["reused_from"] == rb["pick"]["reused_from"]            # produced in A
    assert rc["pick"]["reused_via"].startswith(f"{b}/")                       # taken from B
    assert rc["load"]["reused_from"].startswith(f"{a}/") and rc["load"]["reused_via"].startswith(f"{b}/")


def test_the_original_archived_while_its_replay_runs():
    """The original moves to the archive while the replay is still running:
    the tasks checked afterwards are reused from its manifest - the same
    decisions as from Redis."""
    def slow_def(load_code="result = {'n': 5, 'url': 'u'}"):
        d = gated(load_code=load_code)
        d["tasks"].insert(1, py("wait", "import time; time.sleep(4); result = 1", deps=["load"], replay="always"))
        d["tasks"][3]["depends_on"] = ["gate", "load", "wait"]               # pick after the wait
        return d

    async def go():
        from gleitzeit.core.archive import archive_now, get_archive
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow(slow_def())).workflow_id
            assert (await finish(c, wf))[0] == "completed"
            replay = await c.replay_workflow(wf, workflow=slow_def("result = {'n': 5, 'url': 'u'}  # same"))
            await asyncio.sleep(1)                                            # wait is running now
            r = aioredis.from_url(REDIS_URL)
            try:
                assert (await archive_now(r, get_archive(), [wf]))["archived"] == [wf]
            finally:
                await r.aclose()
            status, _ = await finish(c, replay["workflow_id"])
            return status, await records(replay["workflow_id"])
    status, rec = asyncio.run(go())
    assert status == "completed"
    assert rec["pick"]["replay_decision"] == "checked-reused" and rec["report"]["replay_decision"] == "checked-reused"


def approval(expression):
    """A text, a person approves it, it is published (audit 0.5.6, R1)."""
    return {"name": "approve-and-publish", "tasks": [
        py("gen", f"result = {expression}"),                                  # stands for a model call
        {"name": "approve", "type": "signal", "method": "signal/wait", "depends_on": ["gen"],
         "params": {"signal_name": "ok", "timeout": 120}},
        py("publish", "result = 'published: ' + inputs['gen']", deps=["approve", "gen"]),
    ]}


async def _approved(c, wf):
    """Give the approval when the run asks for it (its task "waiting" for the
    signal), then wait for the run's end. A run that never asks is not sent one."""
    for _ in range(240):
        state = {t["name"]: t.get("status") for t in await c.get_workflow_tasks(wf)}.get("approve")
        if state == "waiting":
            await c.send_signal(wf, "ok", {"approved": True}, sender="reviewer")
            break
        if state in ("completed", "failed", "cancelled", "skipped"):
            break
        await asyncio.sleep(0.25)
    await c.wait_for_workflow(wf, timeout=60)
    return await finish(c, wf)


def test_an_approval_holds_only_for_what_was_approved():
    """A replay whose text changed asks again - the old approval was given for
    other content; a changed step that makes the same text keeps the approval."""
    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow(approval("'OLD TEXT'"))).workflow_id
            assert (await _approved(c, wf))[0] == "completed"

            same = await c.replay_workflow(wf, workflow=approval("'OLD ' + 'TEXT'"))   # the same text
            await c.wait_for_workflow(same["workflow_id"], timeout=60)
            same_status, _ = await finish(c, same["workflow_id"])

            changed = await c.replay_workflow(wf, workflow=approval("'NEW TEXT'"))
            await asyncio.sleep(4)                                           # it must wait, not publish
            waiting = {t["name"]: t.get("status") for t in await c.get_workflow_tasks(changed["workflow_id"])}
            status, tasks = await _approved(c, changed["workflow_id"])
            return same_status, waiting, status, tasks, await records(same["workflow_id"]), \
                await records(changed["workflow_id"])
    same_status, waiting, status, tasks, same_rec, rec = asyncio.run(go())
    assert same_status == "completed" and same_rec["approve"]["replay_decision"] == "checked-reused"
    assert waiting["approve"] == "waiting" and waiting["publish"] != "completed", waiting
    assert rec["approve"]["replay_decision"].startswith("checked-ran"), rec["approve"]
    assert status == "completed" and tasks["publish"]["result"] == "published: NEW TEXT"


def test_replay_always_on_a_map_with_a_body_runs_its_items():
    """`replay: always` on a map with a body was kept on the map only: its items
    were checked by input and reused - items fetching live data among them
    (audit 0.5.6, R2). The map's items run again; a one-task map's did already."""
    def definition(other="result = 1"):
        return {"name": "replay-map-always", "tasks": [
            {"name": "fetch_all", "map": [1, 2], "replay": "always", "tasks": [
                py("fetch", "import time; result = time.time()")]},          # stands for live data
            py("other", other),
        ]}
    _, plan, status, tasks, rec = asyncio.run(original_and_replay(
        {"workflow": definition("result = 2")}, original=definition()))
    assert "fetch_all" in plan["rerun"] and status == "completed"
    items = [k for k in rec if k.startswith("fetch[")]
    assert sorted(items) == ["fetch[0]", "fetch[1]"]
    assert all("reused_from" not in rec[k] for k in items), {k: rec[k].get("reused_from") for k in items}


def test_a_task_run_with_other_handler_defaults_is_not_reused():
    """Handler defaults from gleitzeit.yaml (default_model, default_options, the
    Python mode) decide a result too: a task that ran with others is not reused -
    planned (a task of the definition) or checked by input (a map item) (audit
    0.5.6, R4). The original's record is changed as if gleitzeit.yaml had been
    different then."""
    from gleitzeit.core import handler_defaults

    def definition(a_code="result = [1, 2]", c_code="result = 'c'"):
        return {"name": "replay-defaults", "tasks": [
            py("a", a_code), py("b", "result = len(inputs['a'])", deps=["a"]), py("c", c_code),
            {"name": "m", "type": "python", "depends_on": ["a"], "map": "${a}",
             "params": {"code": "result = inputs['x'] * 10", "inputs": {"x": "${item}"}}}]}

    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow(definition())).workflow_id
            assert (await finish(c, wf))[0] == "completed"
            r = aioredis.from_url(REDIS_URL)
            try:
                then = {}
                for t in await c.get_workflow_tasks(wf):
                    t = t if isinstance(t, dict) else t.__dict__
                    key = sh.get_task_key(t["task_id"], wf).encode()
                    then[t["name"]] = await r.hget(key, handler_defaults.FIELD)
                    if t["name"] in ("b", "m[0]"):
                        await r.hset(key, handler_defaults.FIELD,
                                     handler_defaults.encode({"mode": "container", "image": "gleitzeit:old"}))
            finally:
                await r.aclose()
            assert json.loads(then["a"]) == {"mode": "subprocess"}          # recorded when it ran
            # c changes: a, b and m are planned for reuse - b ran with other defaults
            planned = await c.replay_workflow(wf, workflow=definition(c_code="result = 'c2'"))
            assert (await finish(c, planned["workflow_id"]))[0] == "completed"
            # a's code changes, its output not: m's items are checked one by one
            checked = await c.replay_workflow(wf, workflow=definition(a_code="result = [1, 2]  # same"))
            assert (await finish(c, checked["workflow_id"]))[0] == "completed"
            return planned, await records(planned["workflow_id"]), await records(checked["workflow_id"])

    planned, p_rec, c_rec = asyncio.run(go())
    assert "b" in planned["rerun"] and "b" not in planned["reused"] and "a" in planned["reused"]
    # a map whose item ran with other defaults is not reused whole (adversarial audit R01):
    # it runs again, its item with the same defaults is reused, the other runs
    assert "m" in planned["rerun"] and "m" not in planned["reused"]
    assert "reused_from" not in p_rec["m[0]"] and "reused_from" in p_rec["m[1]"]
    assert "reused_from" not in p_rec["b"] and "reused_from" in p_rec["a"]
    assert "reused_from" not in c_rec["m[0]"] and "reused_from" in c_rec["m[1]"]
