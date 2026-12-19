"""
A decision's steps must agree on the current contract before a fresh model request.

Through `gleitzeit serve` in the isolated stack against a counting synthetic model. Each run has
one decision read with `compat-v0` and a consumer of its proposal; the model answers a
schema-valid object with a length stop - which the current contract rejects and the earlier one
accepted. Definitions whose steps do not agree on the current contract are refused before any
provider request, and no proposal reaches the consumer:

- an earlier definition whose final decision step names an explicit null contract;
- a current definition whose reading step is the earlier one;
- a replay given an earlier definition whose model step carries the current marker;
- the controls: no contract at all (the earlier form), and an unsupported contract value.

The refusal says how to go on. Valid current decisions - a good completion and a length stop,
under both readers - run as before: one provider request each (counted apart from attempts), the
consumer receives exactly the decision's proposal, and the check agrees on live records and on the
archive read back. Offline, a genuine earlier archive verifies; the same archive with an explicit
null contract written into its definition does not.
"""

import asyncio
import copy
import json
from pathlib import Path

import pytest
import redis.asyncio as aioredis

import gleitzeit as gz
from gleitzeit import decisions
from gleitzeit.client import GleitzeitClient
from gleitzeit.core.archive import archive_run, get_archive
from conftest import API_URL, REDIS_URL

from model_fakes import generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434
from test_decision_check import _manifest

pytestmark = pytest.mark.api

FLAG = {"type": "object", "required": ["ok"], "additionalProperties": False,
        "properties": {"ok": {"type": "boolean"}}}
OBJECT = '{"ok": true}'
GUIDANCE = "gz.model_decision"


def _flow(reader):
    @gz.workflow
    def decide_then_consume():
        d = gz.model_decision("ollama:qwen-synthetic:1b", "decide", FLAG, reader=reader, name="choice")
        gz.python("result = inputs['d'].get('proposal')", d=d, name="consumer")
    return decide_then_consume


def _task(definition, name):
    return next(t for t in definition["tasks"] if t["name"] == name)


def _earlier(definition, *, keep_marker=False):
    """The definition as decisions were defined before the contract was versioned."""
    d = copy.deepcopy(definition)
    if not keep_marker:
        _task(d, "choice_model")["params"].pop("answer_evidence")
    read = _task(d, "choice_read")["params"]
    read.pop("contract")
    read["text"] = read.pop("visible").replace(".visible}", ".response}")
    _task(d, "choice")["params"].pop("contract")
    return d


def _explicit_null(definition):
    d = _earlier(definition)
    _task(d, "choice")["params"]["contract"] = None
    return d


def _earlier_reading(definition):
    d = copy.deepcopy(definition)
    read = _task(d, "choice_read")["params"]
    read.pop("contract")
    read["text"] = read.pop("visible").replace(".visible}", ".response}")
    return d


def _unsupported(definition):
    d = copy.deepcopy(definition)
    _task(d, "choice")["params"]["contract"] = 3
    return d


def _submit(definition):
    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow(definition)).workflow_id
            return wf, await c.wait_for_workflow(wf, timeout=90)
    return asyncio.run(go())


def _state(run_id, key):
    manifest = asyncio.run(_manifest(run_id))
    entry = next((e for e in manifest["tasks"] if e.get("key") == key), None)
    return manifest, entry


def _no_proposal_delivered(run_id):
    manifest, consumer = _state(run_id, "consumer")
    assert consumer is None or consumer["state"].get("status") != "completed", consumer
    return manifest


SUBMISSIONS = {
    "explicit null final contract": _explicit_null,
    "current definition with the earlier reading step": _earlier_reading,
    "no contract (the earlier form)": _earlier,
    "unsupported contract value": _unsupported,
}


@pytest.mark.parametrize("case", sorted(SUBMISSIONS))
def test_a_definition_whose_steps_disagree_is_refused_before_inference(ollama, case):
    ollama.queue("ollama", generate_reply(OBJECT, done_reason="length"))
    definition = SUBMISSIONS[case](_flow("compat-v0").to_dict())
    wf, done = _submit(definition)
    assert len(ollama.inference()) == 0
    assert done.status == "failed" and GUIDANCE in (done.error or ""), done
    _no_proposal_delivered(wf)


def test_a_replay_given_an_earlier_definition_with_the_current_marker_is_refused_before_inference(ollama):
    ollama.queue("ollama", generate_reply(OBJECT))
    parent = _flow("compat-v0").run(api_url=API_URL, timeout=90)
    assert parent.ok and parent["consumer"] == {"ok": True}, parent.errors
    assert len(ollama.inference()) == 1
    ollama.queue("ollama", generate_reply(OBJECT, done_reason="length"))
    corrected = _earlier(_flow("compat-v0").to_dict(), keep_marker=True)

    async def go():
        async with GleitzeitClient(API_URL) as c:
            plan = await c.replay_workflow(parent.workflow_id, from_task="choice_request", workflow=corrected)
            return plan["workflow_id"], await c.wait_for_workflow(plan["workflow_id"], timeout=90)
    child, done = asyncio.run(go())
    assert len(ollama.inference()) == 1                         # no new request
    assert done.status == "failed", done
    manifest = _no_proposal_delivered(child)
    model = next(e for e in manifest["tasks"] if e["key"] == "choice_model")
    (attempt,) = model["attempts"]
    assert attempt["status"] == "failed" and GUIDANCE in attempt["error"]
    assert attempt["failure"]["kind"] == "worker_refused"


# --------------------------------------------------------------------------- valid current decisions

def _archived(run_id):
    async def go():
        r = aioredis.from_url(REDIS_URL)
        try:
            await archive_run(r, get_archive(), run_id)
        finally:
            await r.aclose()
        return await get_archive().get_run(run_id)
    return asyncio.run(go())


def _summary(report):
    return [(d["verdict"], d["status"], d["contract"], d["model_execution"]) for d in report["decisions"]]


@pytest.mark.parametrize("reader", ["strict-v1", "compat-v0"])
@pytest.mark.parametrize("completion,proposal", [("stop", {"ok": True}), ("length", None)])
def test_a_valid_current_decision_runs_as_before(ollama, reader, completion, proposal):
    ollama.queue("ollama", generate_reply(OBJECT, done_reason=completion))
    run = _flow(reader).run(api_url=API_URL, timeout=90)
    assert run.ok, run.errors
    assert len(ollama.inference()) == 1                         # provider requests
    live, model = _state(run.workflow_id, "choice_model")
    assert len(model["attempts"]) == 1                          # Gleitzeit's attempts, counted apart
    assert run["choice"]["proposal"] == proposal and run["consumer"] == proposal
    assert run["choice"]["status"] == ("accepted" if proposal else "rejected")
    live_report = asyncio.run(decisions.check(copy.deepcopy(live)))
    archived_report = asyncio.run(decisions.check(copy.deepcopy(_archived(run.workflow_id))))
    assert live_report["verified"] and archived_report["verified"], (live_report, archived_report)
    assert _summary(live_report) == _summary(archived_report) == [
        ("verified", "accepted" if proposal else "rejected", 2, "fresh")]


# --------------------------------------------------------------------------- offline

def _genuine():
    data = Path(__file__).parent / "data" / "decision_contract1_archives.json"
    return next(m for m in json.loads(data.read_text()) if m["name"] == "contract1_single")


def test_the_check_tells_an_unsupported_definition_from_genuine_earlier_evidence():
    genuine = _genuine()
    report = asyncio.run(decisions.check(copy.deepcopy(genuine)))
    assert report["verified"] and {d["contract"] for d in report["decisions"]} == {1}

    altered = copy.deepcopy(genuine)
    copies = [t for obj in altered["graph"]["objects"].values() for t in
              ([obj] if isinstance(obj, dict) and "params" in obj else
               [x for x in (obj.get("tasks") or []) if isinstance(x, dict)] if isinstance(obj, dict) else [])
              if t.get("method") == "json/decision" and "choice" in (t.get("key"), t.get("name"))]
    copies += [t for t in altered["definition"]["tasks"] if t.get("key") == "choice"]
    assert copies
    for t in copies:
        t["params"]["contract"] = None
    report = asyncio.run(decisions.check(altered))
    keys = {e["task_id"]: e.get("key") for e in altered["tasks"]}
    choice = next((d for d in report["decisions"] if keys.get(d["task"]) == "choice"), None)
    assert not report["verified"]
    assert choice is None or choice["verdict"] != "verified", choice
