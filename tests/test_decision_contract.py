"""
The decision contract is versioned at its source and in its record; earlier records keep their rules.

Through `gleitzeit serve` in the isolated stack, against a synthetic model on localhost:11434 (the
stack's Ollama and the loopback hosted endpoint `stack-hosted`):

- a decision made now names its contract in its definition (the model call marked as a decision's,
  the reading of the visible content, contract 2) and its record says format 2; the answer hash is
  the hash of the original content; a transformed hosted answer is marked;
- an ordinary model task in the same run, given the same reply, keeps its ordinary result;
- a decision defined in the earlier form (no contract, as recorded before the contract was
  versioned) still runs and verifies under its own rules; its record is not rewritten and has no
  format field;
- a replay of such a run verifies under the earlier rules; a replay of a new run under the new;
- single changes to a recorded decision fail for a named reason on live records and on the same
  run read back from the archive, while the neighbouring decision still verifies: the original
  content (also when the display text stays identical), its state, its hash, the display text,
  the transformation list, a reasoning field added, the record's format deleted or changed, the
  visible evidence removed, the contract removed from the source.
"""

import asyncio
import copy
import hashlib
import json

import pytest
import redis.asyncio as aioredis

import gleitzeit as gz
from gleitzeit import decisions
from gleitzeit.client import GleitzeitClient
from gleitzeit.core.archive import archive_run, get_archive
from conftest import API_URL, REDIS_URL

from model_fakes import chat_reply, generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434
from test_decision_check import _manifest, _edit_result

pytestmark = pytest.mark.api

FLAG = {"type": "object", "required": ["ok"], "additionalProperties": False,
        "properties": {"ok": {"type": "boolean"}}}
OBJECT = '{"ok": true}'


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _named(manifest, key):
    return next(e for e in manifest["tasks"] if e.get("key") == key)


def _result(entry):
    raw = entry["state"]["result"]
    return json.loads(raw) if isinstance(raw, str) else raw


def _check(manifest):
    return asyncio.run(decisions.check(copy.deepcopy(manifest)))


def _by_key(manifest, report):
    keys = {e["task_id"]: e.get("key") for e in manifest["tasks"]}
    return {keys[d["task"]]: d for d in report["decisions"]}


def _graph_copies(manifest, key):
    """Every stored copy of the task's definition (its source): the graph's node objects and the
    definitions the manifest and its commits keep."""
    def named(t):
        return isinstance(t, dict) and "params" in t and key in (t.get("key"), t.get("name"))
    found = []
    for obj in manifest["graph"]["objects"].values():
        if named(obj):
            found.append(obj)
        for t in (obj.get("tasks") or []) if isinstance(obj, dict) else []:
            if named(t):
                found.append(t)
    found += [t for t in (manifest.get("definition") or {}).get("tasks", []) if named(t)]
    assert found, f"{key} is not in the graph"
    return found


def _graph_task(manifest, key):
    return _graph_copies(manifest, key)[0]


# --------------------------------------------------------------------------- the run

@gz.workflow
def three_decisions():
    gz.model_decision("ollama:qwen-synthetic:1b", "local", FLAG, options={"temperature": 0}, name="local")
    gz.model_decision("openai:stack-hosted/synthetic-model", "hosted", FLAG, name="hosted")
    gz.model_decision("openai:stack-hosted/synthetic-model", "null content", FLAG, name="empty")
    gz.ollama("ordinary local", "qwen-synthetic:1b", name="plain_local")
    gz.openai("ordinary hosted", "synthetic-model", endpoint="stack-hosted", name="plain_hosted")


@pytest.fixture
def recorded(ollama):
    """One run: a local, a hosted (transformed: whitespace around the object) and a hosted decision
    with null content; and ordinary model tasks given the same replies. Its live manifest, and the
    same run archived and read back."""
    ollama.routes = {
        "local": (0, generate_reply(OBJECT, extra={"thinking": "private"})),
        "ordinary local": (0, generate_reply(OBJECT, extra={"thinking": "private"})),
        "hosted": (0, chat_reply(" " + OBJECT + "\n", message_extra={"reasoning_content": "private"})),
        "ordinary hosted": (0, chat_reply(" " + OBJECT + "\n", message_extra={"reasoning_content": "private"})),
        "null content": (0, chat_reply(None)),
    }
    run = three_decisions.run(api_url=API_URL, timeout=120)
    assert run.ok, run.errors
    live = asyncio.run(_manifest(run.workflow_id))

    async def archive():
        r = aioredis.from_url(REDIS_URL)
        try:
            await archive_run(r, get_archive(), run.workflow_id)
        finally:
            await r.aclose()
        return await get_archive().get_run(run.workflow_id)
    archived = asyncio.run(archive())
    assert archived is not None
    return run, {"live": live, "archived": archived}


def test_the_contract_is_in_the_source_and_the_record(recorded):
    run, manifests = recorded
    m = manifests["live"]
    for name in ("local", "hosted", "empty"):
        assert _graph_task(m, name)["params"]["contract"] == 2
        assert _graph_task(m, f"{name}_read")["params"]["contract"] == 2
        assert "visible" in _graph_task(m, f"{name}_read")["params"]
        assert "text" not in _graph_task(m, f"{name}_read")["params"]
        assert _graph_task(m, f"{name}_model")["params"]["answer_evidence"] == "visible-v1"
        assert run[name]["format"] == 2

    hosted = run["hosted"]
    original = " " + OBJECT + "\n"
    assert hosted["status"] == "accepted"
    assert hosted["hashes"]["answer_sha256"] == _sha(original)
    assert hosted["answer"] == {"state": "present", "original_sha256": _sha(original), "original_chars": len(original),
                                "derived_sha256": _sha(OBJECT), "transformations": ["stripped surrounding whitespace"],
                                "transformed": True, "withheld": ["reasoning_content"]}
    assert run["local"]["answer"]["transformed"] is False and run["local"]["answer"]["withheld"] == ["thinking"]
    empty = run["empty"]
    assert empty["status"] == "rejected" and empty["answer"]["state"] == "null"
    assert empty["hashes"]["answer_sha256"] is None and "null" in empty["rejection"]["reason"]
    assert "private" not in json.dumps(_result(_named(m, "hosted_model")))
    assert "private" not in json.dumps(_result(_named(m, "local_model")))

    for source in ("live", "archived"):
        report = _check(manifests[source])
        assert report["verified"], report
        assert {d["contract"] for d in report["decisions"]} == {2}


def test_ordinary_model_tasks_in_the_same_run_keep_their_results(recorded):
    _, manifests = recorded
    m = manifests["live"]
    local, hosted = _result(_named(m, "plain_local")), _result(_named(m, "plain_hosted"))
    assert "visible" not in local and "withheld" not in local and local["response"] == OBJECT
    assert "visible" not in hosted and "withheld" not in hosted
    assert hosted["response"] == OBJECT and hosted["message"]["reasoning_content"] == "private"


# --------------------------------------------------------------------------- single changes

def _model(m, name):
    return _named(m, f"{name}_model")


def _swap_original(new):
    def edit(v):
        v["visible"].update(text=new, sha256=_sha(new), chars=len(new))
    return edit


MUTATIONS = {
    # the original changed, its hash kept
    "original text": ("hosted", lambda m: _edit_result(_model(m, "hosted"),
                                                       lambda v: v["visible"].update(text=" " + '{"ok": false}' + "\n"))),
    # the original changed consistently (text, hash, length) - the display text and the
    # transformations are exactly the same as before
    "original under an unchanged display text": ("hosted", lambda m: _edit_result(
        _model(m, "hosted"), _swap_original(" " + OBJECT + "\n"))),
    "original hash": ("local", lambda m: _edit_result(_model(m, "local"),
                                                      lambda v: v["visible"].update(sha256=_sha("x")))),
    "state null to missing": ("empty", lambda m: _edit_result(_model(m, "empty"),
                                                              lambda v: v["visible"].update(state="missing"))),
    "state null to empty": ("empty", lambda m: _edit_result(
        _model(m, "empty"), lambda v: v["visible"].update(state="empty", text="", sha256=_sha(""), chars=0))),
    "display text": ("hosted", lambda m: _edit_result(_model(m, "hosted"),
                                                      lambda v: (v.update(response=" " + OBJECT),
                                                                 v["message"].update(content=" " + OBJECT)))),
    "transformation list": ("hosted", lambda m: _edit_result(
        _model(m, "hosted"), lambda v: v["completion"].update(transformations=[]))),
    "a reasoning field added": ("hosted", lambda m: _edit_result(
        _model(m, "hosted"), lambda v: v["message"].update(reasoning_content="private"))),
    "record format deleted": ("local", lambda m: _edit_result(_named(m, "local"), lambda v: v.pop("format"))),
    "record format changed": ("local", lambda m: _edit_result(_named(m, "local"), lambda v: v.update(format=1))),
    "visible evidence removed": ("local", lambda m: _edit_result(_model(m, "local"), lambda v: v.pop("visible"))),
    "transformed marker": ("hosted", lambda m: _edit_result(
        _named(m, "hosted"), lambda v: v["answer"].update(transformed=False))),
}


@pytest.mark.parametrize("source", ["live", "archived"])
@pytest.mark.parametrize("what", sorted(MUTATIONS))
def test_a_single_change_fails_for_a_named_reason_and_the_neighbours_verify(ollama, recorded, source, what):
    _, manifests = recorded
    changed, mutate = MUTATIONS[what]
    altered = copy.deepcopy(manifests[source])
    mutate(altered)
    calls = len(ollama.inference())
    report = _check(altered)
    assert len(ollama.inference()) == calls                     # checking makes no model request
    assert not report["verified"]
    by_name = _by_key(altered, report)
    bad = by_name[changed]
    print(f"MUTATION {source} {what}: {bad['verdict']} - {bad['problems']}")
    assert bad["verdict"] in ("inconsistent", "incomplete") and bad["problems"]
    for name, d in by_name.items():
        if name != changed:
            assert d["verdict"] == "verified", (name, d)


@pytest.mark.parametrize("source", ["live", "archived"])
def test_a_contract_removed_from_the_source_is_not_verified(recorded, source):
    _, manifests = recorded
    altered = copy.deepcopy(manifests[source])
    for copy_ in _graph_copies(altered, "local"):
        copy_["params"].pop("contract", None)
    report = _check(altered)
    assert not report["verified"]
    found = _by_key(altered, report).get("local")
    assert found is None or found["verdict"] != "verified"


# --------------------------------------------------------------------------- the earlier form

def _earlier_form(definition):
    """The definition as decisions were defined before the contract was versioned: no contract, the
    model call unmarked, the reading of the display text."""
    d = copy.deepcopy(definition)
    for t in d["tasks"]:
        params = t.get("params") or {}
        params.pop("answer_evidence", None)
        params.pop("contract", None)
        if t.get("method") == "json/read":
            visible = params.pop("visible")
            params["text"] = visible.replace(".visible}", ".response}")
    return d


@gz.workflow
def choose_then_consume():
    d = gz.model_decision("ollama:qwen-synthetic:1b", "choose", FLAG, reader="compat-v0", name="choice")
    gz.python("result = inputs['d']['status']", d=d, name="consumer")


def _submit(definition):
    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow(definition)).workflow_id
            await c.wait_for_workflow(wf, timeout=120)
            return wf
    return asyncio.run(go())


def _replay(parent, from_task):
    async def go():
        async with GleitzeitClient(API_URL) as c:
            plan = await c.replay_workflow(parent, from_task=from_task)
            await c.wait_for_workflow(plan["workflow_id"], timeout=120)
            return plan["workflow_id"]
    return asyncio.run(go())


@pytest.fixture
def earlier(ollama):
    # a legal object with a length stop: the earlier compatibility reading accepted it
    ollama.queue("ollama", generate_reply(OBJECT, done_reason="length"))
    wf = _submit(_earlier_form(choose_then_consume.to_dict()))
    manifest = asyncio.run(_manifest(wf))
    return wf, manifest


def test_an_earlier_form_decision_runs_and_verifies_under_its_own_rules(earlier):
    wf, manifest = earlier
    record = _result(_named(manifest, "choice"))
    assert "format" not in record and "answer" not in record          # the earlier record shape
    assert record["status"] == "accepted"                             # the earlier rule, kept for it
    before = json.dumps(manifest, sort_keys=True)
    report = _check(manifest)
    assert report["verified"], report
    assert report["decisions"][0]["contract"] == 1
    assert json.dumps(manifest, sort_keys=True) == before              # nothing rewritten


def test_an_earlier_form_record_given_a_format_is_not_verified(earlier):
    _, manifest = earlier
    altered = copy.deepcopy(manifest)
    _edit_result(_named(altered, "choice"), lambda v: v.update(format=2))
    report = _check(altered)
    assert not report["verified"] and report["decisions"][0]["verdict"] == "inconsistent"


@pytest.mark.parametrize("start,verdict,calls", [("choice_model", "verified", 1), ("choice_read", "reused", 0)])
def test_replays_keep_the_rules_of_their_source(ollama, earlier, start, verdict, calls):
    parent, _ = earlier
    before = len(ollama.inference())
    ollama.queue("ollama", generate_reply('{"ok": false}'))
    child = _replay(parent, start)
    assert len(ollama.inference()) - before == calls
    report = _check(asyncio.run(_manifest(child)))
    d = report["decisions"][0]
    assert d["contract"] == 1 and d["verdict"] == verdict, d


def test_a_replay_of_a_new_run_keeps_the_new_contract(ollama):
    ollama.queue("ollama", generate_reply(OBJECT, done_reason="length"))
    run = choose_then_consume.run(api_url=API_URL, timeout=120)
    assert run.ok, run.errors
    assert run["choice"]["status"] == "rejected" and run["choice"]["rejection"]["stage"] == "completion"
    ollama.queue("ollama", generate_reply('{"ok": false}'))
    child = _replay(run.workflow_id, "choice_model")
    report = _check(asyncio.run(_manifest(child)))
    d = report["decisions"][0]
    assert d["contract"] == 2 and d["verdict"] == "verified", d


def test_a_new_decision_given_an_earlier_model_result_is_not_verified(recorded):
    """A mixed record: a contract-2 decision whose model result has the earlier shape."""
    _, manifests = recorded
    altered = copy.deepcopy(manifests["live"])
    _edit_result(_model(altered, "local"), lambda v: (v.pop("visible"), v.pop("withheld")))
    report = _check(altered)
    assert _by_key(altered, report)["local"]["verdict"] in ("inconsistent", "incomplete")
