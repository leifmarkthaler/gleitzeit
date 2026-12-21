"""Replay's input comparison through `gleitzeit serve` in the isolated stack.

1. A producer returns a mapping with a literal `$blob` key, a consumer reads it, and a replay
   changes only the value beside that key: the consumer's input changed, so an ordinary replay runs
   it and a protected replay (`require_reuse`) refuses it. The same with a plain key: unchanged.
2. A producer returns a large value, stored as a genuine blob reference: an unchanged value is
   still the same input (the consumer is reused), a changed one is not.
3. A structured model decision whose JSON schema declares a property named `$blob`: a replay that
   changes another property of the schema asks the model again (ordinary) or is refused before
   any request (protected); with the schema unchanged the model step is reused, with no request.
4. Valid replays under the planner's documented rules (core/replay.py, `plan`): a plain unchanged
   replay runs everything again; a replay from the consumer reuses the producer; adding an
   unrelated task leaves the rest reused, protected or not.

Every run a case submits is settled when the case ends, whether it passes or fails: a run still
going is cancelled and waited for. Model cases count only the requests that carry their own tag.
"""

import asyncio
import json
import time
import uuid

import pytest

import gleitzeit as gz
from conftest import API_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core import blobs

from model_fakes import generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434
from test_required_reuse_e2e import states, summary

pytestmark = pytest.mark.api

FINAL = ("completed", "failed", "cancelled")
_SUBMITTED = []                       # every run id a case of this module submitted


async def _settle(run_ids, timeout=90):
    """Cancel what is still going and wait until every run is final; the runs that would not."""
    open_runs = []
    async with GleitzeitClient(API_URL) as c:
        for run_id in run_ids:
            try:
                if (await c.get_workflow_status(run_id)).status not in FINAL:
                    await c.cancel_workflow(run_id)
            except Exception as e:                      # noqa: BLE001 - reported below
                print("SETTLE could not cancel", run_id, e)
        deadline = time.monotonic() + timeout
        for run_id in run_ids:
            while True:
                try:
                    if (await c.get_workflow_status(run_id)).status in FINAL:
                        break
                except Exception:                       # noqa: BLE001 - not readable yet
                    pass
                if time.monotonic() > deadline:
                    open_runs.append(run_id)
                    break
                await asyncio.sleep(0.5)
    return open_runs


@pytest.fixture(autouse=True)
def settled_runs():
    start = len(_SUBMITTED)
    yield
    mine = _SUBMITTED[start:]
    open_runs = asyncio.run(_settle(mine))
    print("SETTLED", len(mine), "runs; still open:", open_runs)
    assert not open_runs, f"runs of this case did not settle: {open_runs}"


def _track(run_id):
    _SUBMITTED.append(run_id)
    return run_id


def _submit(definition):
    async def go():
        async with GleitzeitClient(API_URL) as c:
            run_id = _track((await c.submit_workflow(definition)).workflow_id)
            return run_id, (await c.wait_for_workflow(run_id, timeout=120)).status
    run_id, status = asyncio.run(go())
    assert status == "completed", status
    return run_id


def _replay(parent, definition, **kwargs):
    """A replay, tracked as soon as it is accepted - before the wait that could fail."""
    async def go():
        async with GleitzeitClient(API_URL) as c:
            plan = await c.replay_workflow(parent, workflow=definition, **kwargs)
            _track(plan["workflow_id"])
            status = (await c.wait_for_workflow(plan["workflow_id"], timeout=180)).status
            return plan, status
    return asyncio.run(go())


def _result(run_id, name):
    raw = states(run_id)[name].get("result")
    return json.loads(raw) if raw else None


def _origins(run_id):
    """Each task's origin: the run it was reused from, or None if it ran."""
    return {k: (v.get("reused_from") or "").split("/")[0] or None for k, v in states(run_id).items()}


# --------------------------------------------------------------------------- the worlds

@gz.task
def produce(revision, literal):
    body = {"revision": revision, "note": "data"}
    return {"$blob": "sample", **body} if literal else {"blob": "sample", **body}


@gz.task
def consume(doc):
    return {"seen": doc["revision"]}


@gz.task
def produce_large(revision, size):
    return {"text": "y" * size, "revision": revision}


@gz.task
def consume_large(doc):
    return {"seen": doc["revision"], "length": len(doc["text"])}


@gz.task
def unrelated(tag):
    return {"tag": tag}


def world(revision, literal, extra=False):
    @gz.workflow
    def flow():
        consume(produce(revision, literal, name="produce"), name="consume")
        if extra:
            unrelated("added", name="unrelated")
    return flow.to_dict()


def large_world(revision, extra=False):
    @gz.workflow
    def flow():
        consume_large(produce_large(revision, blobs.THRESHOLD * 2, name="produce"), name="consume")
        if extra:
            unrelated("added", name="unrelated")
    return flow.to_dict()


def schema(ranks):
    return {"type": "object", "required": ["rank"], "additionalProperties": False,
            "properties": {"rank": {"enum": ranks}, "$blob": {"type": "string"}}}


def decision_world(tag, ranks, extra=False):
    @gz.workflow
    def flow():
        gz.model_decision("ollama:qwen-synthetic:1b", f"Pick a rank. Case {tag}.", schema(ranks), name="pick")
        if extra:
            unrelated("added", name="unrelated")
    return flow.to_dict()


LITERAL = pytest.mark.parametrize("literal", [True, False], ids=["literal-blob-key", "plain-key"])


# --------------------------------------------------------------------------- 1. a literal `$blob` key

@LITERAL
def test_an_ordinary_replay_runs_a_consumer_whose_input_changed(literal):
    parent = _submit(world(1, literal))
    plan, status = _replay(parent, world(2, literal))
    print("ORDINARY", "literal" if literal else "plain", status, _origins(plan["workflow_id"]))
    assert status == "completed"
    assert _origins(plan["workflow_id"])["consume"] is None, "the consumer reused the old answer"
    assert _result(plan["workflow_id"], "consume") == {"seen": 2}


@LITERAL
def test_a_protected_consumer_whose_input_changed_is_refused(literal):
    parent = _submit(world(1, literal))
    plan, status = _replay(parent, world(2, literal), require_reuse=["consume"])
    report = summary(plan["workflow_id"])
    print("PROTECTED", "literal" if literal else "plain", status, report["tasks"]["consume"])
    assert status == "failed" and report["satisfied"] is False
    assert report["tasks"]["consume"]["outcome"] == "refused"
    assert "input differs" in report["tasks"]["consume"]["reason"]


# --------------------------------------------------------------------------- 2. a genuine blob reference

def test_a_genuine_reference_with_unchanged_content_is_the_same_input():
    parent = _submit(large_world(1))
    plan, status = _replay(parent, large_world(1, extra=True), require_reuse=["produce", "consume"])
    report = summary(plan["workflow_id"])
    origins = _origins(plan["workflow_id"])
    print("REFERENCE-SAME", status, origins, report["satisfied"])
    assert status == "completed" and report["satisfied"] is True
    assert origins["produce"] == parent and origins["consume"] == parent


def test_a_genuine_reference_with_changed_content_is_a_different_input():
    parent = _submit(large_world(1))
    stored = json.loads(states(parent)["produce"]["result"])
    assert blobs.is_ref(stored), "the producer's result is not stored as a blob reference"
    plan, status = _replay(parent, large_world(2))
    print("REFERENCE-CHANGED", status, _origins(plan["workflow_id"]))
    assert status == "completed"
    assert _origins(plan["workflow_id"])["consume"] is None
    assert _result(plan["workflow_id"], "consume") == {"seen": 2, "length": blobs.THRESHOLD * 2}


# --------------------------------------------------------------------------- 3. a literal schema

def _decision_case(ollama, replay_ranks, extra, **kwargs):
    tag = uuid.uuid4().hex
    ollama.queue("ollama", generate_reply(json.dumps({"rank": 1})), generate_reply(json.dumps({"rank": 1})))

    def mine():
        return [q for q in ollama.inference() if tag in json.dumps(q.get("body"))]
    parent = _submit(decision_world(tag, [1, 2]))
    before = len(mine())
    plan, status = _replay(parent, decision_world(tag, replay_ranks, extra), **kwargs)
    return parent, plan, status, before, len(mine()) - before


def test_an_ordinary_replay_asks_again_when_a_literal_schema_changed(ollama):
    parent, plan, status, before, new = _decision_case(ollama, [1, 3], False)
    print("SCHEMA-ORDINARY", status, _origins(plan["workflow_id"]), "requests", before, "+", new)
    assert before == 1
    assert status == "completed"
    assert _origins(plan["workflow_id"])["pick_model"] is None, "the model step reused the old answer"
    assert new == 1


def test_a_protected_model_step_whose_literal_schema_changed_is_refused(ollama):
    parent, plan, status, before, new = _decision_case(ollama, [1, 3], False, require_reuse=["pick_model"])
    report = summary(plan["workflow_id"])
    print("SCHEMA-PROTECTED", status, report["tasks"]["pick_model"], "requests", before, "+", new)
    assert status == "failed" and report["satisfied"] is False
    assert report["tasks"]["pick_model"]["outcome"] == "refused"
    assert new == 0, "a refused model step made a provider request"


def test_a_protected_model_step_with_its_literal_schema_unchanged_is_reused(ollama):
    parent, plan, status, before, new = _decision_case(ollama, [1, 2], True, require_reuse=["pick_model"])
    report = summary(plan["workflow_id"])
    print("SCHEMA-UNCHANGED", status, _origins(plan["workflow_id"]), "requests", before, "+", new)
    assert status == "completed" and report["satisfied"] is True
    assert _origins(plan["workflow_id"])["pick_model"] == parent
    assert new == 0


# --------------------------------------------------------------------------- 4. valid replays

@LITERAL
def test_a_plain_unchanged_replay_runs_everything_again(literal):
    parent = _submit(world(1, literal))
    plan, status = _replay(parent, world(1, literal))
    origins = _origins(plan["workflow_id"])
    print("PLAIN", "literal" if literal else "plain", status, origins)
    assert status == "completed"
    assert all(origin is None for origin in origins.values()), origins
    assert _result(plan["workflow_id"], "consume") == {"seen": 1}


@LITERAL
def test_a_replay_from_the_consumer_reuses_the_producer(literal):
    parent = _submit(world(1, literal))
    plan, status = _replay(parent, world(1, literal), from_task="consume")
    origins = _origins(plan["workflow_id"])
    print("FROM", "literal" if literal else "plain", status, origins)
    assert status == "completed"
    assert origins["produce"] == parent and origins["consume"] is None, origins
    assert _result(plan["workflow_id"], "consume") == {"seen": 1}


@LITERAL
def test_an_added_task_leaves_the_rest_reused_protected_or_not(literal):
    parent = _submit(world(1, literal))
    plan, status = _replay(parent, world(1, literal, extra=True))
    origins = _origins(plan["workflow_id"])
    print("ADDED", "literal" if literal else "plain", status, origins)
    assert status == "completed"
    assert origins["produce"] == parent and origins["consume"] == parent and origins["unrelated"] is None
    plan, status = _replay(parent, world(1, literal, extra=True), require_reuse=["produce", "consume"])
    report = summary(plan["workflow_id"])
    print("ADDED-PROTECTED", "literal" if literal else "plain", status, report["satisfied"])
    assert status == "completed" and report["satisfied"] is True
