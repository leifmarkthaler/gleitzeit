"""
Recording, replay and lineage against a running Gleitzeit (`gleitzeit serve`).

Tasks append to a file in tmp_path, so the tests see which tasks really ran
again and which were reused.
"""

import asyncio
import json

import pytest

from conftest import API_URL
from gleitzeit.client import GleitzeitClient
from test_e2e import finish, py

pytestmark = pytest.mark.api


def counting(path, name, expr):
    """Python task code: note that `name` ran, then compute `expr`."""
    return f"open({str(path)!r}, 'a').write({name!r} + '\\n')\nresult = {expr}"


def runs(path):
    return path.read_text().split() if path.exists() else []


def chain(path, b_expr="inputs['a'] + 1"):
    return {"name": "replay-chain", "tasks": [
        py("a", counting(path, "a", "21")),
        py("b", counting(path, "b", b_expr), deps=["a"]),
        py("c", counting(path, "c", "inputs['b'] * 2"), deps=["b"]),
    ]}


async def submit_and_finish(c, workflow):
    wf = (await c.submit_workflow(workflow)).workflow_id
    return wf, *await finish(c, wf)


async def wait_replay(c, response):
    status, tasks = await finish(c, response["workflow_id"])
    return status, tasks


# ---------------------------------------------------------------- recording

async def test_attempts_and_resolved_input_are_recorded(tmp_path):
    async with GleitzeitClient(API_URL) as c:
        wf, status, tasks = await submit_and_finish(c, chain(tmp_path / "log"))
        assert status == "completed"
        record = await c.get_task_attempts(tasks["b"]["task_id"])
    assert record["input"]["inputs"]["a"] == 21            # what b actually received
    (attempt,) = record["attempts"]
    assert attempt["attempt"] == 1 and attempt["status"] == "completed"
    assert attempt["worker_id"] and attempt["finished_at"] >= attempt["started_at"]


async def test_failed_attempts_keep_their_errors(tmp_path):
    async with GleitzeitClient(API_URL) as c:
        wf, status, tasks = await submit_and_finish(c, {"name": "fails", "tasks": [
            py("boom", "raise ValueError('first')")]})
        record = await c.get_task_attempts(tasks["boom"]["task_id"])
    assert status == "failed"
    assert record["attempts"][-1]["status"] == "failed"
    assert "ValueError: first" in record["attempts"][-1]["error"]


# ---------------------------------------------------------------- workflow replay

async def test_plain_replay_runs_everything_again(tmp_path):
    log = tmp_path / "log"
    async with GleitzeitClient(API_URL) as c:
        wf, *_ = await submit_and_finish(c, chain(log))
        r = await c.replay_workflow(wf)
        status, tasks = await wait_replay(c, r)
        lineage = await c.get_lineage(r["workflow_id"])
        original = await c.get_lineage(wf)
    assert status == "completed" and r["reused"] == []
    assert runs(log) == ["a", "b", "c", "a", "b", "c"]
    assert tasks["c"]["result"] == 44
    assert [a["workflow_id"] for a in lineage["ancestors"]] == [wf]
    assert r["workflow_id"] in [x["workflow_id"] for x in original["replays"]]


async def test_replay_from_task_reuses_upstream(tmp_path):
    log = tmp_path / "log"
    async with GleitzeitClient(API_URL) as c:
        wf, *_ = await submit_and_finish(c, chain(log))
        r = await c.replay_workflow(wf, from_task="b")
        status, tasks = await wait_replay(c, r)
        a_record = await c.get_task_attempts(tasks["a"]["task_id"])
    assert (r["rerun"], r["reused"]) == (["b", "c"], ["a"])
    assert status == "completed" and runs(log) == ["a", "b", "c", "b", "c"]   # a did not run again
    assert tasks["a"]["result"] == 21 and tasks["c"]["result"] == 44
    assert a_record["reused_from"].startswith(wf + "/") and a_record["attempts"] == []


async def test_replay_with_corrected_definition(tmp_path):
    log = tmp_path / "log"
    async with GleitzeitClient(API_URL) as c:
        wf, status, _ = await submit_and_finish(c, chain(log, b_expr="inputs['a'] / 0"))
        assert status == "failed"
        r = await c.replay_workflow(wf, workflow=chain(log, b_expr="inputs['a'] * 10"))
        status, tasks = await wait_replay(c, r)
        lineage = await c.get_lineage(r["workflow_id"])
    assert r["definition_changed"] and r["changed"] == ["b"] and r["reused"] == ["a"]
    assert status == "completed" and tasks["c"]["result"] == 420
    assert runs(log) == ["a", "b", "b", "c"]
    assert lineage["changes"]["changed"] == ["b"]
    assert lineage["workflow"]["replay_definition_changed"] == "1"


async def test_replay_is_refused_while_running_and_for_unknown_tasks(tmp_path):
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "slow", "tasks": [
            py("s", "import time; time.sleep(3); result = 1")]})).workflow_id
        await asyncio.sleep(1)
        with pytest.raises(Exception, match="Only finished workflows"):
            await c.replay_workflow(wf)
        await finish(c, wf)
        with pytest.raises(Exception, match="nope"):
            await c.replay_workflow(wf, from_task="nope")


# ---------------------------------------------------------------- single task replay

async def test_task_replay_uses_the_recorded_input(tmp_path):
    log = tmp_path / "log"
    async with GleitzeitClient(API_URL) as c:
        wf, _, tasks = await submit_and_finish(c, chain(log))
        b = tasks["b"]["task_id"]
        same = await c.replay_task(b)
        changed = await c.replay_task(b, params={"code": "result = inputs['a'] * 3"})
        s1, t1 = await finish(c, same["workflow_id"])
        s2, t2 = await finish(c, changed["workflow_id"])
        lineage = await c.get_lineage(same["workflow_id"])
    assert (s1, t1["b"]["result"]) == ("completed", 22)        # same input, same result
    assert (s2, t2["b"]["result"]) == ("completed", 63)        # recorded inputs, changed code
    assert runs(log) == ["a", "b", "c", "b"]                   # only b ran (the counting copy)
    assert lineage["workflow"]["replay_of_task"] == b


async def test_large_input_is_reconstructed_not_copied():
    big = 300_000   # above the old 256 KB recording limit
    async with GleitzeitClient(API_URL) as c:
        wf, status, tasks = await submit_and_finish(c, {"name": "big-input", "tasks": [
            py("doc", f"result = {{'text': 'x' * {big}}}"),
            {"name": "use", "type": "python", "depends_on": ["doc"], "params": {
                "inputs": {"t": "${doc.text}"},
                "code": "result = {'keys': sorted(inputs), 'len_t': len(inputs['t']), "
                        "'len_doc': len(inputs['doc']['text'])}"}},
        ]})
        record = await c.get_task_attempts(tasks["use"]["task_id"])
        replayed = await c.replay_task(tasks["use"]["task_id"])
        r_status, r_tasks = await finish(c, replayed["workflow_id"])
    seen = tasks["use"]["result"]
    assert status == "completed" and seen == {"keys": ["doc", "t"], "len_t": big, "len_doc": big}
    # reconstructed input == what the task received - with the large values as
    # blob references (the handler got them materialised)
    from gleitzeit.core.blobs import is_ref
    inputs = record["input"]["inputs"]
    assert sorted(inputs) == seen["keys"] and record["input_missing"] == []
    assert is_ref(inputs["t"]) and inputs["t"]["size"] == big + 2           # the JSON string
    assert is_ref(inputs["doc"]) and inputs["doc"]["size"] > big
    # nothing copied into the task record
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    from gleitzeit.core.sharding import default_sharding as sh
    r = aioredis.from_url(REDIS_URL)
    fields = await r.hkeys(sh.get_task_key(tasks["use"]["task_id"], wf))
    await r.aclose()
    assert b"input" not in fields
    # and the task replay with the reconstructed input gives the same answer
    assert (r_status, r_tasks["use"]["result"]) == ("completed", seen)


async def test_large_results_are_stored_once_and_read_back():
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    from gleitzeit.core import blobs
    from gleitzeit.core.sharding import default_sharding as sh
    big = blobs.THRESHOLD * 3
    async with GleitzeitClient(API_URL) as c:
        wf, status, tasks = await submit_and_finish(c, {"name": "blobs", "tasks": [
            py("doc", f"result = {{'text': 'x' * {big}}}"),
            py("same", f"result = {{'text': 'x' * {big}}}"),                  # identical content
            {"name": "use", "type": "python", "depends_on": ["doc", "same"], "params": {
                "inputs": {"embedded": "len=${doc.text}"},
                "code": "result = [len(inputs['doc']['text']), len(inputs['same']['text']), "
                        "inputs['embedded'][:4], len(inputs['embedded'])]"}},
        ]})
        doc_result = await c.get_task_result(tasks["doc"]["task_id"])
        replay = await c.replay_workflow(wf, from_task="use")
        r_status, r_tasks = await finish(c, replay["workflow_id"])
    assert status == "completed"
    assert tasks["use"]["result"] == [big, big, "len=", big + 4]     # handlers saw real values
    assert doc_result == {"text": "x" * big}                         # the API returns the value

    r = aioredis.from_url(REDIS_URL)
    stored = json.loads(await r.hget(sh.get_task_key(tasks["doc"]["task_id"], wf), "result"))
    blob_keys = [k async for k in r.scan_iter(match=f"*:blob:{wf}:*".encode(), count=1000)]
    reused = json.loads(await r.hget(sh.get_task_key(r_tasks["doc"]["task_id"], replay["workflow_id"]), "result"))
    await r.aclose()
    assert blobs.is_ref(stored) and stored["size"] > big                # the task holds a reference
    # doc and same share one blob; ${doc.text} (a large field) is a blob of its own
    assert len(blob_keys) == 2
    assert r_status == "completed" and reused["run"] == replay["workflow_id"]   # copied into the replay


# ---------------------------------------------------------------- reusing a map's unchanged instances

def papers(path, parse_expr):
    """A map like the paper download: per item fetch (expensive) -> parse."""
    from test_map_e2e import body_map, step
    return {"name": "replay-map-body", "tasks": [
        py("items", "result = ['PMC1', 'PMC2', 'PMC3']"),
        body_map("papers", "${items}", [
            step("fetch", counting(path, "fetch", "'<xml ' + inputs['id'] + '>'"), id="${item}"),
            step("parse", counting(path, "parse", parse_expr), ["fetch"], xml="${fetch}"),
        ], deps=["items"]),
        py("catalog", counting(path, "catalog", "inputs['papers']"), deps=["papers"]),
    ]}


async def test_a_changed_map_body_reuses_the_unchanged_instances(tmp_path):
    """A corrected parse runs parse[i] again - fetch[i], with the same work and
    the same input, reuses the original's result. It ran every instance again."""
    log = tmp_path / "log"
    async with GleitzeitClient(API_URL) as c:
        wf, status, tasks = await submit_and_finish(c, papers(log, "inputs['xml'].upper()"))
        assert status == "completed" and tasks["catalog"]["result"] == ["<XML PMC1>", "<XML PMC2>", "<XML PMC3>"]
        log.write_text("")
        replay = await c.replay_workflow(wf, workflow=papers(log, "inputs['xml'].title()"))
        assert replay["changed"] == ["papers"]
        status, again = await wait_replay(c, replay)
    assert status == "completed"
    assert again["catalog"]["result"] == ["<Xml Pmc1>", "<Xml Pmc2>", "<Xml Pmc3>"]
    assert sorted(runs(log)) == ["catalog", "parse", "parse", "parse"]           # no fetch ran again
    for i in range(3):
        assert again[f"fetch[{i}]"]["reused_from"] == f"{wf}/{tasks[f'fetch[{i}]']['task_id']}"
        assert "reused_from" not in again[f"parse[{i}]"]


def shell_papers(path, items):
    """fetch as a program that gets only its item (like the HTTP fetch of a paper) -
    a Python task would get every dependency's result in `inputs`, so a changed
    list would be a changed input for each of them."""
    from test_map_e2e import body_map, step
    return {"name": "replay-map-shell", "tasks": [
        py("items", f"result = {items!r}"),
        body_map("papers", "${items}", [
            {"name": "fetch", "type": "shell", "params": {
                "command": "sh", "args": ["-c", f"echo fetch >> {path}; printf '<xml %s>' \"$0\"", "${item}"]}},
            step("parse", counting(path, "parse", "inputs['xml']['stdout'].upper()"), ["fetch"], xml="${fetch}"),
        ], deps=["items"]),
    ]}


async def test_an_instance_with_a_changed_input_runs_again(tmp_path):
    """Only the same input counts: the item that changed runs its fetch - and
    its parse - again; the other items reuse both (same work, same input)."""
    log = tmp_path / "log"
    async with GleitzeitClient(API_URL) as c:
        wf, status, _ = await submit_and_finish(c, shell_papers(log, ["PMC1", "PMC2", "PMC3"]))
        assert status == "completed"
        log.write_text("")
        status, again = await wait_replay(c, await c.replay_workflow(
            wf, workflow=shell_papers(log, ["PMC1", "PMC9", "PMC3"])))
    assert status == "completed"
    assert sorted(runs(log)) == ["fetch", "parse"]                     # only item 1 ran again
    assert "reused_from" not in again["fetch[1]"] and "reused_from" not in again["parse[1]"]
    for i in (0, 2):
        assert "reused_from" in again[f"fetch[{i}]"] and "reused_from" in again[f"parse[{i}]"]
    assert again["parse[1]"]["result"] == "<XML PMC9>"


async def test_a_python_instance_sees_every_dependency(tmp_path):
    """A Python task gets its dependencies' results in `inputs` - a changed list
    is a changed input for every instance: all run again (correctly)."""
    log = tmp_path / "log"
    async with GleitzeitClient(API_URL) as c:
        wf, status, _ = await submit_and_finish(c, papers(log, "inputs['xml'].upper()"))
        changed = papers(log, "inputs['xml'].upper()")
        changed["tasks"][0]["params"]["code"] = "result = ['PMC1', 'PMC9', 'PMC3']"
        log.write_text("")
        status, again = await wait_replay(c, await c.replay_workflow(wf, workflow=changed))
    assert status == "completed"
    assert runs(log).count("fetch") == 3 and not any("reused_from" in again[f"fetch[{i}]"] for i in range(3))


def a_loop(path, revise_suffix):
    """Two rounds of critique -> revise; critique only reads the text it gets."""
    return {"name": "replay-loop", "tasks": [
        py("draft", "result = {'stdout': 'x'}"),             # the shape of revise's result
        {"name": "polish", "depends_on": ["draft"], "loop": {"start": "${draft}", "max_iterations": 2, "tasks": [
            {"name": "critique", "type": "shell", "params": {
                "command": "sh", "args": ["-c", f"echo critique >> {path}; printf 'ok %s' \"$0\"", "${previous.stdout}"]}},
            {"name": "revise", "type": "shell", "depends_on": ["critique"], "params": {
                "command": "sh", "args": ["-c", f"echo revise >> {path}; printf '%s{revise_suffix}' \"$0\"",
                                          "${previous.stdout}"]}},
        ]}},
    ]}


async def test_a_changed_loop_body_reuses_what_did_not_change(tmp_path):
    """revise changed: round 1's critique (same input) is reused; its revise runs
    again - and round 2 gets a new text, so all of round 2 runs again."""
    log = tmp_path / "log"
    async with GleitzeitClient(API_URL) as c:
        wf, status, tasks = await submit_and_finish(c, a_loop(log, "+"))
        assert status == "completed" and tasks["polish"]["result"]["stdout"] == "x++"
        log.write_text("")
        replay = await c.replay_workflow(wf, workflow=a_loop(log, "!"))
        assert replay["changed"] == ["polish"]
        status, again = await wait_replay(c, replay)
    assert status == "completed" and again["polish"]["result"]["stdout"] == "x!!"
    assert sorted(runs(log)) == ["critique", "revise", "revise"]          # not round 1's critique
    assert "reused_from" in again["critique#1"] and "reused_from" not in again["critique#2"]


async def test_a_replay_fills_the_gaps_of_a_tolerant_map(tmp_path):
    """join: all_done completes a map with None for a failed item. A replay
    reused it as a whole - the gap stayed. Now the map runs again and only the
    failed item does work; the others are reused."""
    from test_map_e2e import body_map, step
    log, fixed = tmp_path / "log", tmp_path / "fixed"

    def workflow(summary_code):
        return {"name": "replay-gaps", "tasks": [
            py("items", "result = ['a', 'b', 'c']"),
            body_map("papers", "${items}", [
                {"name": "work", "type": "shell", "params": {"command": "sh", "args": [
                    "-c", f"echo work >> {log}; if [ \"$0\" = b ] && [ ! -e {fixed} ]; then exit 3; fi; printf '%s!' \"$0\"",
                    "${item}"]}},
            ], deps=["items"], join="all_done"),
            py("summary", summary_code, deps=["papers"]),
        ]}
    async with GleitzeitClient(API_URL) as c:
        wf, status, tasks = await submit_and_finish(c, workflow("result = [p and p['stdout'] for p in inputs['papers']]"))
        assert tasks["summary"]["result"] == ["a!", None, "c!"]                 # the gap
        fixed.write_text("")                                                   # the cause is fixed
        log.write_text("")
        # only summary changed - papers completed (all_done) and used to be reused with its gap
        replay = await c.replay_workflow(wf, workflow=workflow("result = [p and p['stdout'] for p in inputs['papers'] if p]"))
        assert replay["changed"] == ["summary"] and "papers" in replay["rerun"] and "items" in replay["reused"]
        status, again = await wait_replay(c, replay)
    assert status == "completed" and again["summary"]["result"] == ["a!", "b!", "c!"]
    assert runs(log) == ["work"]                                               # only item b ran
    assert "reused_from" in again["work[0]"] and "reused_from" in again["work[2]"]


async def test_the_gaps_of_a_tolerant_map_are_filled_also_when_the_original_is_archived(tmp_path):
    """The same once the original run is archived: the archived branch counted
    the map as completed and reused it whole - None stayed for the failed item
    (audit 0.5.6, R3)."""
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    from gleitzeit.core.archive import archive_now, get_archive
    from test_map_e2e import body_map
    log, fixed = tmp_path / "log", tmp_path / "fixed"

    def workflow(summary_code):
        return {"name": "replay-gaps-archived", "tasks": [
            py("items", "result = ['a', 'b', 'c']"),
            body_map("papers", "${items}", [
                {"name": "work", "type": "shell", "params": {"command": "sh", "args": [
                    "-c", f"echo work >> {log}; if [ \"$0\" = b ] && [ ! -e {fixed} ]; then exit 3; fi; printf '%s!' \"$0\"",
                    "${item}"]}},
            ], deps=["items"], join="all_done"),
            py("summary", summary_code, deps=["papers"]),
        ]}
    async with GleitzeitClient(API_URL) as c:
        wf, status, tasks = await submit_and_finish(c, workflow("result = [p and p['stdout'] for p in inputs['papers']]"))
        assert tasks["summary"]["result"] == ["a!", None, "c!"]
        r = aioredis.from_url(REDIS_URL)
        try:
            assert (await archive_now(r, get_archive(), [wf]))["archived"] == [wf]
        finally:
            await r.aclose()
        fixed.write_text("")
        log.write_text("")
        replay = await c.replay_workflow(wf, workflow=workflow("result = [p and p['stdout'] for p in inputs['papers'] if p]"))
        assert "papers" in replay["rerun"], replay
        status, again = await wait_replay(c, replay)
    assert status == "completed" and again["summary"]["result"] == ["a!", "b!", "c!"]
