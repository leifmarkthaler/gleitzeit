"""
The offline check of structured decisions must not certify contradictory evidence.

Real runs through serve in the isolated stack (a synthetic Ollama on localhost:11434), their
manifests built from Redis, then checked intact and with one record changed at a time:
- every published field of a decision is recomputed from the primary records and compared by
  JSON type - true is never 1, false never 0;
- attempts are bound to their own task and winning execution, also for two tasks with identical
  inputs; missing, duplicated, exchanged or contradictory attempt records prevent verification,
  while a genuine retry and an interrupted-then-completed history still verify;
- a run without evidence is not verified, a legitimate empty map is;
- one malformed decision gets its own diagnostic and the others are still checked;
- a decision reused from another run is never certified as a fresh model call.
The check itself never calls a model.
"""

import asyncio
import copy
import json

import pytest

import gleitzeit as gz
from gleitzeit import decisions
from gleitzeit.client import GleitzeitClient
from conftest import API_URL

from model_fakes import generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic Ollama on localhost:11434
from test_decision_check import _manifest, _edit_result, _task

pytestmark = pytest.mark.api

FLAG = {"type": "object", "required": ["ok", "choice"], "additionalProperties": False,
        "properties": {"ok": {"type": "boolean"}, "choice": {"enum": ["open", "stop"]}}}


@gz.workflow
def flags(items):
    gz.map(lambda it: gz.model_decision("ollama:qwen-synthetic:1b", it.prompt, FLAG,
                                        options={"temperature": 0, "seed": 9}), items, name="moment")


def _check(manifest):
    return asyncio.run(decisions.check(copy.deepcopy(manifest)))


def _record(ollama, routes, items):
    ollama.routes = routes
    run = flags.run(items, api_url=API_URL, timeout=120)
    assert run.ok, run.errors
    manifest = asyncio.run(_manifest(run.workflow_id))
    report = _check(manifest)
    assert report["verified"], report                     # the intact control
    steps = sorted((d["steps"] | {"decision": d["task"]} for d in report["decisions"]), key=lambda s: s["decision"])
    return run, manifest, steps


def _answer(ok, choice="open"):
    return generate_reply(json.dumps({"ok": ok, "choice": choice}))


@pytest.fixture
def mixed(ollama):
    """One accepted decision (ok true), one rejected (prose around the object)."""
    return _record(ollama, {"accept": (0, _answer(True)),
                            "reject": (0, generate_reply('Sure: {"ok": false, "choice": "stop"}'))},
                   [{"prompt": "accept"}, {"prompt": "reject"}])


@pytest.fixture
def twins(ollama):
    """Two items with identical inputs - identical input fingerprints, distinct executions."""
    ollama.queue("ollama", _answer(False), _answer(False))
    run = flags.run([{"prompt": "same"}, {"prompt": "same"}], api_url=API_URL, timeout=120)
    assert run.ok, run.errors
    manifest = asyncio.run(_manifest(run.workflow_id))
    report = _check(manifest)
    assert report["verified"], report
    steps = sorted((d["steps"] | {"decision": d["task"]} for d in report["decisions"]), key=lambda s: s["decision"])
    return run, manifest, steps


def _fails(manifest):
    report = _check(manifest)
    assert not report["verified"], report
    return report


def _decision_entry(manifest, steps, status):
    for s in steps:
        entry = _task(manifest, s["decision"])
        raw = entry["state"]["result"]
        value = json.loads(raw) if isinstance(raw, str) else raw
        if value["status"] == status:
            return entry
    raise AssertionError(status)


# --------------------------------------------------------------------------- JSON types

@pytest.mark.parametrize("before,after", [(True, 1), (False, 0)])
def test_a_boolean_proposal_changed_to_a_number_is_not_verified(ollama, before, after):
    _, manifest, steps = _record(ollama, {"one": (0, _answer(before))}, [{"prompt": "one"}])
    altered = copy.deepcopy(manifest)
    _edit_result(_task(altered, steps[0]["decision"]), lambda v: v["proposal"].update(ok=after))
    report = _fails(altered)
    assert report["decisions"][0]["verdict"] == "inconsistent"


# --------------------------------------------------------------------------- every published field

FIELDS = {
    "model identity": ("accepted", lambda v: v["model"].update(identity="ollama:another")),
    "reported model": ("accepted", lambda v: v["model"].update(reported_model="other-model")),
    "seed": ("accepted", lambda v: v["request"]["options"].update(seed=10)),
    "original schema": ("accepted", lambda v: v["request"]["schema"]["properties"]["choice"].update(enum=["open"])),
    "wire schema": ("accepted", lambda v: v["request"]["wire_schema"].update(title="x")),
    "readers agree": ("accepted", lambda v: v.update(readers_agree=not v["readers_agree"])),
    "validation verdict": ("accepted", lambda v: v["validation"].update(valid=False)),
    "rejection stage": ("rejected", lambda v: v["rejection"].update(stage="schema")),
    "rejection reason": ("rejected", lambda v: v["rejection"].update(reason="something else")),
    "a reading": ("rejected", lambda v: v["readings"]["compat-v0"].update(accepted=False)),
    "answer length": ("accepted", lambda v: v.update(answer_chars=v["answer_chars"] + 1)),
}


@pytest.mark.parametrize("what", list(FIELDS))
def test_a_changed_published_field_is_not_verified(mixed, what):
    _, manifest, steps = mixed
    status, change = FIELDS[what]
    altered = copy.deepcopy(manifest)
    _edit_result(_decision_entry(altered, steps, status), change)
    _fails(altered)


def test_the_validators_stored_object_must_match(mixed):
    _, manifest, steps = mixed
    altered = copy.deepcopy(manifest)
    _edit_result(_task(altered, steps[0]["check"]), lambda v: v.update(json={"ok": 1, "choice": "open"}))
    _fails(altered)


# --------------------------------------------------------------------------- attempts

def test_exchanged_attempts_of_two_identical_requests_are_not_verified(twins):
    _, manifest, steps = twins
    altered = copy.deepcopy(manifest)
    a, b = (_task(altered, s["model"]) for s in steps)
    a["attempts"], b["attempts"] = b["attempts"], a["attempts"]
    _fails(altered)


ATTEMPTS = {
    "a duplicated completion": lambda e: e["attempts"].append(dict(e["attempts"][-1], attempt=len(e["attempts"]) + 1)),
    "no execution id": lambda e: e["attempts"][-1].pop("execution_id"),
    "no input fingerprint": lambda e: e["attempts"][-1].pop("input_fingerprint"),
    "one execution credited twice": lambda e: e["attempts"].insert(0, dict(e["attempts"][-1], attempt=0, status="failed")),
}


@pytest.mark.parametrize("what", list(ATTEMPTS))
def test_a_contradictory_model_attempt_is_not_verified(mixed, what):
    _, manifest, steps = mixed
    altered = copy.deepcopy(manifest)
    ATTEMPTS[what](_task(altered, steps[0]["model"]))
    _fails(altered)


@pytest.mark.parametrize("step", ["request", "read", "check"])
def test_an_upstream_step_without_its_attempt_or_status_is_not_verified(mixed, step):
    _, manifest, steps = mixed
    no_attempt = copy.deepcopy(manifest)
    _task(no_attempt, steps[0][step])["attempts"] = []
    _fails(no_attempt)
    failed = copy.deepcopy(manifest)
    _task(failed, steps[0][step])["state"]["status"] = "failed"
    _fails(failed)


def test_a_retry_verifies_and_deleting_its_failed_first_attempt_does_not(ollama):
    ollama.status = {1: 503}
    ollama.queue("ollama", _answer(True))

    @gz.workflow
    def retried():
        gz.model_decision("ollama:qwen-synthetic:1b", "retry", FLAG,
                          retry={"max_attempts": 2, "delay": 1, "backoff": "fixed", "jitter": False})

    run = retried.run(api_url=API_URL, timeout=120)
    assert run.ok, run.errors
    manifest = asyncio.run(_manifest(run.workflow_id))
    report = _check(manifest)
    assert report["verified"], report
    d = report["decisions"][0]
    assert d["attempts"]["model"] == {"observed": 2, "completed": 1}
    assert len(ollama.inference()) == 2                        # fixture requests, counted apart
    altered = copy.deepcopy(manifest)
    model = _task(altered, d["steps"]["model"])
    model["attempts"] = [a for a in model["attempts"] if a["status"] == "completed"]
    _fails(altered)


def test_an_interrupted_then_completed_history_verifies(mixed):
    """A worker that stopped mid-call: its attempt closed as interrupted, the next one completed."""
    _, manifest, steps = mixed
    altered = copy.deepcopy(manifest)
    model = _task(altered, steps[0]["model"])
    done = model["attempts"][-1]
    interrupted = dict(done, execution_id="exec_interrupted0", status="interrupted",
                       error="interrupted - the task was taken up again")
    model["attempts"] = [dict(interrupted, attempt=1)] + [dict(a, attempt=a["attempt"] + 1) for a in model["attempts"]]
    model["state"]["attempts"] = str(len(model["attempts"]))
    report = _check(altered)
    assert report["verified"], report


# --------------------------------------------------------------------------- inventory and diagnostics

def test_a_run_without_evidence_is_not_verified():
    report = asyncio.run(decisions.check({"workflow_id": "workflow-without-evidence"}))
    assert not report["verified"] and report["problems"]


def test_a_legitimate_empty_map_verifies(ollama):
    run = flags.run([], api_url=API_URL, timeout=120)
    assert run.ok
    report = _check(asyncio.run(_manifest(run.workflow_id)))
    assert report["verified"] and report["decisions"] == []
    assert len(ollama.inference()) == 0


def test_a_malformed_decision_is_diagnosed_and_the_others_are_still_checked(mixed):
    _, manifest, steps = mixed
    altered = copy.deepcopy(manifest)
    _edit_result(_task(altered, steps[0]["request"]), lambda v: v["target"].update(identity="not a selector"))
    report = _check(altered)
    assert not report["verified"]
    by_task = {d["task"]: d for d in report["decisions"]}
    assert by_task[steps[0]["decision"]]["verdict"] != "verified" and by_task[steps[0]["decision"]]["problems"]
    assert by_task[steps[1]["decision"]]["verdict"] == "verified"


# --------------------------------------------------------------------------- reuse

@gz.task
def consume(decision):
    return decision["status"]


@gz.workflow
def decide_then_consume():
    d = gz.model_decision("ollama:qwen-synthetic:1b", "one", FLAG, name="moment")
    consume(d, name="consumer")


def test_a_reused_decision_is_never_certified_as_a_fresh_call(ollama):
    ollama.queue("ollama", _answer(True))
    run = decide_then_consume.run(api_url=API_URL, timeout=120)
    assert run.ok, run.errors
    assert _check(asyncio.run(_manifest(run.workflow_id)))["verified"]
    calls = len(ollama.inference())

    async def replay():
        async with GleitzeitClient(API_URL) as c:
            plan = await c.replay_workflow(run.workflow_id, from_task="consumer")
            await c.wait_for_workflow(plan["workflow_id"], timeout=120)
            return plan["workflow_id"]
    replay_id = asyncio.run(replay())
    assert len(ollama.inference()) == calls                   # reused: no new inference
    report = _check(asyncio.run(_manifest(replay_id)))
    assert not report["verified"]
    assert all(d["verdict"] == "reused" for d in report["decisions"]), report
