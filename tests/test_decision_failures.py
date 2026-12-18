"""
Why a decision was not made, from structured evidence that survives archiving.

Through `gleitzeit serve` in the isolated stack against a synthetic model. A decision's model call
records, on each failed attempt, what happened - never read from the error text - and the offline
check reports it per decision (`failure`), on live records and on the same run read back from the
archive. The cases are kept apart:

- a static refusal: the request step refuses before any model task (zero provider requests);
- a worker refusal: the worker refuses before sending - an unknown endpoint alias gives one failed
  attempt and zero requests even with three attempts allowed;
- a connection that could not be made (the request was not delivered);
- delivery uncertain: sent, but no reply within the time allowed;
- an HTTP failure: the provider answered with an error status (a 4xx is not retried, a 5xx is,
  as before);
- a completed rejection: the call completed and the decision was made - rejected - so no failure.

An ordinary model task's failed attempts carry no such evidence: its records are unchanged.
"""

import asyncio
import copy

import pytest
import redis.asyncio as aioredis

import gleitzeit as gz
from gleitzeit import decisions
from gleitzeit.core.archive import archive_run, get_archive
from conftest import API_URL, REDIS_URL

from model_fakes import PortLock, chat_reply, generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434
from test_decision_check import _manifest

pytestmark = pytest.mark.api

FLAG = {"type": "object", "required": ["ok"], "additionalProperties": False,
        "properties": {"ok": {"type": "boolean"}}}


def _flow(selector, *, retry=None, timeout=None, schema=None):
    @gz.workflow
    def one():
        s = schema if schema is not None else FLAG
        gz.model_decision(selector, "decide", s, name="d", retry=retry, timeout=timeout)
    return one


def _model(manifest):
    return next(e for e in manifest["tasks"] if e.get("key") == "d_model")


def _report(manifest):
    report = asyncio.run(decisions.check(copy.deepcopy(manifest)))
    (d,) = report["decisions"]
    return d


def _archived(run_id):
    async def go():
        r = aioredis.from_url(REDIS_URL)
        try:
            await archive_run(r, get_archive(), run_id)
        finally:
            await r.aclose()
        return await get_archive().get_run(run_id)
    return asyncio.run(go())


def _both(run_id):
    """The decision's report from live records, then from the archive."""
    live = _report(asyncio.run(_manifest(run_id)))
    archived = _report(_archived(run_id))
    return live, archived


def test_an_unknown_alias_is_a_worker_refusal_with_one_attempt_and_no_request(ollama):
    run = _flow("openai:no-such-endpoint/m", retry={"max_attempts": 3}).run(api_url=API_URL, timeout=90)
    assert not run.ok
    assert len(ollama.inference()) == 0
    manifest = asyncio.run(_manifest(run.workflow_id))
    attempts = _model(manifest)["attempts"]
    assert len(attempts) == 1 and attempts[0]["status"] == "failed"
    assert attempts[0]["failure"]["kind"] == "worker_refused"
    for d in _both(run.workflow_id):
        assert d["verdict"] == "missing"
        assert d["failure"]["step"] == "model" and d["failure"]["kind"] == "worker_refused"
        assert d["failure"]["attempts"] == 1


def test_a_refusal_at_the_request_step_is_static_and_sends_nothing(ollama):
    @gz.workflow
    def runtime_schema():
        s = gz.python("result = {'type': 'object', 'properties': {'ok': {'oneOf': [{'type': 'boolean'}]}}}",
                      name="schema")
        gz.model_decision("ollama:qwen-synthetic:1b", "decide", s, name="d")
    run = runtime_schema.run(api_url=API_URL, timeout=90)
    assert not run.ok and len(ollama.inference()) == 0
    for d in _both(run.workflow_id):
        assert d["verdict"] == "missing" and d["failure"]["step"] == "request"
        assert d["failure"]["kind"] == "request_refused"


def test_a_connection_that_cannot_be_made_is_not_a_delivery():
    with PortLock(11434):                       # nothing listens there while this test holds it
        run = _flow("ollama:qwen-synthetic:1b", retry={"max_attempts": 2, "delay": 1, "backoff": "fixed", "jitter": False}).run(api_url=API_URL, timeout=120)
    assert not run.ok
    manifest = asyncio.run(_manifest(run.workflow_id))
    kinds = [a.get("failure", {}).get("kind") for a in _model(manifest)["attempts"]]
    assert kinds and set(kinds) == {"connection_failed"}
    for d in _both(run.workflow_id):
        assert d["failure"]["kind"] == "connection_failed" and d["failure"]["attempts"] == len(kinds)


@pytest.mark.parametrize("selector,dialect", [("ollama:qwen-synthetic:1b", "ollama"),
                                              ("openai:stack-hosted/synthetic-model", "openai")])
def test_no_reply_in_time_is_delivery_uncertain(ollama, selector, dialect):
    ollama.delays = {1: 6}                      # the first request waits longer than the task allows
    ollama.queue(dialect, generate_reply('{"ok": true}') if dialect == "ollama" else chat_reply('{"ok": true}'))
    run = _flow(selector, retry={"max_attempts": 1}, timeout=2).run(api_url=API_URL, timeout=90)
    assert not run.ok and len(ollama.inference()) == 1
    for d in _both(run.workflow_id):
        assert d["failure"]["kind"] == "delivery_uncertain"


@pytest.mark.parametrize("selector", ["ollama:qwen-synthetic:1b", "openai:stack-hosted/synthetic-model"])
@pytest.mark.parametrize("status,attempts", [(400, 1), (503, 2)])
def test_an_error_status_is_an_http_failure_and_retries_stay_as_they_were(ollama, selector, status, attempts):
    ollama.status = {1: status, 2: status}
    run = _flow(selector, retry={"max_attempts": 2, "delay": 1, "backoff": "fixed", "jitter": False}).run(api_url=API_URL, timeout=120)
    assert not run.ok
    assert len(ollama.inference()) == attempts
    manifest = asyncio.run(_manifest(run.workflow_id))
    recorded = _model(manifest)["attempts"]
    assert len(recorded) == attempts
    assert all(a["failure"] == {**a["failure"], "kind": "http_error", "status": status} for a in recorded)
    for d in _both(run.workflow_id):
        assert d["failure"]["kind"] == "http_error" and d["failure"]["status"] == status
        assert d["failure"]["attempts"] == attempts


def test_a_completed_rejection_is_a_decision_not_a_failure(ollama):
    ollama.queue("ollama", generate_reply("Here it is: {\"ok\": true}"))
    run = _flow("ollama:qwen-synthetic:1b").run(api_url=API_URL, timeout=90)
    assert run.ok and run["d"]["status"] == "rejected"
    for d in _both(run.workflow_id):
        assert d["verdict"] == "verified" and d["status"] == "rejected" and d["failure"] is None


@gz.workflow
def ordinary_call():
    gz.ollama("plain", "qwen-synthetic:1b", name="plain", retry={"max_attempts": 1})


def test_an_ordinary_model_tasks_failed_attempt_is_unchanged(ollama):
    ollama.status = {1: 400}
    run = ordinary_call.run(api_url=API_URL, timeout=90)
    assert not run.ok
    manifest = asyncio.run(_manifest(run.workflow_id))
    (attempt,) = next(e for e in manifest["tasks"] if e.get("key") == "plain")["attempts"]
    assert attempt["status"] == "failed" and "failure" not in attempt
    assert "(status 400)" in attempt["error"]
