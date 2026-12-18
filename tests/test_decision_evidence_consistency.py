"""
Contradictory evidence fails the offline check; legitimate evidence still verifies.

Through `gleitzeit serve` in the isolated stack against a synthetic model, each run checked from
its live records and again read back from the archive. One change at a time; the changed decision
is not verified, for a named reason, and its intact neighbours are:

- the hosted message's refusal against the completion record (one of the two changed, on an
  accepted decision); a real refusal stays a completed rejection, and an absent refusal on both
  sides is the handler's normal record;
- each attempt's status against the structured failure record it carries - also a failed attempt
  before a later success: a completed attempt that also failed before sending, a worker refusal
  with an HTTP status, an HTTP failure without one, an unknown kind or field, a failure record on
  a step that makes no model call - on decided and on missing decisions, local and hosted. A
  failed attempt without such a record (written before it existed, or ended by its worker) is
  unclassified, not a contradiction;
- the decision record's complete field set for its contract, before its values: a null rejection
  deleted from an acceptance, a null proposal deleted from a rejection, an unexpected null field.
"""

import asyncio
import copy
import fcntl
import json
import os
from pathlib import Path

import pytest
import redis.asyncio as aioredis

import gleitzeit as gz
from gleitzeit import decisions
from gleitzeit.core.archive import archive_run, get_archive
from conftest import API_URL, REDIS_URL

from model_fakes import chat_reply, generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434
from test_decision_check import _manifest, _edit_result

pytestmark = pytest.mark.api

FLAG = {"type": "object", "required": ["ok"], "additionalProperties": False,
        "properties": {"ok": {"type": "boolean"}}}
OBJECT = '{"ok": true}'
RETRY = {"max_attempts": 2, "delay": 1, "backoff": "fixed", "jitter": False}


def _check(manifest):
    return asyncio.run(decisions.check(copy.deepcopy(manifest)))


def _by_key(manifest, report):
    keys = {e["task_id"]: e.get("key") for e in manifest["tasks"]}
    return {keys[d["task"]]: d for d in report["decisions"]}


def _named(manifest, key):
    return next(e for e in manifest["tasks"] if e.get("key") == key)


# Each run below is made once per test session - shared by the parallel test processes through a
# locked file - and its manifests reused: several model-call failures in a row through the stack's
# shared workers would open their circuit breaker for the tests running beside them (one run per
# process was still too many at eight workers).
_RUNS = {}
_STORE = f"/tmp/gleitzeit-evidence-runs-{os.environ.get('TEST_STACK_ID') or os.getppid()}.json"


def _shared(key, make):
    """The manifests of run `key`, made by `make` once per session."""
    if key not in _RUNS:
        with open(_STORE + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = json.loads(Path(_STORE).read_text()) if os.path.exists(_STORE) else {}
            if key not in data:
                data[key] = make()
                Path(_STORE).write_text(json.dumps(data))
        _RUNS[key] = data[key]
    return _RUNS[key]


def _live_and_archived(run_id):
    live = asyncio.run(_manifest(run_id))

    async def archive():
        r = aioredis.from_url(REDIS_URL)
        try:
            await archive_run(r, get_archive(), run_id)
        finally:
            await r.aclose()
        return await get_archive().get_run(run_id)
    return {"live": live, "archived": asyncio.run(archive())}


# --------------------------------------------------------------------------- decided decisions

@gz.workflow
def four_decisions():
    hosted = gz.model_decision("openai:stack-hosted/synthetic-model", "hosted", FLAG, name="hosted", retry=RETRY)
    local = gz.model_decision("ollama:qwen-synthetic:1b", "local", FLAG, name="local", retry=RETRY,
                              depends_on=[hosted])
    rejected = gz.model_decision("ollama:qwen-synthetic:1b", "rejected", FLAG, name="rejected", depends_on=[local])
    gz.model_decision("openai:stack-hosted/synthetic-model", "refused", FLAG, name="refused", depends_on=[rejected])


@pytest.fixture
def decided(ollama):
    """hosted: accepted after a 503 and a retry; local: accepted after a 503 and a retry; rejected:
    a syntax rejection; refused: a real refusal of a legal object (a completed rejection)."""
    return _shared("decided", lambda: _make_decided(ollama))


def _make_decided(ollama):
    ollama.status = {1: 503, 3: 503}
    ollama.routes = {"hosted": (0, chat_reply(OBJECT)), "local": (0, generate_reply(OBJECT)),
                     "rejected": (0, generate_reply("Here: " + OBJECT)),
                     "refused": (0, chat_reply(OBJECT, refusal="I will not decide this."))}
    run = four_decisions.run(api_url=API_URL, timeout=180)
    assert run.ok, run.errors
    assert run["refused"]["status"] == "rejected" and run["refused"]["rejection"]["stage"] == "completion"
    manifests = _live_and_archived(run.workflow_id)
    for source, m in manifests.items():
        report = _check(m)
        assert report["verified"], (source, report)
        for name in ("hosted", "local"):
            first, second = _named(m, f"{name}_model")["attempts"]
            assert first["status"] == "failed" and first["failure"]["kind"] == "http_error"
            assert first["failure"]["status"] == 503 and second["status"] == "completed" and "failure" not in second
    return manifests


def _failure(kind, status=None):
    return {"kind": kind, "code": "PROVIDER_ERROR" if kind == "http_error" else "TASK_PARAMETER_ERROR",
            "status": status, "exception": "GleitzeitError"}


def _attempt(m, key, n):
    return _named(m, key)["attempts"][n]


DECIDED = {
    "completion refusal alone": ("hosted", lambda m: _edit_result(
        _named(m, "hosted_model"), lambda v: v["completion"].update(refusal="No."))),
    "message refusal alone": ("hosted", lambda m: _edit_result(
        _named(m, "hosted_model"), lambda v: v["message"].update(refusal="No."))),
    "completed attempt also refused before sending": ("hosted", lambda m: _attempt(m, "hosted_model", 1).update(
        failure=_failure("worker_refused"))),
    "worker refusal with an HTTP 503": ("local", lambda m: _attempt(m, "local_model", 0).update(
        failure=_failure("worker_refused", 503))),
    "HTTP failure without a status": ("hosted", lambda m: _attempt(m, "hosted_model", 0)["failure"].update(
        status=None)),
    "HTTP failure with a success status": ("local", lambda m: _attempt(m, "local_model", 0)["failure"].update(
        status=200)),
    "unknown failure kind": ("local", lambda m: _attempt(m, "local_model", 0)["failure"].update(kind="gremlins")),
    "unexpected field in a failure record": ("hosted", lambda m: _attempt(m, "hosted_model", 0)["failure"].update(
        note=None)),
    "failure record on a step without a model call": ("local", lambda m: _attempt(m, "local_request", 0).update(
        failure=_failure("worker_refused"))),
    "null rejection deleted from an acceptance": ("local", lambda m: _edit_result(
        _named(m, "local"), lambda v: v.pop("rejection"))),
    "null proposal deleted from a rejection": ("rejected", lambda m: _edit_result(
        _named(m, "rejected"), lambda v: v.pop("proposal"))),
    "unexpected null field": ("local", lambda m: _edit_result(_named(m, "local"), lambda v: v.update(note=None))),
}


@pytest.mark.parametrize("source", ["live", "archived"])
@pytest.mark.parametrize("what", sorted(DECIDED))
def test_contradictory_evidence_is_not_verified_and_the_neighbours_are(ollama, decided, source, what):
    changed, mutate = DECIDED[what]
    altered = copy.deepcopy(decided[source])
    mutate(altered)
    calls = len(ollama.inference())
    report = _check(altered)
    assert len(ollama.inference()) == calls
    by_name = _by_key(altered, report)
    bad = by_name[changed]
    print(f"CONTRADICTION {source} {what}: {bad['verdict']} - {bad['problems']}")
    assert bad["verdict"] == "inconsistent" and bad["problems"], bad
    for name, d in by_name.items():
        if name != changed:
            assert d["verdict"] == "verified", (name, d)


@pytest.mark.parametrize("source", ["live", "archived"])
def test_a_failed_attempt_without_a_failure_record_is_unclassified_not_a_contradiction(decided, source):
    altered = copy.deepcopy(decided[source])
    _attempt(altered, "hosted_model", 0).pop("failure")
    report = _check(altered)
    assert report["verified"], report


# --------------------------------------------------------------------------- missing decisions

def _missing(ollama, selector, kind, *, status=None):
    return _shared(selector, lambda: _make_missing(ollama, selector, kind, status))


def _make_missing(ollama, selector, kind, status):
    if status:
        ollama.status = {1: status}

    @gz.workflow
    def one():
        gz.model_decision(selector, "decide", FLAG, name="d", retry={"max_attempts": 1})
    run = one.run(api_url=API_URL, timeout=90)
    assert not run.ok
    manifests = _live_and_archived(run.workflow_id)
    (attempt,) = _named(manifests["live"], "d_model")["attempts"]
    assert attempt["failure"]["kind"] == kind, attempt            # the evidence these tests change
    return manifests


@pytest.fixture
def refused_by_worker(ollama):
    return _missing(ollama, "openai:no-such-endpoint/m", "worker_refused")


@pytest.fixture
def http_failure(ollama):
    return _missing(ollama, "ollama:qwen-synthetic:1b", "http_error", status=400)


@pytest.mark.parametrize("source", ["live", "archived"])
def test_missing_decisions_verify_their_failure_facts(refused_by_worker, http_failure, source):
    for manifests, kind in ((refused_by_worker, "worker_refused"), (http_failure, "http_error")):
        (d,) = _check(manifests[source])["decisions"]
        assert d["verdict"] == "missing" and d["failure"]["kind"] == kind


MISSING = {
    "worker refusal with an HTTP 503": ("worker", lambda a: a["failure"].update(status=503)),
    "worker refusal relabelled completed": ("worker", lambda a: a.update(status="completed")),
    "HTTP failure relabelled as a connection failure": ("http", lambda a: a["failure"].update(
        kind="connection_failed")),
    "HTTP failure without its status": ("http", lambda a: a["failure"].update(status=None)),
}


@pytest.mark.parametrize("source", ["live", "archived"])
@pytest.mark.parametrize("what", sorted(MISSING))
def test_contradictory_failure_facts_of_a_missing_decision_are_named(refused_by_worker, http_failure, source, what):
    which, mutate = MISSING[what]
    altered = copy.deepcopy((refused_by_worker if which == "worker" else http_failure)[source])
    mutate(_named(altered, "d_model")["attempts"][0])
    (d,) = _check(altered)["decisions"]
    print(f"CONTRADICTION {source} {what}: {d['verdict']} - {d['problems']}")
    assert d["verdict"] == "inconsistent" and d["problems"], d
