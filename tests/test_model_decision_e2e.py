"""
0.5.10 (G10-01, G10-03, G10-05, G10-07): gz.model_decision run by Gleitzeit itself.

Against `gleitzeit serve` in the isolated test stack, whose workers call Ollama at
localhost:11434: a synthetic Ollama listens there (tests/model_fakes.py) - no real model. The
hosted path has no endpoint configured in the stack's gleitzeit.yaml and is covered at handler and
graph level (test_model_request.py, test_model_decision_graph.py).

- a standalone workflow: one decision, accepted, with its evidence;
- a map over items with per-item schemas and settings: each request carries its own, an empty map
  makes no request;
- two actors in one decision moment, the second reply arriving first: each proposal and its
  evidence reach the right item exactly once, also with identical answers, and a rejection of one
  leaves the other's attribution intact;
- a rejected answer is a completed decision without a proposal and causes no second model call;
- an execution failure fails the model task; nothing after it runs.
"""

import asyncio
import hashlib
import json

import pytest

import gleitzeit as gz
from conftest import API_URL

from model_fakes import FakeModels, PortLock, generate_reply

pytestmark = pytest.mark.api

CHOICE = {"type": "object", "required": ["choice", "resource"], "additionalProperties": False,
          "properties": {"choice": {"enum": ["open", "defer", "stop"]}, "resource": {"type": "string"}}}
NO_OPEN = {**CHOICE, "properties": {**CHOICE["properties"], "choice": {"enum": ["defer", "stop"]}}}


@pytest.fixture
def ollama():
    """The synthetic Ollama on localhost:11434 for the stack's workers, one test at a time."""
    with PortLock(11434):
        loop = asyncio.new_event_loop()
        fake = FakeModels()
        thread_loop = {"loop": loop}

        import threading
        ready = threading.Event()

        def serve():
            asyncio.set_event_loop(loop)
            loop.run_until_complete(fake.start(port=11434))
            ready.set()
            loop.run_forever()
        t = threading.Thread(target=serve, daemon=True)
        t.start()
        assert ready.wait(10)
        try:
            yield fake
        finally:
            asyncio.run_coroutine_threadsafe(fake.stop(), loop).result(10)
            loop.call_soon_threadsafe(loop.stop)
            t.join(10)
            del thread_loop


def _answer(choice, resource="bay-1"):
    return generate_reply(json.dumps({"choice": choice, "resource": resource}), model="qwen-synthetic:1b")


def _decisions(run, name):
    """The decisions of a map, by item order."""
    return list(run[name])


def test_a_standalone_decision_without_planspiel(ollama):
    import importlib.util
    assert importlib.util.find_spec("planspiel") is None                  # Gleitzeit alone
    ollama.queue("ollama", _answer("stop"))

    @gz.workflow
    def standalone():
        gz.model_decision("ollama:qwen-synthetic:1b", "Choose for unit A.", CHOICE,
                          options={"temperature": 0, "seed": 1, "num_predict": 64})

    run = standalone.run(api_url=API_URL, timeout=90)
    assert run.ok, run.errors
    d = run["decision"]
    assert d["status"] == "accepted" and d["proposal"] == {"choice": "stop", "resource": "bay-1"}
    sent = ollama.inference()
    assert len(sent) == 1
    body = sent[0]["body"]
    assert body["prompt"] == "Choose for unit A." and body["options"] == {"temperature": 0, "seed": 1, "num_predict": 64}
    assert body["format"]["properties"]["choice"] == {"type": "string", "enum": ["open", "defer", "stop"]}
    assert d["hashes"]["prompt_sha256"] == hashlib.sha256("Choose for unit A.".encode()).hexdigest()
    assert d["completion"]["reported_model"] == "qwen-synthetic:1b" and d["completion"]["done_reason"] == "stop"


def test_mapped_items_carry_their_own_schemas_and_settings_and_an_empty_map_calls_nothing(ollama):
    ollama.routes = {"item one": (0, _answer("open")), "item two": (0, _answer("open"))}

    @gz.workflow
    def moment(items):
        gz.map(lambda it: gz.model_decision("ollama:qwen-synthetic:1b", it.prompt, it.schema, options=it.options),
               items, name="decisions")

    items = [{"prompt": "item one", "schema": CHOICE, "options": {"temperature": 0, "seed": 1}},
             {"prompt": "item two", "schema": NO_OPEN, "options": {"temperature": 0.7, "seed": 2}}]
    run = moment.run(items, api_url=API_URL, timeout=90)
    assert run.ok, run.errors
    one, two = _decisions(run, "decisions")
    by_prompt = {r["body"]["prompt"]: r["body"] for r in ollama.inference()}
    assert by_prompt["item one"]["format"]["properties"]["choice"]["enum"] == ["open", "defer", "stop"]
    assert by_prompt["item two"]["format"]["properties"]["choice"]["enum"] == ["defer", "stop"]
    assert by_prompt["item one"]["options"] == {"temperature": 0, "seed": 1}
    assert by_prompt["item two"]["options"] == {"temperature": 0.7, "seed": 2}
    assert one["status"] == "accepted"
    assert two["status"] == "rejected" and two["rejection"]["stage"] == "schema"    # "open" not allowed there
    assert len(ollama.inference()) == 2                                             # no second call

    empty = moment.run([], api_url=API_URL, timeout=90)
    assert empty.ok and len(ollama.inference()) == 2


@pytest.mark.parametrize("second", ["same", "rejected"])
def test_two_actors_reversed_reply_order_each_gets_its_own_decision(ollama, second):
    first_answer = _answer("open", "bay-1")
    second_answer = _answer("open", "bay-1") if second == "same" else generate_reply("not json")
    ollama.routes = {"actor A wants bay-1": (2.0, first_answer),          # A's reply arrives last
                     "actor B wants bay-1": (0, second_answer)}

    @gz.workflow
    def contested(items):
        gz.map(lambda it: gz.model_decision("ollama:qwen-synthetic:1b", it.prompt, CHOICE), items, name="moment")

    run = contested.run([{"prompt": "actor A wants bay-1"}, {"prompt": "actor B wants bay-1"}],
                        api_url=API_URL, timeout=90)
    assert run.ok, run.errors
    a, b = _decisions(run, "moment")
    assert a["hashes"]["prompt_sha256"] == hashlib.sha256(b"actor A wants bay-1").hexdigest()
    assert b["hashes"]["prompt_sha256"] == hashlib.sha256(b"actor B wants bay-1").hexdigest()
    assert a["hashes"]["answer_sha256"] == hashlib.sha256(first_answer["response"].encode()).hexdigest()
    assert b["hashes"]["answer_sha256"] == hashlib.sha256(second_answer["response"].encode()).hexdigest()
    assert a["status"] == "accepted" and a["proposal"] == {"choice": "open", "resource": "bay-1"}
    if second == "same":
        assert b["status"] == "accepted" and b["proposal"] == a["proposal"]      # both want it: the caller decides
    else:
        assert b["status"] == "rejected" and b["rejection"]["stage"] == "syntax"
    assert a["decision_id"] != b["decision_id"]
    prompts = sorted(r["body"]["prompt"] for r in ollama.inference())
    assert prompts == ["actor A wants bay-1", "actor B wants bay-1"]             # each request its own input only
    assert ollama.replied == ["actor B wants bay-1", "actor A wants bay-1"]      # B's reply went out first


def test_a_rejected_answer_is_a_completed_decision_and_no_second_call(ollama):
    ollama.queue("ollama", generate_reply('Sure: {"choice": "stop", "resource": "bay-1"}'))

    @gz.workflow
    def one():
        gz.model_decision("ollama:qwen-synthetic:1b", "Choose.", CHOICE)

    run = one.run(api_url=API_URL, timeout=90)
    assert run.ok, run.errors
    d = run["decision"]
    assert d["status"] == "rejected" and d["proposal"] is None and d["rejection"]["stage"] == "syntax"
    assert d["readings"]["compat-v0"]["accepted"] is True                      # recorded, no rescue
    assert len(ollama.inference()) == 1


def test_an_execution_failure_fails_the_model_task_and_nothing_after_it_runs(ollama):
    ollama.status = {1: 400}                                                     # not retried

    @gz.workflow
    def broken():
        gz.model_decision("ollama:qwen-synthetic:1b", "Choose.", CHOICE)

    run = broken.run(api_url=API_URL, timeout=90)
    assert not run.ok and "decision_model" in run.errors
    assert "decision" not in run.results or run.results.get("decision") is None
    assert len(ollama.inference()) == 1
