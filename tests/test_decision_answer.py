"""
A structured decision reads the answer exactly as the provider delivered it.

Through the real model handlers against a synthetic service (no real provider is called):

- ordinary and decision calls side by side, with the same reply: the ordinary result is unchanged;
  the decision's model call (marked in its task's parameters) adds the visible content as
  delivered - its state, the text, the SHA-256 of its exact UTF-8 bytes, its length - and keeps
  separate reasoning fields out of its stored result;
- the visible content is one of present, empty, null, missing or not text, and the record keeps
  them apart; content parts are never joined;
- the hosted display text and its transformations stay what they were (a derived view); the
  expected values here are written out by hand, not computed by the product's code;
- both readers read the original content, so the same original gives the same reading through
  Ollama and through an OpenAI-compatible endpoint, under each governing reader;
- two originals whose display text and transformations are identical still read differently.
"""

import hashlib
import json

import pytest
import pytest_asyncio

from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers.json_handler import JsonHandler
from gleitzeit.handlers.ollama import OllamaHandler
from gleitzeit.handlers.openai_compatible import OpenAICompatibleHandler

from model_fakes import OMIT, FakeModels, chat_reply, generate_reply

EVIDENCE = "visible-v1"
STRIP = "stripped surrounding whitespace"
THOUGHT = "removed <thought> blocks"
OBJECT = '{"ok": true}'

# original content -> (hosted display text, its transformations, strict-v1 accepts the original)
CASES = {
    "plain": (OBJECT, (OBJECT, [], True)),
    "json whitespace": (' \n' + OBJECT + '\t\r\n', (OBJECT, [STRIP], True)),
    "no-break space": (' ' + OBJECT, (OBJECT, [STRIP], False)),
    "line separator": (OBJECT + ' ', (OBJECT, [STRIP], False)),
    "ideographic space": ('　' + OBJECT, (OBJECT, [STRIP], False)),
    # Python's str.strip() does not treat U+FEFF as whitespace: the display text keeps it
    "byte order mark": ('﻿' + OBJECT, ('﻿' + OBJECT, [], False)),
    "thought block": ('<thought>weighing it</thought>\n' + OBJECT, (OBJECT, [THOUGHT], False)),
    # only <thought> is removed by the hosted handler; a <think> block stays in the display text
    "think block": ('<think>weighing it</think>' + OBJECT, ('<think>weighing it</think>' + OBJECT, [], False)),
}


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest_asyncio.fixture
async def fake():
    server = await FakeModels().start()
    yield server
    await server.stop()


async def _hosted(fake, reply, decision):
    fake.queue("openai", reply)
    params = {"model": "m", "prompt": "x", "endpoint": "lab"}
    if decision:
        params["answer_evidence"] = EVIDENCE
    result = await OpenAICompatibleHandler({"endpoints": {"lab": {"base_url": fake.url + "/v1"}}}).execute(
        Task(id="t", workflow_id="wf", name="a", protocol="openai/v1", method="openai/chat", params=params))
    return result


async def _local(fake, reply, decision):
    fake.queue("ollama", reply)
    params = {"model": "qwen-synthetic:1b", "prompt": "x", "stream": False}
    if decision:
        params["answer_evidence"] = EVIDENCE
    return await OllamaHandler({"base_url": fake.url}).execute(
        Task(id="t", workflow_id="wf", name="a", protocol="ollama/v1", method="ollama/generate", params=params))


async def _read(out, primary):
    result = await JsonHandler({}).execute(
        Task(id="r", workflow_id="wf", name="r", protocol="json/v1", method="json/read",
             params={"visible": out["visible"], "completion": out["completion"], "reader": primary, "contract": 2}))
    assert result.status == TaskStatus.COMPLETED, result.error
    return result.result


# --------------------------------------------------------------------------- side by side

@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(CASES))
async def test_hosted_ordinary_and_decision_calls_side_by_side(fake, case):
    original, (display, transformations, _) = CASES[case]
    ordinary = (await _hosted(fake, chat_reply(original), decision=False)).result
    decision = (await _hosted(fake, chat_reply(original), decision=True)).result

    # the ordinary result is what it always was: the display text, no new fields
    assert set(ordinary) == {"response", "message", "model", "finish_reason", "usage", "endpoint", "completion"}
    assert ordinary["response"] == display and ordinary["message"]["content"] == display
    assert ordinary["completion"]["transformations"] == transformations

    # the decision's call: the same display view, and the original beside it
    assert decision["response"] == display and decision["completion"]["transformations"] == transformations
    assert decision["visible"] == {"state": "present", "text": original, "sha256": _sha(original),
                                   "chars": len(original)}
    assert decision["withheld"] == []
    assert {k: v for k, v in decision.items() if k not in ("visible", "withheld")} == ordinary


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(CASES))
async def test_local_ordinary_and_decision_calls_side_by_side(fake, case):
    original = CASES[case][0]
    ordinary = (await _local(fake, generate_reply(original), decision=False)).result
    decision = (await _local(fake, generate_reply(original), decision=True)).result
    assert "visible" not in ordinary and "withheld" not in ordinary
    assert ordinary["response"] == original                      # Ollama's text is never transformed
    assert decision["visible"] == {"state": "present", "text": original, "sha256": _sha(original),
                                   "chars": len(original)}
    assert {k: v for k, v in decision.items() if k not in ("visible", "withheld")} == ordinary


# --------------------------------------------------------------------------- states

HOSTED_STATES = [(OMIT, "missing"), (None, "null"), ("", "empty"),
                 ([{"type": "text", "text": OBJECT}], "not_text")]
LOCAL_STATES = [(OMIT, "missing"), (None, "null"), ("", "empty"), (5, "not_text"), ({"ok": True}, "not_text")]


@pytest.mark.asyncio
@pytest.mark.parametrize("content,state", HOSTED_STATES)
async def test_hosted_states_are_kept_apart_and_parts_are_never_joined(fake, content, state):
    out = (await _hosted(fake, chat_reply(content), decision=True)).result
    v = out["visible"]
    assert v["state"] == state
    if state == "empty":
        assert (v["text"], v["sha256"], v["chars"]) == ("", _sha(""), 0)
    else:
        assert (v["text"], v["sha256"], v["chars"]) == (None, None, None)
    for primary in ("strict-v1", "compat-v0"):
        read = await _read(out, primary)
        assert read["accepted"] is False and read["value"] is None
        assert read["readings"]["compat-v0"]["value"] is None            # the object in the parts is not read
        assert read["answer"]["state"] == state
        if state != "empty":
            assert state.replace("_", " ") in read["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [OMIT, None, ""])
async def test_hosted_ordinary_results_for_missing_null_and_empty_are_unchanged(fake, content):
    out = (await _hosted(fake, chat_reply(content), decision=False)).result
    assert out["response"] == "" and "visible" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("response,state", LOCAL_STATES)
async def test_local_states_are_kept_apart(fake, response, state):
    out = (await _local(fake, generate_reply(response), decision=True)).result
    assert out["visible"]["state"] == state
    read = await _read(out, "strict-v1")
    assert read["accepted"] is False and read["answer"]["state"] == state


# --------------------------------------------------------------------------- reasoning fields

SENTINEL = "reasoning-sentinel-7f3a"


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["", '{"ok": false}'])
async def test_hosted_reasoning_fields_stay_out_of_the_decision_path(fake, content):
    extra = {"reasoning_content": OBJECT + SENTINEL, "reasoning": SENTINEL}
    decision = (await _hosted(fake, chat_reply(content, message_extra=extra), decision=True)).result
    assert SENTINEL not in json.dumps(decision)
    assert decision["withheld"] == ["reasoning", "reasoning_content"]
    assert decision["visible"]["text"] == content
    read = await _read(decision, "strict-v1")
    if content:
        assert read["accepted"] is True and read["value"] == {"ok": False}       # the visible content only
    else:
        assert read["accepted"] is False and read["reason"] == "empty answer"
    # an ordinary call keeps its message as before
    ordinary = (await _hosted(fake, chat_reply(content, message_extra=extra), decision=False)).result
    assert ordinary["message"]["reasoning"] == SENTINEL


@pytest.mark.asyncio
async def test_ollama_thinking_stays_out_of_the_decision_path(fake):
    decision = (await _local(fake, generate_reply("", extra={"thinking": SENTINEL}), decision=True)).result
    assert SENTINEL not in json.dumps(decision) and decision["withheld"] == ["thinking"]
    ordinary = (await _local(fake, generate_reply("", extra={"thinking": SENTINEL}), decision=False)).result
    assert SENTINEL not in json.dumps(ordinary)                     # Ollama's ordinary result never had it


# --------------------------------------------------------------------------- readers read the original

@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(CASES))
@pytest.mark.parametrize("primary", ["strict-v1", "compat-v0"])
async def test_the_same_original_reads_the_same_through_both_routes(fake, case, primary):
    original, (_, _, strict_accepts) = CASES[case]
    hosted = await _read((await _hosted(fake, chat_reply(original), decision=True)).result, primary)
    local = await _read((await _local(fake, generate_reply(original), decision=True)).result, primary)
    assert hosted == local
    assert hosted["readings"]["strict-v1"]["accepted"] is strict_accepts
    assert hosted["readings"]["compat-v0"]["value"] == {"ok": True}
    assert hosted["accepted"] is (strict_accepts if primary == "strict-v1" else True)


@pytest.mark.asyncio
async def test_identical_display_text_and_transformations_do_not_hide_a_different_original(fake):
    space = (await _hosted(fake, chat_reply(" " + OBJECT), decision=True)).result
    nbsp = (await _hosted(fake, chat_reply(" " + OBJECT), decision=True)).result
    assert space["response"] == nbsp["response"] == OBJECT
    assert space["completion"]["transformations"] == nbsp["completion"]["transformations"] == [STRIP]
    assert space["visible"]["sha256"] != nbsp["visible"]["sha256"]
    assert (await _read(space, "strict-v1"))["accepted"] is True
    assert (await _read(nbsp, "strict-v1"))["accepted"] is False
