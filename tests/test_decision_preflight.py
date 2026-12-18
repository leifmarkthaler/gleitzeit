"""
The public, thin preflight of a decision request: gleitzeit.decisions.parse_selector,
gleitzeit.decisions.preflight and gleitzeit.decisions.RequestRefused.

- A consumer imports nothing internal: the selector's identity, and the settings and schema
  checked for the provider, without submitting anything and without any network access.
- preflight takes the selector string - the parsed dictionary is refused, not accepted silently.
- An endpoint alias is not resolved here (the worker resolves it); no model list is asked for.
- Through `gleitzeit serve` in the isolated stack: what preflight returns is exactly what the
  decision's own request step recorded, local and hosted.
"""

import asyncio
import socket

import pytest

import gleitzeit as gz
from gleitzeit import decisions
from conftest import API_URL

from model_fakes import chat_reply, generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434
from test_decision_check import _manifest

FLAG = {"type": "object", "required": ["ok"], "additionalProperties": False,
        "properties": {"ok": {"type": "boolean"}}}


def test_the_public_names():
    for name in ("parse_selector", "preflight", "RequestRefused", "check", "check_run"):
        assert hasattr(decisions, name), name
    assert issubclass(decisions.RequestRefused, ValueError)


@pytest.mark.parametrize("selector,identity", [
    ("ollama:qwen3:4b", {"provider": "ollama", "endpoint": None, "model": "qwen3:4b", "identity": "ollama:qwen3:4b"}),
    ("openai:lab/org/model:2026", {"provider": "openai", "endpoint": "lab", "model": "org/model:2026",
                                   "identity": "openai:lab/org/model:2026"}),
])
def test_a_selector_gives_its_identity(selector, identity):
    assert decisions.parse_selector(selector) == identity


@pytest.mark.parametrize("selector", [
    "http://localhost:11434/qwen", "ollama: qwen", "ollama:", "openai:lab", "openai:/m", "mistral:large",
    "", None, {"provider": "ollama", "model": "qwen3:4b"},
])
def test_a_refused_selector_raises_the_public_refusal(selector):
    with pytest.raises(decisions.RequestRefused):
        decisions.parse_selector(selector)


@pytest.fixture
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("preflight opened a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def test_preflight_checks_without_submitting_or_resolving(no_network):
    local = decisions.preflight("ollama:qwen3:4b", FLAG, {"temperature": 0, "seed": 3, "think": False,
                                                          "num_predict": None})
    assert local["target"]["identity"] == "ollama:qwen3:4b"
    assert local["options"] == {"temperature": 0, "seed": 3} and local["think"] is False
    assert local["omitted"] == ["num_predict"] and local["format"] == local["wire_schema"]
    # an alias no configuration knows: not this function's to resolve - the worker refuses it
    hosted = decisions.preflight("openai:not-configured-here/m", FLAG, {"max_tokens": 32})
    assert hosted["target"]["endpoint"] == "not-configured-here"
    assert hosted["response_format"]["json_schema"]["schema"] == hosted["wire_schema"]


@pytest.mark.parametrize("args", [
    ("ollama:qwen3:4b", {**FLAG, "properties": {"ok": {"oneOf": [{"type": "boolean"}]}}}, None),
    ("ollama:qwen3:4b", {**FLAG, "properties": {"ok": {"type": "object", "additionalProperties": {"not": {}}}}}, None),
    ("ollama:qwen3:4b", FLAG, {"temperature": True}),
    ("ollama:qwen3:4b", FLAG, {"max_tokens": 10}),                  # the hosted name of num_predict
    ("openai:lab/m", FLAG, {"num_predict": 10}),
    ("openai:lab/m", FLAG, {"top_k": 5}),
    ("ollama:qwen3:4b", {"type": "array"}, None),
])
def test_preflight_refuses_what_cannot_be_sent_faithfully(no_network, args):
    with pytest.raises(decisions.RequestRefused):
        decisions.preflight(*args)


def test_preflight_takes_the_selector_string_not_the_parsed_dictionary():
    parsed = decisions.parse_selector("ollama:qwen3:4b")
    with pytest.raises(decisions.RequestRefused, match="selector"):
        decisions.preflight(parsed, FLAG)


def test_preflight_refuses_an_unknown_constraint_choice():
    with pytest.raises(decisions.RequestRefused):
        decisions.preflight("ollama:qwen3:4b", FLAG, constraints="sometimes")


@gz.workflow
def two_routes():
    gz.model_decision("ollama:qwen-synthetic:1b", "local", FLAG, options={"temperature": 0, "seed": 9}, name="local")
    gz.model_decision("openai:stack-hosted/synthetic-model", "hosted", FLAG, options={"max_tokens": 16},
                      name="hosted")


@pytest.mark.api
def test_preflight_equals_what_the_decisions_request_step_recorded(ollama):
    ollama.routes = {"local": (0, generate_reply('{"ok": true}')), "hosted": (0, chat_reply('{"ok": true}'))}
    run = two_routes.run(api_url=API_URL, timeout=90)
    assert run.ok, run.errors
    manifest = asyncio.run(_manifest(run.workflow_id))
    import json

    def stored(key):
        entry = next(e for e in manifest["tasks"] if e.get("key") == key)
        raw = entry["state"]["result"]
        return json.loads(raw) if isinstance(raw, str) else raw
    assert stored("local_request") == decisions.preflight("ollama:qwen-synthetic:1b", FLAG,
                                                          {"temperature": 0, "seed": 9})
    assert stored("hosted_request") == decisions.preflight("openai:stack-hosted/synthetic-model", FLAG,
                                                           {"max_tokens": 16})
