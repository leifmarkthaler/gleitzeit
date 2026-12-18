"""
Faithful decision requests and completion evidence, and the ordinary Ollama stream.

- The resolved schema and option values are checked before inference: a malformed schema, an
  unsupported constraint at any depth, or an invalid setting makes zero model calls.
- The effective settings record what was actually sent (an unset option is omitted, and the
  record says so); Ollama's think setting passes through the reusable interface.
- Completion metadata the service did not send stays unknown; an explicit refusal is the cause of
  a rejection even without content.
- The compatibility reading's diagnostic paths are unambiguous.
- An ordinary streamed Ollama answer that ends before its terminal frame fails its task, keeping
  the incomplete evidence, so nothing downstream consumes partial text; a complete stream is
  unchanged.
"""

import asyncio
import json
from pathlib import Path

import pytest
import pytest_asyncio

import gleitzeit as gz
from gleitzeit.core import decision_reader as dr
from gleitzeit.core import model_request as mr
from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers.ollama import OllamaHandler
from gleitzeit.handlers.openai_compatible import OpenAICompatibleHandler
from conftest import API_URL

from model_fakes import FakeModels, chat_reply, generate_reply, generate_stream
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic Ollama on localhost:11434

BASE = {"type": "object", "required": ["choice"], "properties": {"choice": {"enum": ["open", "stop"]}}}


# --------------------------------------------------------------------------- before inference

@pytest.mark.parametrize("schema", [
    {**BASE, "additionalProperties": {"oneOf": [{"type": "string"}, {"type": "integer"}]}},
    {**BASE, "properties": {"choice": {"type": "object", "additionalProperties": {"if": {"type": "string"}}}}},
    {**BASE, "required": "choice"},                                  # malformed: required is a list
    {**BASE, "properties": {"choice": {"type": "strang"}}},          # not a JSON Schema type
])
def test_a_schema_that_cannot_be_sent_faithfully_is_refused(schema):
    with pytest.raises(mr.RequestError):
        mr.prepare("ollama:q", schema)


@pytest.mark.parametrize("provider,options", [
    ("ollama", {"num_predict": {"max": 3}}), ("ollama", {"temperature": "hot"}), ("ollama", {"seed": 1.5}),
    ("ollama", {"seed": True}), ("openai", {"max_tokens": "128"}), ("openai", {"stop": 7}),
    ("openai", {"think": False}),
])
def test_an_invalid_setting_value_is_refused(provider, options):
    with pytest.raises(mr.RequestError):
        mr.check_options(provider, options)


def test_an_unset_option_is_omitted_and_the_record_says_so():
    req = mr.prepare("openai:lab/m", BASE, {"seed": None, "max_tokens": 64})
    assert req["options"] == {"max_tokens": 64} and req["omitted"] == ["seed"]


def test_think_passes_through_for_ollama_as_a_setting_of_the_request():
    req = mr.prepare("ollama:qwen3:4b", BASE, {"temperature": 0, "think": False})
    assert req["options"] == {"temperature": 0} and req["think"] is False
    assert mr.prepare("ollama:qwen3:4b", BASE, {"temperature": 0})["think"] is None


def test_a_runtime_schema_refused_before_inference_makes_no_model_call(ollama):
    @gz.workflow
    def nested(items):
        gz.map(lambda it: gz.model_decision("ollama:qwen-synthetic:1b", it.prompt, it.schema, options=it.options),
               items, name="moment")

    bad = {**BASE, "additionalProperties": {"oneOf": [{"type": "string"}, {"type": "integer"}]}}
    for item in ({"prompt": "a", "schema": bad, "options": {}},
                 {"prompt": "b", "schema": {**BASE, "required": "choice"}, "options": {}},
                 {"prompt": "c", "schema": BASE, "options": {"num_predict": {"max": 3}}}):
        run = nested.run([item], api_url=API_URL, timeout=90)
        assert not run.ok
    assert ollama.inference() == []


def test_think_false_reaches_ollama(ollama):
    ollama.queue("ollama", generate_reply('{"choice": "stop"}'))

    @gz.workflow
    def one():
        gz.model_decision("ollama:qwen-synthetic:1b", "x", BASE, options={"temperature": 0, "think": False})

    run = one.run(api_url=API_URL, timeout=90)
    assert run.ok, run.errors
    body = ollama.inference()[0]["body"]
    assert body["think"] is False and "think" not in body["options"]
    assert run["decision"]["request"]["think"] is False


# --------------------------------------------------------------------------- completion evidence

@pytest_asyncio.fixture
async def fake():
    server = await FakeModels().start()
    yield server
    await server.stop()


@pytest.mark.asyncio
async def test_an_absent_ollama_done_flag_stays_unknown(fake):
    reply = generate_reply('{"choice": "stop"}')
    reply.pop("done")
    fake.queue("ollama", reply)
    out = (await OllamaHandler({"base_url": fake.url}).execute(
        Task(id="t", workflow_id="wf", name="a", protocol="ollama/v1", method="ollama/generate",
             params={"model": "qwen-synthetic:1b", "prompt": "x"}))).result
    c = out["completion"]
    assert c["done"] is None and "done" in c["missing"]
    reading = dr.read(out["response"], "strict-v1", c)
    assert reading["accepted"] is True and reading["completion_known"] is True    # done_reason says stop


def test_an_explicit_false_done_flag_is_incomplete():
    reading = dr.read('{"choice": "stop"}', "strict-v1", {"done": False, "done_reason": None})
    assert reading["accepted"] is False and "incomplete" in reading["reason"]


@pytest.mark.parametrize("content", [None, "", "I cannot help with that."])
def test_an_explicit_refusal_is_the_cause_even_without_content(content):
    reading = dr.read(content, "strict-v1", {"finish_reason": "stop", "refusal": "I cannot help with that."})
    assert reading["accepted"] is False and reading["stage"] == "completion" and "refusal" in reading["reason"]


def test_compatibility_paths_are_unambiguous():
    r = dr.read('{"a.b": NaN, "a": {"b": Infinity}, "c": [1, -Infinity], "d\\"e": NaN}', "compat-v0")
    paths = {json.dumps(n["path"]): n["value"] for n in r["nonfinite"]}
    assert paths == {'["a.b"]': "NaN", '["a", "b"]': "Infinity", '["c", 1]': "-Infinity", '["d\\"e"]': "NaN"}


@pytest.mark.asyncio
async def test_a_hosted_refusal_without_content_keeps_its_cause(fake):
    fake.queue("openai", chat_reply(None, refusal="No.", finish_reason="stop"))
    out = (await OpenAICompatibleHandler({"endpoints": {"lab": {"base_url": fake.url + "/v1"}}}).execute(
        Task(id="t", workflow_id="wf", name="a", protocol="openai/v1", method="openai/chat",
             params={"model": "m", "prompt": "x", "endpoint": "lab"}))).result
    reading = dr.read_both(out["response"], "strict-v1", out["completion"])
    assert reading["accepted"] is False and "refusal" in reading["reason"]


# --------------------------------------------------------------------------- the ordinary stream

@gz.task
def consume(text):
    return text


@pytest.mark.parametrize("complete", [True, False])
def test_an_ordinary_stream_ending_early_fails_and_nothing_downstream_runs(ollama, complete):
    ollama.queue("ollama", generate_stream("start end", pieces=2, terminal=complete))

    @gz.workflow
    def streamed():
        answer = gz.ollama("tell me", "qwen-synthetic:1b", stream=True, name="answer")
        consume(answer.response, name="consumer")

    run = streamed.run(api_url=API_URL, timeout=90)
    assert len(ollama.inference()) == 1
    if complete:
        assert run.ok and run["consumer"] == "start end"
    else:
        assert not run.ok and "answer" in run.errors
        assert "terminal frame" in run.errors["answer"]
        assert run.results.get("consumer") is None


# --------------------------------------------------------------------------- startup wording

def test_the_monitor_and_exporter_start_messages_have_no_pictograph_prefix():
    source = (Path(__file__).resolve().parents[1] / "src" / "gleitzeit" / "core" / "async_process_manager.py").read_text()
    for line in source.splitlines():
        if "Starting Redis monitor" in line or "Starting Loki" in line:
            assert "\U0001F680" not in line, line
