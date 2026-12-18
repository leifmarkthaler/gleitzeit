"""
The completion rule is independent of the syntax rule.

For every decision gz.model_decision makes, an explicit completion failure reported by the provider
- a non-empty refusal, a length stop, a content filter, an answer reported not done - prevents a
proposal whichever reader governs: the decision is rejected at stage `completion`. Both readings
stay recorded, each with its own syntax result. There is no fallback from one reader to the other,
no repair and no repeated inference. An unknown completion fact stays unknown and does not reject.

At the reading step (the json/read task, as a decision runs it) for each governing reader with a
legal object, with blank text and with missing metadata; and end to end through `gleitzeit serve`
in the isolated stack against a synthetic model, local and hosted, counting provider requests.
"""

import asyncio
import json

import pytest

import gleitzeit as gz
from gleitzeit import decisions
from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers.json_handler import JsonHandler
from conftest import API_URL

from model_fakes import OMIT, chat_reply, generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434
from test_decision_check import _manifest

pytestmark = pytest.mark.api

OBJECT = '{"ok": true}'
FLAG = {"type": "object", "required": ["ok"], "additionalProperties": False,
        "properties": {"ok": {"type": "boolean"}}}
READERS = ("strict-v1", "compat-v0")

# completion facts as the handlers record them -> the failure's kind
FAILURES = {
    "hosted refusal": ({"finish_reason": "stop", "refusal": "I will not answer that."}, "refusal"),
    "hosted length stop": ({"finish_reason": "length", "refusal": None}, "length"),
    "hosted content filter": ({"finish_reason": "content_filter", "refusal": None}, "content_filter"),
    "local length stop": ({"done": True, "done_reason": "length"}, "length"),
    "local not done": ({"done": False, "done_reason": None}, "incomplete"),
}
UNKNOWN = {"hosted, no finish reason": {"finish_reason": None, "refusal": None, "missing": ["finish_reason"]},
           "local, nothing said": {"done": None, "done_reason": None, "missing": ["done", "done_reason"]}}


def _visible(text):
    if text is None:
        return {"state": "null", "text": None, "sha256": None, "chars": None}
    import hashlib
    return {"state": "present" if text else "empty", "text": text,
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "chars": len(text)}


def _read(text, completion, primary):
    result = asyncio.run(JsonHandler({}).execute(
        Task(id="r", workflow_id="wf", name="r", protocol="json/v1", method="json/read",
             params={"visible": _visible(text), "completion": completion, "reader": primary, "contract": 2})))
    assert result.status == TaskStatus.COMPLETED, result.error
    return result.result


@pytest.mark.parametrize("primary", READERS)
@pytest.mark.parametrize("failure", sorted(FAILURES))
@pytest.mark.parametrize("text", [OBJECT, "", None])
def test_an_explicit_completion_failure_prevents_a_proposal_under_either_reader(primary, failure, text):
    completion, kind = FAILURES[failure]
    read = _read(text, completion, primary)
    assert read["accepted"] is False and read["value"] is None and read["stage"] == "completion"
    assert read["completion"]["failed"] is True and read["completion"]["kind"] == kind
    # both syntax results are kept, unaffected by the veto
    assert set(read["readings"]) == set(READERS)
    legal = text == OBJECT
    assert read["readings"]["strict-v1"]["accepted"] is legal
    assert read["readings"]["compat-v0"]["accepted"] is legal
    if legal:
        assert read["readings"]["strict-v1"]["value"] == read["readings"]["compat-v0"]["value"] == {"ok": True}


@pytest.mark.parametrize("primary", READERS)
@pytest.mark.parametrize("unknown", sorted(UNKNOWN))
def test_unknown_completion_facts_stay_unknown_and_do_not_reject(primary, unknown):
    read = _read(OBJECT, UNKNOWN[unknown], primary)
    assert read["accepted"] is True and read["value"] == {"ok": True}
    assert read["completion"] == {"failed": False, "kind": None, "reason": None, "known": False}


@pytest.mark.parametrize("primary", READERS)
def test_a_normal_stop_accepts_and_says_it_was_known(primary):
    read = _read(OBJECT, {"finish_reason": "stop", "refusal": None}, primary)
    assert read["accepted"] is True and read["completion"]["known"] is True


@pytest.mark.parametrize("primary", READERS)
def test_an_empty_refusal_text_is_not_a_refusal(primary):
    assert _read(OBJECT, {"finish_reason": "stop", "refusal": ""}, primary)["accepted"] is True


# --------------------------------------------------------------------------- end to end

def _flow(selector, primary):
    @gz.workflow
    def one():
        gz.model_decision(selector, "decide", FLAG, reader=primary, name="d", retry={"max_attempts": 3})
    return one


ROUTES = {
    "local length stop": ("ollama:qwen-synthetic:1b", "ollama", generate_reply(OBJECT, done_reason="length")),
    "local not done": ("ollama:qwen-synthetic:1b", "ollama", generate_reply(OBJECT, done=False, done_reason=None)),
    "hosted length stop": ("openai:stack-hosted/synthetic-model", "openai", chat_reply(OBJECT, finish_reason="length")),
    "hosted content filter": ("openai:stack-hosted/synthetic-model", "openai",
                              chat_reply(OBJECT, finish_reason="content_filter")),
    "hosted refusal with a legal object": ("openai:stack-hosted/synthetic-model", "openai",
                                           chat_reply(OBJECT, refusal="No.")),
    "hosted refusal, blank text": ("openai:stack-hosted/synthetic-model", "openai", chat_reply("", refusal="No.")),
}


@pytest.mark.parametrize("primary", READERS)
@pytest.mark.parametrize("route", sorted(ROUTES))
def test_end_to_end_a_completion_failure_is_a_rejection_with_one_request(ollama, primary, route):
    selector, dialect, reply = ROUTES[route]
    ollama.queue(dialect, reply, reply, reply)                  # a repeat would find an answer to accept
    run = _flow(selector, primary).run(api_url=API_URL, timeout=90)
    assert run.ok, run.errors
    record = run["d"]
    assert record["status"] == "rejected" and record["proposal"] is None
    assert record["rejection"]["stage"] == "completion"
    assert set(record["readings"]) == set(READERS)
    assert len(ollama.inference()) == 1                         # no repeat, no fallback call
    manifest = asyncio.run(_manifest(run.workflow_id))
    assert sorted(e["key"] for e in manifest["tasks"]) == sorted(
        ["d_request", "d_model", "d_read", "d_check", "d"])      # no repair task
    model = next(e for e in manifest["tasks"] if e["key"] == "d_model")
    assert len(model["attempts"]) == 1
    report = asyncio.run(decisions.check(manifest))
    assert report["verified"], report


@pytest.mark.parametrize("primary", READERS)
def test_end_to_end_missing_metadata_does_not_reject(ollama, primary):
    ollama.queue("openai", chat_reply(OBJECT, finish_reason=None))
    ollama.queue("ollama", generate_reply(OBJECT, done=OMIT, done_reason=None))
    for selector in ("openai:stack-hosted/synthetic-model", "ollama:qwen-synthetic:1b"):
        run = _flow(selector, primary).run(api_url=API_URL, timeout=90)
        assert run.ok, run.errors
        assert run["d"]["status"] == "accepted" and run["d"]["proposal"] == {"ok": True}
        assert run["d"]["completion_check"]["known"] is False
