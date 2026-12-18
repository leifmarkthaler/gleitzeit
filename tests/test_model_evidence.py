"""
The model handlers keep the evidence of a completion.

Against a synthetic service (tests/model_fakes.py), never a real provider. The old result fields
stay as they were; the new evidence is under `completion`:
- hosted (OpenAI-compatible chat): requested and reported model apart, the provider's response
  id, the finish reason, an explicit refusal, and the transformations of the delivered text;
- Ollama generate: requested and reported model apart, done and done_reason for an ordinary and
  a streamed answer, and a stream that ends without its terminal frame (the task fails, and the
  failure keeps the evidence).
A field the service did not send stays unknown, named in `missing` - never filled in from the
request.
"""

import json

import pytest
import pytest_asyncio

from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers.ollama import OllamaHandler
from gleitzeit.handlers.openai_compatible import OpenAICompatibleHandler

from model_fakes import FakeModels, chat_reply, generate_reply, generate_stream


@pytest_asyncio.fixture
async def fake():
    server = await FakeModels().start()
    yield server
    await server.stop()


def hosted(fake):
    return OpenAICompatibleHandler({"endpoints": {"lab": {"base_url": fake.url + "/v1"}}})


def chat_task(**params):
    return Task(id="t-chat", workflow_id="wf-evidence", name="ask", protocol="openai/v1", method="openai/chat",
                params={"model": "vendor/model-a:1", "prompt": "Choose.", "endpoint": "lab", **params})


def local(fake):
    handler = OllamaHandler({"base_url": fake.url})
    handler.PROVENANCE_TTL_S = 0
    return handler


def generate_task(**params):
    return Task(id="t-gen", workflow_id="wf-evidence", name="ask", protocol="ollama/v1", method="ollama/generate",
                params={"model": "qwen-synthetic:1b", "prompt": "Choose.", **params})


# --------------------------------------------------------------------------- hosted

@pytest.mark.asyncio
async def test_hosted_requested_and_reported_model_id_and_finish_reason(fake):
    fake.queue("openai", chat_reply('{"choice": "open"}', model="vendor/model-a:1-2026", reply_id="resp-7"))
    result = await hosted(fake).execute(chat_task())
    assert result.status == TaskStatus.COMPLETED, result.error
    out = result.result
    assert out["response"] == '{"choice": "open"}' and out["model"] == "vendor/model-a:1-2026"   # old fields
    c = out["completion"]
    assert c["requested_model"] == "vendor/model-a:1" and c["reported_model"] == "vendor/model-a:1-2026"
    assert c["response_id"] == "resp-7" and c["finish_reason"] == "stop"
    assert c["refusal"] is None and c["transformations"] == [] and c["missing"] == []
    assert len(fake.inference()) == 1


@pytest.mark.asyncio
async def test_hosted_missing_model_and_id_stay_unknown(fake):
    fake.queue("openai", chat_reply('{"choice": "open"}', drop=("model", "id")))
    out = (await hosted(fake).execute(chat_task())).result
    c = out["completion"]
    assert c["reported_model"] is None and c["response_id"] is None
    assert set(c["missing"]) == {"model", "id"}
    assert c["requested_model"] == "vendor/model-a:1"
    assert out["model"] == "vendor/model-a:1"           # the old display field keeps its fallback


@pytest.mark.asyncio
async def test_hosted_explicit_refusal_is_kept(fake):
    fake.queue("openai", chat_reply(None, refusal="I can't help with that.", finish_reason="stop"))
    c = (await hosted(fake).execute(chat_task())).result["completion"]
    assert c["refusal"] == "I can't help with that."


@pytest.mark.asyncio
async def test_hosted_transformations_of_the_delivered_text_are_recorded(fake):
    fake.queue("openai", chat_reply('<thought>hidden</thought>\n  {"choice": "stop"}\n'))
    out = (await hosted(fake).execute(chat_task())).result
    c = out["completion"]
    assert out["response"] == '{"choice": "stop"}'
    assert "removed <thought> blocks" in c["transformations"]
    assert "stripped surrounding whitespace" in c["transformations"]
    assert "hidden" not in str(c)                                   # no hidden reasoning in evidence


@pytest.mark.asyncio
async def test_hosted_length_stop_is_kept(fake):
    fake.queue("openai", chat_reply('{"choice": "op', finish_reason="length"))
    c = (await hosted(fake).execute(chat_task())).result["completion"]
    assert c["finish_reason"] == "length"


# --------------------------------------------------------------------------- Ollama generate

@pytest.mark.asyncio
async def test_ollama_ordinary_answer_reports_model_done_and_reason(fake):
    fake.queue("ollama", generate_reply('{"choice": "defer"}', model="qwen-synthetic:1b-q4", done_reason="stop"))
    result = await local(fake).execute(generate_task())
    assert result.status == TaskStatus.COMPLETED, result.error
    out = result.result
    assert out["response"] == '{"choice": "defer"}' and out["model"] == "qwen-synthetic:1b"      # old field
    c = out["completion"]
    assert c["requested_model"] == "qwen-synthetic:1b" and c["reported_model"] == "qwen-synthetic:1b-q4"
    assert c["done"] is True and c["done_reason"] == "stop" and c["terminal_frame"] is True
    assert c["missing"] == []
    assert len(fake.inference()) == 1 and len(fake.metadata()) >= 1           # counted apart


@pytest.mark.asyncio
async def test_ollama_streamed_answer_keeps_the_final_frame(fake):
    fake.queue("ollama", generate_stream('{"choice": "open"}', done_reason="length"))
    out = (await local(fake).execute(generate_task(stream=True))).result
    assert out["response"] == '{"choice": "open"}'
    c = out["completion"]
    assert c["done"] is True and c["done_reason"] == "length" and c["terminal_frame"] is True


@pytest.mark.asyncio
async def test_ollama_stream_without_its_terminal_frame_is_incomplete(fake):
    """The task fails - partial text is never a result - and the failure keeps the evidence."""
    fake.queue("ollama", generate_stream('{"choice": "open"}', terminal=False))
    result = await local(fake).execute(generate_task(stream=True))
    assert result.status == TaskStatus.FAILED and result.result is None
    assert "[TASK_RESULT_INVALID]" in result.error and "terminal frame" in result.error
    evidence = json.loads(result.error.split("evidence: ", 1)[1])
    assert evidence["response_chars"] == len('{"choice": "open"}')
    c = evidence["completion"]
    assert c["terminal_frame"] is False and c["done"] is False


@pytest.mark.asyncio
async def test_ollama_missing_model_and_reason_stay_unknown(fake):
    fake.queue("ollama", generate_reply('{"choice": "open"}', model=None, done_reason=None))
    c = (await local(fake).execute(generate_task())).result["completion"]
    assert c["reported_model"] is None and c["done_reason"] is None
    assert set(c["missing"]) == {"model", "done_reason"}
    assert c["requested_model"] == "qwen-synthetic:1b"
