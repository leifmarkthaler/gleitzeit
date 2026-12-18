"""
The same paths with decisions defined now (the current contract): no proposal on a completion
failure, however the decision is reached.

Through `gleitzeit serve` in the isolated stack against a synthetic model. A legal object that
arrives with a length stop, a content filter or a refusal yields no proposal - rejected at stage
`completion` - under either governing reader, when the decision is:
- in a fresh run, in a map body and in a loop body;
- made again by a replay from its request step, or from its model step (the preparation reused:
  the call is still a fresh model execution, and verifies).
A legal completion is accepted on every path (the positive control). Provider requests are counted.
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
from test_decision_check import _manifest

pytestmark = pytest.mark.api

FLAG = {"type": "object", "required": ["ok"], "additionalProperties": False,
        "properties": {"ok": {"type": "boolean"}}}
OBJECT = '{"ok": true}'
LOCAL, HOSTED = "ollama:qwen-synthetic:1b", "openai:stack-hosted/synthetic-model"
READERS = ("strict-v1", "compat-v0")

# a legal object with an explicit completion failure (or none: the positive control)
REPLIES = {
    "local length stop": (LOCAL, "ollama", lambda: generate_reply(OBJECT, done_reason="length")),
    "hosted content filter": (HOSTED, "openai", lambda: chat_reply(OBJECT, finish_reason="content_filter")),
    "hosted refusal": (HOSTED, "openai", lambda: chat_reply(OBJECT, refusal="Not this one.")),
    "local legal completion": (LOCAL, "ollama", lambda: generate_reply(OBJECT)),
    "hosted legal completion": (HOSTED, "openai", lambda: chat_reply(OBJECT)),
}


def _expect(record, case):
    if "legal completion" in case:
        assert record["status"] == "accepted" and record["proposal"] == {"ok": True}, record
    else:
        assert record["status"] == "rejected" and record["proposal"] is None, record
        assert record["rejection"]["stage"] == "completion"
        assert record["readings"]["strict-v1"]["accepted"] and record["readings"]["compat-v0"]["accepted"]


def _check(run_id):
    return asyncio.run(decisions.check(copy.deepcopy(asyncio.run(_manifest(run_id)))))


def _single(selector, reader):
    @gz.workflow
    def single():
        d = gz.model_decision(selector, "decide", FLAG, reader=reader, name="choice")
        gz.python("result = inputs['d']['status']", d=d, name="consumer")
    return single


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("case", sorted(REPLIES))
@pytest.mark.parametrize("start", ["choice_request", "choice_model"])
def test_a_replay_makes_the_decision_again_under_the_current_contract(ollama, reader, case, start):
    selector, dialect, reply = REPLIES[case]
    ollama.queue(dialect, chat_reply('{"ok": false}') if dialect == "openai" else generate_reply('{"ok": false}'))
    parent = _single(selector, reader).run(api_url=API_URL, timeout=90)
    assert parent.ok and parent["choice"]["status"] == "accepted", parent.errors
    ollama.queue(dialect, reply())

    async def go():
        async with GleitzeitClient(API_URL) as c:
            plan = await c.replay_workflow(parent.workflow_id, from_task=start)
            await c.wait_for_workflow(plan["workflow_id"], timeout=90)
            return plan["workflow_id"]
    child = asyncio.run(go())
    assert len(ollama.inference()) == 2                         # the parent's call and one fresh call
    manifest = asyncio.run(_manifest(child))
    entry = next(e for e in manifest["tasks"] if e["key"] == "choice")
    raw = entry["state"]["result"]
    _expect(json.loads(raw) if isinstance(raw, str) else raw, case)
    report = _check(child)
    (d,) = report["decisions"]
    assert d["verdict"] == "verified" and d["model_execution"] == "fresh" and d["contract"] == 2, d
    assert sorted(d["reused_steps"]) == (["request"] if start == "choice_model" else [])


def _mapped(selector, reader):
    @gz.workflow
    def flow(items):
        gz.map(lambda it: gz.model_decision(selector, it.prompt, FLAG, reader=reader, name="actor_choice"),
               items, name="actors")
    return flow


def _looped(selector, reader):
    @gz.workflow
    def flow():
        gz.loop(lambda previous: gz.model_decision(selector, "round", FLAG, reader=reader, name="round_choice"),
                max_iterations=2, name="rounds")
    return flow


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("case", sorted(REPLIES))
@pytest.mark.parametrize("shape", ["map", "loop"])
def test_in_a_map_or_loop_body(ollama, reader, case, shape):
    selector, dialect, reply = REPLIES[case]
    ollama.queue(dialect, reply(), reply())
    if shape == "map":
        run = _mapped(selector, reader).run([{"prompt": "a"}, {"prompt": "b"}], api_url=API_URL, timeout=120)
    else:
        run = _looped(selector, reader).run(api_url=API_URL, timeout=120)
    assert run.ok, run.errors
    manifest = asyncio.run(_manifest(run.workflow_id))
    records = [json.loads(e["state"]["result"]) if isinstance(e["state"]["result"], str) else e["state"]["result"]
               for e in manifest["tasks"] if (e.get("key") or "").startswith(("actor_choice[", "round_choice#"))]
    assert len(records) == 2 and len(ollama.inference()) == 2
    for record in records:
        _expect(record, case)
    report = _check(run.workflow_id)
    assert report["verified"], report
