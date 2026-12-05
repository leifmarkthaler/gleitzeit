"""The OpenAI-compatible handler (handlers/openai_compatible.py): endpoints,
keys, the request it sends and the result it gives - against a mocked HTTP
layer (no service needed)."""

from unittest.mock import AsyncMock, Mock, patch

import pytest

from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.core.stateless_retry_service import RetryContext, StatelessRetryService
from gleitzeit.handlers.openai_compatible import OpenAICompatibleHandler

ENDPOINTS = {"default": "gemini",
             "endpoints": {"gemini": {"base_url": "https://g.example/v1beta/openai/", "api_key_env": "TEST_GEMINI_KEY"},
                           "local": {"base_url": "http://localhost:8001/v1"}}}


def task(method="openai/chat", **params):
    return Task(id="t1", workflow_id="wf", name="ask", protocol="openai/v1", method=method,
                params={"model": "gemma-4-31b-it", **params})


async def call(handler, the_task, status=200, reply=None, text="error"):
    """Run the task against a fake service; (result, the request's url, kwargs)."""
    response = AsyncMock(status=status, json=AsyncMock(return_value=reply or {}), text=AsyncMock(return_value=text))
    request = AsyncMock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=None))
    session = AsyncMock(request=Mock(return_value=request))
    with patch("aiohttp.ClientSession") as session_class:
        session_class.return_value = AsyncMock(__aenter__=AsyncMock(return_value=session),
                                               __aexit__=AsyncMock(return_value=None))
        result = await handler.execute(the_task)
    args = session.request.call_args
    return result, (args.args[1] if args else None), (args.kwargs if args else {})


@pytest.mark.asyncio
async def test_a_prompt_becomes_a_chat_and_the_result_is_normalised(monkeypatch):
    monkeypatch.setenv("TEST_GEMINI_KEY", "secret-from-env")
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    reply = {"model": "gemma-4-31b-it", "usage": {"total_tokens": 9}, "choices": [{"finish_reason": "tool_calls",
             "message": {"role": "assistant", "content": "<thought>let me look</thought>\nOK",
                         "tool_calls": [{"id": "c1", "type": "function",
                                         "function": {"name": "lookup", "arguments": '{"name": "everest"}'}}]}}]}
    result, url, kwargs = await call(OpenAICompatibleHandler(ENDPOINTS),
                                     task(prompt="Hi", system="Be brief.", tools=tools, temperature=0.2), reply=reply)
    assert result.status == TaskStatus.COMPLETED, result.error
    assert url == "https://g.example/v1beta/openai/chat/completions"
    assert kwargs["headers"]["Authorization"] == "Bearer secret-from-env"
    assert kwargs["json"] == {"model": "gemma-4-31b-it", "temperature": 0.2, "tools": tools,
                              "messages": [{"role": "system", "content": "Be brief."},
                                           {"role": "user", "content": "Hi"}]}
    out = result.result
    assert out["response"] == "OK" and out["message"]["content"] == "OK"            # the thought is gone
    assert out["message"]["tool_calls"][0]["function"] == {"name": "lookup", "arguments": {"name": "everest"}}
    assert out["endpoint"] == "gemini" and out["usage"] == {"total_tokens": 9}


@pytest.mark.asyncio
async def test_endpoints_and_keys(monkeypatch, tmp_path):
    monkeypatch.delenv("TEST_GEMINI_KEY", raising=False)
    key_file = tmp_path / "key"
    key_file.write_text("secret-from-file\n")
    config = {"endpoints": {"g": {"base_url": "https://g", "api_key_env": "TEST_GEMINI_KEY",
                                  "api_key_file": str(key_file), "api_key": "from-config"}}}
    ok = {"choices": [{"message": {"content": "x"}}]}
    _, _, kwargs = await call(OpenAICompatibleHandler(config), task(prompt="Hi"), reply=ok)
    assert kwargs["headers"]["Authorization"] == "Bearer secret-from-file"          # env unset: the file
    _, url, kwargs = await call(OpenAICompatibleHandler(ENDPOINTS), task(prompt="Hi", endpoint="local"), reply=ok)
    assert url == "http://localhost:8001/v1/chat/completions" and "Authorization" not in kwargs["headers"]
    _, url, _ = await call(OpenAICompatibleHandler({"base_url": "http://flat/v1"}), task(prompt="Hi"), reply=ok)
    assert url == "http://flat/v1/chat/completions"                                 # one endpoint, flat config

    result, url, _ = await call(OpenAICompatibleHandler(ENDPOINTS), task(prompt="Hi", endpoint="nope"))
    assert result.status == TaskStatus.FAILED and url is None
    assert "Unknown endpoint 'nope'" in result.error and "gemini, local" in result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("status,retried", [(503, True), (429, True), (500, True), (400, False), (403, False)])
async def test_error_statuses_are_retried_or_not(status, retried):
    result, _, _ = await call(OpenAICompatibleHandler(ENDPOINTS), task(prompt="Hi"), status=status,
                              text="This model is currently experiencing high demand.")
    assert result.status == TaskStatus.FAILED and f"(status {status})" in result.error
    context = RetryContext(task_id="t1", workflow_id="wf", error_type="Exception", error_msg=result.error,
                           current_attempt=0)
    assert StatelessRetryService(AsyncMock(), {})._is_retryable_error(context) is retried


@pytest.mark.asyncio
async def test_a_chat_needs_a_prompt_or_messages():
    result, url, _ = await call(OpenAICompatibleHandler(ENDPOINTS), task())
    assert result.status == TaskStatus.FAILED and "needs a prompt or messages" in result.error and url is None


def test_gz_openai_builds_an_openai_task():
    import asyncio
    import gleitzeit
    from gleitzeit.api.routes.workflows import _check_workflow

    @gleitzeit.task
    def lookup(name):
        """A fact by name."""
        return name

    @gleitzeit.workflow
    def wf():
        gleitzeit.openai("Which fact?", "gemma-4-31b-it", endpoint="gemini", tools=[lookup], temperature=0.1)
    t = wf.to_dict()["tasks"][0]
    assert (t["type"], t["method"]) == ("openai", "openai/chat")
    assert t["params"]["endpoint"] == "gemini" and t["params"]["tools"][0]["function"]["name"] == "lookup"
    assert asyncio.run(_check_workflow(wf.to_dict()))[1] == []
