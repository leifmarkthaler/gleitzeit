"""
The offline check reports what ran in this run, and reconciles every copy of an execution fact.

Through `gleitzeit serve` in the isolated stack, against a synthetic model on localhost:11434: the
stack's Ollama, and the loopback hosted endpoint `stack-hosted` the harness configures for serve.

Replays, through the real replay API, of a decision `choice` followed by a consumer; the parent
answers true, a fresh model call answers false:
- from `choice_request`: fresh preparation and inference - verified, a fresh model execution;
- from `choice_model`: preparation reused, inference fresh - the fresh execution and its attempt
  stay visible, the reused step is named;
- from `choice_read`: the model answer reused, the reading fresh - the model execution is reused,
  never certified as a fresh call;
- from the consumer: the whole decision reused.

One local and one hosted decision in one run, each copy of a recorded fact changed alone (the
Ollama result's effective seed; the hosted result's finish reason, endpoint and delivered
content; a task's own run id; an attempt number as a Boolean; a malformed execution id): the
changed decision is not verified, its neighbour is. The intact run - with a reported model other
than the requested one, a documented whitespace transformation and a reply without an id -
verifies, and checking makes no model request.
"""

import asyncio
import copy
import json

import pytest

import gleitzeit as gz
from gleitzeit import decisions
from gleitzeit.client import GleitzeitClient
from conftest import API_URL

from model_fakes import chat_reply, generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434
from test_decision_check import _manifest, _edit_result

pytestmark = pytest.mark.api

FLAG = {"type": "object", "required": ["ok"], "additionalProperties": False,
        "properties": {"ok": {"type": "boolean"}}}
STEPS = ("request", "model", "read", "check", "decision")


def _named(manifest, key):
    """A task's manifest entry by its name in the workflow."""
    return next(e for e in manifest["tasks"] if e.get("key") == key)


def _check(manifest):
    return asyncio.run(decisions.check(copy.deepcopy(manifest)))


def _answer(ok):
    return generate_reply(json.dumps({"ok": ok}))


# --------------------------------------------------------------------------- replays

@gz.task
def consume(decision):
    return decision["status"]


@gz.workflow
def choose_then_consume():
    d = gz.model_decision("ollama:qwen-synthetic:1b", "choose", FLAG, options={"temperature": 0}, name="choice")
    consume(d, name="consumer")


def _replay(parent, from_task):
    async def go():
        async with GleitzeitClient(API_URL) as c:
            plan = await c.replay_workflow(parent, from_task=from_task)
            await c.wait_for_workflow(plan["workflow_id"], timeout=120)
            return plan["workflow_id"]
    return asyncio.run(go())


@pytest.fixture
def parent(ollama):
    ollama.queue("ollama", _answer(True))
    run = choose_then_consume.run(api_url=API_URL, timeout=120)
    assert run.ok, run.errors
    report = _check(asyncio.run(_manifest(run.workflow_id)))
    assert report["verified"], report
    assert run["choice"]["proposal"] == {"ok": True}
    return run.workflow_id


# replay from -> new model calls, proposal, verdict, model execution, steps reused from the parent
REPLAYS = {
    "choice_request": (1, False, "verified", "fresh", ()),
    "choice_model": (1, False, "verified", "fresh", ("request",)),
    "choice_read": (0, True, "reused", "reused", ("request", "model")),
    "consumer": (0, True, "reused", "reused", STEPS),
}


@pytest.mark.parametrize("start", list(REPLAYS))
def test_a_replay_reports_what_ran_in_this_run(ollama, parent, start):
    calls, ok, verdict, execution, reused = REPLAYS[start]
    before = len(ollama.inference())
    ollama.queue("ollama", _answer(False))                     # a fresh call answers false
    child = _replay(parent, start)
    assert len(ollama.inference()) - before == calls
    manifest = asyncio.run(_manifest(child))
    states = {e.get("key"): e["state"] for e in manifest["tasks"]}
    assert states["consumer"]["status"] == "completed"
    raw = states["choice"]["result"]
    proposal = (json.loads(raw) if isinstance(raw, str) else raw)["proposal"]
    assert proposal == {"ok": ok}

    checked = len(ollama.inference())
    report = _check(manifest)
    assert len(ollama.inference()) == checked                   # the check calls no model
    d = report["decisions"][0]
    print(f"REPLAY {start}: calls {calls}, proposal {proposal}, verdict {d['verdict']}, "
          f"model execution {d.get('model_execution')}, reused {sorted(d.get('reused_steps') or {})}, "
          f"attempts {d.get('attempts')}, problems {d.get('problems')}")
    assert d["verdict"] == verdict, d
    assert d["model_execution"] == execution
    assert sorted(d["reused_steps"]) == sorted(reused)
    assert all(src["run"] == parent for src in d["reused_steps"].values())
    model_attempts = d["attempts"]["model"]
    if execution == "fresh":
        assert model_attempts == {"observed": 1, "completed": 1}
        assert d["problems"] == []
    else:
        assert model_attempts == {"observed": 0, "completed": 0, "reused_from": parent}
        assert report["verified"] is False and any("reused" in p for p in d["problems"])


# --------------------------------------------------------------------------- execution evidence

@gz.workflow
def local_and_hosted():
    gz.model_decision("ollama:qwen-synthetic:1b", "local", FLAG,
                      options={"temperature": 0, "seed": 41, "think": False}, name="local")
    gz.model_decision("openai:stack-hosted/synthetic-model", "hosted", FLAG, options={"max_tokens": 64},
                      name="hosted")


@pytest.fixture
def pair(ollama):
    ollama.routes = {
        "local": (0, _answer(True)),
        # reported model other than the requested one, surrounding whitespace, no response id
        "hosted": (0, chat_reply('  {"ok": true}\n', model="synthetic-model-2026-12", reply_id=None)),
    }
    run = local_and_hosted.run(api_url=API_URL, timeout=120)
    assert run.ok, run.errors
    manifest = asyncio.run(_manifest(run.workflow_id))
    calls = len(ollama.inference())
    report = _check(manifest)
    assert len(ollama.inference()) == calls == 2                # checking makes no model request
    assert report["verified"], report                           # the intact control
    hosted = run["hosted"]
    assert hosted["model"]["reported_model"] == "synthetic-model-2026-12"
    assert hosted["completion"]["transformations"] == ["stripped surrounding whitespace"]
    assert "id" in hosted["completion"]["missing"]
    assert run["local"]["request"]["think"] is False
    return manifest


def _model_task(manifest, decision):
    return _named(manifest, f"{decision}_model")


MUTATIONS = {
    "ollama effective seed": ("local", lambda m: _edit_result(_model_task(m, "local"),
                                                              lambda v: v["options"].update(seed=42))),
    "hosted finish reason": ("hosted", lambda m: _edit_result(_model_task(m, "hosted"),
                                                              lambda v: v.update(finish_reason="length"))),
    "hosted endpoint": ("hosted", lambda m: _edit_result(_model_task(m, "hosted"),
                                                         lambda v: v.update(endpoint="other-endpoint"))),
    "hosted delivered content": ("hosted", lambda m: _edit_result(
        _model_task(m, "hosted"), lambda v: v["message"].update(content='{"ok": false}'))),
    "a task's run id": ("local", lambda m: _model_task(m, "local")["state"].update(
        workflow_id="workflow-of-another-run")),
    "attempt number as a Boolean": ("hosted", lambda m: _model_task(m, "hosted")["attempts"][0].update(attempt=True)),
    "malformed execution id": ("local", lambda m: _model_task(m, "local")["attempts"][0].update(
        execution_id=["exec", "list"])),
}


@pytest.mark.parametrize("what", list(MUTATIONS))
def test_a_contradictory_execution_record_is_not_verified_and_the_neighbour_is(ollama, pair, what):
    changed, mutate = MUTATIONS[what]
    altered = copy.deepcopy(pair)
    mutate(altered)
    calls = len(ollama.inference())
    report = _check(altered)
    assert len(ollama.inference()) == calls
    assert not report["verified"]
    keys = {e["task_id"]: e.get("key") for e in altered["tasks"]}
    by_task = {keys[d["task"]]: d for d in report["decisions"]}
    assert set(by_task) == {"local", "hosted"}
    bad, good = by_task[changed], by_task["hosted" if changed == "local" else "local"]
    print(f"MUTATION {what}: {bad['verdict']} - {bad['problems']}")
    assert bad["verdict"] in ("inconsistent", "incomplete") and bad["problems"]
    assert good["verdict"] == "verified", good
