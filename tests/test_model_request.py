"""
0.5.10, stage C (G10-02, G10-03): one model selector and the request a decision sends.

Selectors `ollama:<model>` and `openai:<endpoint>/<model>`; per-invocation options checked per
provider; the item's schema translated losslessly for the provider's constraint or refused. Every
refusal happens before inference: the synthetic service counts zero requests.
"""

import pytest
import pytest_asyncio

from gleitzeit.core import model_request as mr
from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers.ollama import OllamaHandler
from gleitzeit.handlers.openai_compatible import OpenAICompatibleHandler

from model_fakes import FakeModels, chat_reply, generate_reply

CHOICE = {"type": "object", "required": ["choice"], "additionalProperties": False,
          "properties": {"choice": {"enum": ["open", "defer", "stop"]}}}


# --------------------------------------------------------------------------- selectors (G10-02)

def test_ollama_selector():
    assert mr.parse_selector("ollama:qwen3:4b") == {"provider": "ollama", "endpoint": None,
                                                     "model": "qwen3:4b", "identity": "ollama:qwen3:4b"}


def test_hosted_selector_splits_at_the_first_slash_and_keeps_the_rest():
    a = mr.parse_selector("openai:lab/vendor/model-x:2")
    b = mr.parse_selector("openai:lab2/vendor/model-x:2")
    assert (a["endpoint"], a["model"]) == ("lab", "vendor/model-x:2")
    assert (b["endpoint"], b["model"]) == ("lab2", "vendor/model-x:2")
    assert a["identity"] != b["identity"]                 # the alias is part of the identity


@pytest.mark.parametrize("bad", ["", "qwen3", "ollama:", "openai:", "openai:lab", "openai:/model",
                                 "openai:lab/", "openai:https://api.example.com/v1/model",
                                 "openai:la b/model", " ollama:qwen", "vllm:lab/model", "openai:lab:x/model"])
def test_invalid_selectors_are_refused(bad):
    with pytest.raises(mr.RequestError):
        mr.parse_selector(bad)


# --------------------------------------------------------------------------- options

def test_options_per_provider():
    assert mr.check_options("ollama", {"temperature": 0, "seed": 7, "num_predict": 64}) == \
        {"temperature": 0, "seed": 7, "num_predict": 64}
    assert mr.check_options("openai", {"max_tokens": 128}) == {"max_tokens": 128}


@pytest.mark.parametrize("provider,options", [("openai", {"num_predict": 64}), ("ollama", {"max_tokens": 64}),
                                              ("openai", {"bogus": 1}), ("ollama", "fast")])
def test_conflicting_or_unknown_options_are_refused(provider, options):
    with pytest.raises(mr.RequestError):
        mr.check_options(provider, options)


# --------------------------------------------------------------------------- schema (G10-03)

def test_a_homogeneous_string_enum_gets_its_implied_type_losslessly():
    wire, notes = mr.wire_schema(CHOICE)
    assert wire["properties"]["choice"] == {"type": "string", "enum": ["open", "defer", "stop"]}
    assert notes and "choice" in notes[0]
    assert "type" not in CHOICE["properties"]["choice"]          # the original is not changed


@pytest.mark.parametrize("bad", [
    {"type": "object", "if": {"required": ["a"]}, "then": {"required": ["b"]}},
    {"type": "object", "properties": {"a": {"oneOf": [{"type": "string"}, {"type": "integer"}]}}},
    {"type": "object", "properties": {"a": {"not": {"type": "string"}}}},
    {"type": "object", "patternProperties": {"^x": {"type": "string"}}},
    {"type": "array", "items": {"type": "string"}},
    {"type": "object", "properties": {"a": {"format": "date"}}},
])
def test_constraints_that_cannot_be_sent_faithfully_are_refused(bad):
    with pytest.raises(mr.RequestError):
        mr.wire_schema(bad)


def test_prepare_ollama_sends_the_schema_as_format():
    req = mr.prepare("ollama:qwen3:4b", CHOICE, {"temperature": 0, "seed": 1, "num_predict": 32})
    assert req["format"] == req["wire_schema"] and req["response_format"] is None
    assert req["schema"] == CHOICE and req["options"] == {"temperature": 0, "seed": 1, "num_predict": 32}


def test_prepare_hosted_sends_a_strict_named_json_schema():
    req = mr.prepare("openai:lab/vendor/haiku-like", CHOICE, {"max_tokens": 128})
    rf = req["response_format"]
    assert rf["type"] == "json_schema" and rf["json_schema"]["strict"] is True
    assert rf["json_schema"]["name"] and rf["json_schema"]["schema"] == req["wire_schema"]
    assert req["format"] is None and req["options"] == {"max_tokens": 128}


def test_omitting_the_provider_constraint_is_an_explicit_recorded_choice():
    req = mr.prepare("ollama:qwen3:4b", CHOICE, constraints="omit")
    assert req["constraints"] == "omit" and req["format"] is None and req["wire_schema"] is None
    with pytest.raises(mr.RequestError):
        mr.prepare("ollama:qwen3:4b", CHOICE, constraints="maybe")


# --------------------------------------------------------------------------- the worker side: zero calls

@pytest_asyncio.fixture
async def fake():
    server = await FakeModels().start()
    yield server
    await server.stop()


@pytest.mark.asyncio
async def test_an_unknown_endpoint_alias_fails_before_any_request(fake):
    handler = OpenAICompatibleHandler({"endpoints": {"lab": {"base_url": fake.url + "/v1"}}})
    task = Task(id="t", workflow_id="wf", name="ask", protocol="openai/v1", method="openai/chat",
                params={"model": "vendor/m", "prompt": "x", "endpoint": "nowhere"})
    result = await handler.execute(task)
    assert result.status == TaskStatus.FAILED and "Unknown endpoint" in result.error
    assert fake.requests == []


@pytest.mark.asyncio
async def test_hosted_options_and_constraint_are_what_is_sent(fake):
    fake.queue("openai", chat_reply('{"choice": "open"}'))
    req = mr.prepare("openai:lab/vendor/haiku-like", CHOICE, {"max_tokens": 128})
    handler = OpenAICompatibleHandler({"endpoints": {"lab": {"base_url": fake.url + "/v1"}}})
    task = Task(id="t", workflow_id="wf", name="ask", protocol="openai/v1", method="openai/chat",
                params={"model": "vendor/haiku-like", "prompt": "x", "endpoint": "lab",
                        "options": req["options"], "response_format": req["response_format"]})
    result = await handler.execute(task)
    assert result.status == TaskStatus.COMPLETED, result.error
    body = fake.inference()[0]["body"]
    assert body["max_tokens"] == 128 and "temperature" not in body and "seed" not in body
    assert body["response_format"] == req["response_format"]


@pytest.mark.asyncio
async def test_ollama_options_and_format_are_what_is_sent_and_no_format_when_omitted(fake):
    fake.queue("ollama", generate_reply('{"choice": "open"}'), generate_reply('{"choice": "open"}'))
    handler = OllamaHandler({"base_url": fake.url})
    for constraints in ("require", "omit"):
        req = mr.prepare("ollama:qwen-synthetic:1b", CHOICE, {"temperature": 0, "seed": 3, "num_predict": 32},
                         constraints=constraints)
        task = Task(id="t-" + constraints, workflow_id="wf", name="ask", protocol="ollama/v1",
                    method="ollama/generate",
                    params={"model": "qwen-synthetic:1b", "prompt": "x", "options": req["options"],
                            "format": req["format"]})
        assert (await handler.execute(task)).status == TaskStatus.COMPLETED
    sent = [r["body"] for r in fake.inference()]
    assert sent[0]["options"] == {"temperature": 0, "seed": 3, "num_predict": 32}
    assert sent[0]["format"]["properties"]["choice"]["type"] == "string"
    assert "format" not in sent[1]


def test_every_hosted_option_accepted_is_one_the_handler_sends():
    from gleitzeit.handlers.openai_compatible import _PASSED_ON
    assert set(mr.OPTIONS["openai"]) <= set(_PASSED_ON)


@pytest.mark.asyncio
async def test_two_hosted_aliases_with_the_same_slash_model_route_to_their_own_endpoints():
    first, second = await FakeModels().start(), await FakeModels().start()
    try:
        handler = OpenAICompatibleHandler({"endpoints": {"lab": {"base_url": first.url + "/v1"},
                                                         "lab2": {"base_url": second.url + "/v1"}}})
        for selector in ("openai:lab/vendor/model-x:2", "openai:lab2/vendor/model-x:2"):
            target = mr.parse_selector(selector)
            task = Task(id="t", workflow_id="wf", name="ask", protocol="openai/v1", method="openai/chat",
                        params={"model": target["model"], "prompt": selector, "endpoint": target["endpoint"]})
            assert (await handler.execute(task)).status == TaskStatus.COMPLETED
        assert [r["body"]["messages"][-1]["content"] for r in first.inference()] == ["openai:lab/vendor/model-x:2"]
        assert [r["body"]["messages"][-1]["content"] for r in second.inference()] == ["openai:lab2/vendor/model-x:2"]
        assert {r["body"]["model"] for r in first.inference() + second.inference()} == {"vendor/model-x:2"}
    finally:
        await first.stop()
        await second.stop()
