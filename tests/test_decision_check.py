"""
0.5.10, stage E (G10-06, G10-07): the offline check of structured decisions.

A real run through serve in the isolated stack (a synthetic Ollama on localhost:11434), its
manifest built from Redis, then checked - intact and with one record altered at a time. The check
makes no model call. A long multibyte answer with whitespace is hashed exactly.
"""

import asyncio
import copy
import hashlib
import json

import pytest
import redis.asyncio as aioredis

import gleitzeit as gz
from gleitzeit import decisions
from gleitzeit.core.archive import build_manifest
from conftest import API_URL, REDIS_URL

from model_fakes import generate_reply
from test_model_decision_e2e import ollama, CHOICE  # noqa: F401 - the synthetic Ollama fixture

pytestmark = pytest.mark.api

LONG = ("Résumé der Lage – ünïcödé 漢字 \t " * 90).strip()             # > 2,000 characters, multibyte, whitespace
ACCEPTED = json.dumps({"choice": "defer", "resource": LONG}, ensure_ascii=False)
REJECTED = "Here: " + json.dumps({"choice": "stop", "resource": "bay-2"})


@gz.workflow
def two_actors(items):
    gz.map(lambda it: gz.model_decision("ollama:qwen-synthetic:1b", it.prompt, CHOICE,
                                        options={"temperature": 0, "seed": 5}), items, name="moment")


def _run(ollama, items):
    run = two_actors.run(items, api_url=API_URL, timeout=90)
    assert run.ok, run.errors
    return run


async def _manifest(run_id):
    r = aioredis.from_url(REDIS_URL)
    try:
        return await build_manifest(r, run_id, events=False)
    finally:
        await r.aclose()


def _steps(manifest):
    """The decisions' steps by task id, as the intact check finds them (sorted by decision id)."""
    report = asyncio.run(decisions.check(copy.deepcopy(manifest)))
    return [d["steps"] | {"decision": d["task"]} for d in sorted(report["decisions"], key=lambda d: d["task"])]


def _task(manifest, task_id):
    return next(e for e in manifest["tasks"] if e["task_id"] == task_id)


def _edit_result(entry, fn):
    raw = entry["state"]["result"]
    value = json.loads(raw) if isinstance(raw, str) else raw
    fn(value)
    entry["state"]["result"] = json.dumps(value, ensure_ascii=False) if isinstance(raw, str) else value


@pytest.fixture
def recorded(ollama):
    ollama.routes = {"actor A": (0, generate_reply(ACCEPTED)), "actor B": (0, generate_reply(REJECTED))}
    run = _run(ollama, [{"prompt": "actor A"}, {"prompt": "actor B"}])
    manifest = asyncio.run(_manifest(run.workflow_id))
    calls = len(ollama.inference())
    return run, manifest, calls


def _check(manifest):
    return asyncio.run(decisions.check(copy.deepcopy(manifest)))


def test_the_intact_run_verifies_with_zero_model_calls(recorded, ollama):
    run, manifest, calls = recorded
    report = _check(manifest)
    assert report["verified"], report
    statuses = sorted(d["status"] for d in report["decisions"])
    assert statuses == ["accepted", "rejected"]                    # a legitimate rejection verifies too
    assert all(d["verdict"] == "verified" for d in report["decisions"])
    assert len(ollama.inference()) == calls                        # the check called no model
    accepted = next(d for d in run["moment"] if d["status"] == "accepted")
    assert accepted["hashes"]["answer_sha256"] == hashlib.sha256(ACCEPTED.encode("utf-8")).hexdigest()
    assert accepted["answer_chars"] == len(ACCEPTED) > 2000


def _step_entry(manifest, steps, n, step):
    return _task(manifest, steps[n][step])


MUTATIONS = {
    "one byte of the answer": lambda m, s: _edit_result(_step_entry(m, s, 0, "model"),
                                                          lambda v: v.update(response=v["response"][:-2] + "X}")),
    "the schema": lambda m, s: [_edit_result(_step_entry(m, s, n, "request"),
                                             lambda v: v["schema"]["properties"]["choice"].update(enum=["stop"]))
                                for n in range(len(s))],
    "the settings": lambda m, s: _edit_result(_step_entry(m, s, 0, "request"),
                                              lambda v: v["options"].update(temperature=1)),
    "the finish status": lambda m, s: _edit_result(_step_entry(m, s, 0, "model"),
                                                   lambda v: v["completion"].update(done_reason="length")),
    "the verdict and its summary": lambda m, s: [
        _edit_result(_step_entry(m, s, n, "decision"),
                     lambda v: v.update(status="accepted", proposal={"choice": "stop", "resource": "bay-2"},
                                        rejection=None))
        for n in range(len(s))],
    "the decision id (foreign)": lambda m, s: _edit_result(_step_entry(m, s, 0, "decision"),
                                                           lambda v: v.update(decision_id="workflow-other/x")),
}


@pytest.mark.parametrize("what", list(MUTATIONS))
def test_an_altered_record_is_detected(recorded, what):
    _, manifest, _ = recorded
    steps = _steps(manifest)
    assert len(steps) == 2
    altered = copy.deepcopy(manifest)
    MUTATIONS[what](altered, steps)
    report = _check(altered)
    print("ALTERED", what, "->", [(d["verdict"], d["problems"]) for d in report["decisions"]])
    assert not report["verified"]
    assert any(d["verdict"] != "verified" and d["problems"] for d in report["decisions"]), report


def test_swapped_attempts_are_detected(recorded):
    _, manifest, _ = recorded
    steps = _steps(manifest)
    altered = copy.deepcopy(manifest)
    a, b = (_task(altered, st["model"]) for st in steps)
    assert a["attempts"] and b["attempts"]
    a["attempts"], b["attempts"] = b["attempts"], a["attempts"]
    report = _check(altered)
    assert not report["verified"]
    assert any("attempt" in p for d in report["decisions"] for p in d["problems"]), report


def test_a_missing_record_is_incomplete_never_verified(recorded):
    _, manifest, _ = recorded
    steps = _steps(manifest)
    altered = copy.deepcopy(manifest)
    del _task(altered, steps[0]["read"])["state"]["result"]
    report = _check(altered)
    assert not report["verified"]
    verdicts = {d["task"]: d["verdict"] for d in report["decisions"]}
    assert verdicts[steps[0]["decision"]] == "incomplete"


def test_an_extra_record_is_detected(recorded):
    _, manifest, _ = recorded
    steps = _steps(manifest)
    altered = copy.deepcopy(manifest)
    altered["tasks"].append(copy.deepcopy(_task(altered, steps[0]["decision"])))
    report = _check(altered)
    assert not report["verified"] and report["problems"]


def test_a_failed_model_call_leaves_the_decision_missing(ollama):
    ollama.status = {1: 400}
    run = two_actors.run([{"prompt": "actor C"}], api_url=API_URL, timeout=90)
    assert not run.ok
    report = _check(asyncio.run(_manifest(run.workflow_id)))
    assert not report["verified"]
    assert [d["verdict"] for d in report["decisions"]] == ["missing"]
    assert "model" in report["decisions"][0]["problems"][0]


@pytest.mark.parametrize("fault", ["503", "late-reply"])
def test_an_infrastructure_retry_is_recorded_and_the_decision_still_verifies(ollama, fault):
    """G10-07: a provider error (503) or an unknown delivery (the reply comes after the task's
    timeout) - retried by the task's retry policy. Observed attempts and fixture requests are
    counted apart; the decision verifies against its completed attempt."""
    if fault == "503":
        ollama.status = {1: 503}
    else:
        ollama.delays = {1: 6.0}
    ollama.queue("ollama", generate_reply(json.dumps({"choice": "stop", "resource": "bay-3"})),
                 generate_reply(json.dumps({"choice": "stop", "resource": "bay-3"})))

    @gz.workflow
    def retried():
        gz.model_decision("ollama:qwen-synthetic:1b", "Retry me.", CHOICE, timeout=3,
                          retry={"max_attempts": 2, "delay": 1, "backoff": "fixed", "jitter": False})

    run = retried.run(api_url=API_URL, timeout=120)
    assert run.ok, run.errors
    report = _check(asyncio.run(_manifest(run.workflow_id)))
    d = report["decisions"][0]
    print("RETRY", fault, "fixture inference requests", len(ollama.inference()), "attempts", d["attempts"])
    assert d["verdict"] == "verified" and d["status"] == "accepted"
    assert d["attempts"]["observed"] == 2 and d["attempts"]["completed"] == 1
    assert len(ollama.inference()) == 2
