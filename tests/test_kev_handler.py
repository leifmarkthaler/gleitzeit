"""The Kev handler (handlers/kev.py) against a mocked Kev server: the requests
it sends, the model record in every result, the key (sent, never shown),
errors retried or not, the checks before a request, gz.kev, Kev on the Agents
page (core/agents.py)."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock, patch

import pytest

import gleitzeit as gz
from gleitzeit.core import agents
from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.core.stateless_retry_service import StatelessRetryService
from gleitzeit.handlers.kev import KevHandler

MODELS = {"models": [{"name": "kev-latest", "run": "jaredpalmer/kev-0.8b@v1.0", "base": "Qwen/Qwen3.5-0.8B-Base",
                      "lora": 16, "backend": "mlx", "dtype": "bfloat16", "temperature": 2.35,
                      "max_state_tokens": 65536, "batches": {"count": 3}}]}
ANSWER = {"model": "kev-latest",
          "answers": {"dept": {"type": "choice", "choice": "billing", "confidence": 0.4,
                               "probabilities": {"billing": 0.6, "shipping": 0.4}},
                      "urgent": {"type": "noul", "noul": 0.93},
                      "anger": {"type": "score", "score": 1.44, "confidence": 0.3,
                                "probabilities": {"0": 0.0, "1": 0.56, "2": 0.44}}},
          "usage": {"input_tokens": 101, "output_tokens": 40}, "latency_ms": 495}
QUESTIONS = {"dept": {"type": "choice", "instructions": "Which team?", "criteria": {"billing": "charges", "shipping": None}},
             "urgent": {"type": "noul", "instructions": "Urgent?"},
             "anger": {"type": "score", "instructions": "How angry?", "criteria": ["calm", "annoyed", "angry"]}}


def task(method, **params):
    return Task(id="t1", workflow_id="w1", name="kev", protocol="kev/v1", method=method, params=params)


def run(handler, the_task, replies):
    """Execute against a fake Kev: `replies` - (status, body) per request, in
    order (the first is GET /v1/models unless the handler knows the model).
    Returns (result, [(method, url, json, headers)])."""
    calls, queue = [], list(replies)

    def request(method, url, json=None, headers=None):
        calls.append((method, url, json, dict(headers or {})))
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, body = reply
        response = AsyncMock(status=status, text=AsyncMock(return_value=body if isinstance(body, str) else globals()["json"].dumps(body)))
        return AsyncMock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=None))

    session = Mock(request=Mock(side_effect=request))
    with patch("aiohttp.ClientSession") as cls:
        cls.return_value = AsyncMock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=None))
        result = asyncio.run(handler.execute(the_task))
    return result, calls


@pytest.fixture
def kev(monkeypatch, tmp_path):
    monkeypatch.delenv("KEV_API_KEY", raising=False)
    return KevHandler({"api_key_file": str(tmp_path / "none")})


def test_decide_sends_the_questions_and_records_which_kev_answered(kev):
    result, calls = run(kev, task("kev/decide", state="Two charges on my card.", questions=QUESTIONS),
                        [(200, MODELS), (200, ANSWER)])
    assert result.status == TaskStatus.COMPLETED, result.error
    assert [c[:2] for c in calls] == [("GET", "http://127.0.0.1:8009/v1/models"),
                                      ("POST", "http://127.0.0.1:8009/v1/systemone")]
    assert calls[1][2] == {"state": "Two charges on my card.", "model": "kev-latest", "questions": QUESTIONS}
    r = result.result
    assert r["model"] == "jaredpalmer/kev-0.8b@v1.0"                  # the checkpoint, not "kev-latest"
    assert r["kev"]["temperature"] == 2.35 and "batches" not in r["kev"]
    assert r["answers"]["dept"]["probabilities"] == {"billing": 0.6, "shipping": 0.4}
    assert r["response"] == "dept: billing (0.60); urgent: yes 0.93; anger: 1.44 of 0-2"
    assert r["usage"]["input_tokens"] == 101
    assert result.provider_url == "http://127.0.0.1:8009"
    again, calls = run(kev, task("kev/decide", state="x", questions=QUESTIONS), [(200, ANSWER)])
    assert again.status == TaskStatus.COMPLETED and len(calls) == 1   # the model record asked once


def test_separate_and_permute_use_their_endpoints(kev):
    kev._model = {"run": "r"}
    _, calls = run(kev, task("kev/decide", state="x", questions=QUESTIONS, separate=True), [(200, ANSWER)])
    assert calls[0][1].endswith("/v1/systemone/separate")
    permuted = {"runs": [{"choice": "billing"}, {"choice": "shipping"}], "argmax_stable": False,
                "spread": {"billing": 0.3, "shipping": 0.3}}
    result, calls = run(kev, task("kev/permute", state="x", questions=QUESTIONS, question="dept", n_perm=2),
                        [(200, permuted)])
    assert result.status == TaskStatus.COMPLETED, result.error
    assert calls[0][1].endswith("/v1/systemone/permute")
    assert calls[0][2]["question"] == "dept" and calls[0][2]["n_perm"] == 2 and calls[0][2]["request"]["questions"] == QUESTIONS
    assert result.result["argmax_stable"] is False and "changes with the order" in result.result["response"]
    wrong, calls = run(kev, task("kev/permute", state="x", questions=QUESTIONS, question="urgent"), [])
    assert wrong.status == TaskStatus.FAILED and "[TASK_PARAMETER_ERROR]" in wrong.error and not calls


@pytest.mark.parametrize("params, words", [
    ({"state": "", "questions": QUESTIONS}, "state"),
    ({"state": "x", "questions": {}}, "questions"),
    ({"state": "x", "questions": {"q": {"type": "maybe"}}}, "type must be"),
    ({"state": "x", "questions": {"q": {"type": "choice", "criteria": []}}}, "choice needs"),
    ({"state": "x", "questions": {"q": {"type": "score", "criteria": {"a": 1}}}}, "score needs"),
    ({"state": "x", "questions": {"q": {"type": "choice", "criteria": {str(i): None for i in range(256)}}}}, "choice needs"),
])
def test_a_wrong_request_fails_before_it_is_sent(kev, params, words):
    result, calls = run(kev, task("kev/decide", **params), [])
    assert result.status == TaskStatus.FAILED and result.error.startswith("[TASK_PARAMETER_ERROR]")
    assert words in result.error and calls == []


def test_the_key_is_sent_but_never_shown(monkeypatch, tmp_path):
    key_file = tmp_path / "kev_api_key"
    key_file.write_text("secret-kev-key\n")
    monkeypatch.delenv("KEV_API_KEY", raising=False)
    handler = KevHandler({"api_key_file": str(key_file)})
    result, calls = run(handler, task("kev/decide", state="x", questions=QUESTIONS), [(200, MODELS), (200, ANSWER)])
    assert all(c[3] == {"Authorization": "Bearer secret-kev-key"} for c in calls)
    assert "secret-kev-key" not in json.dumps(result.result)
    failed, _ = run(handler, task("kev/decide", state="x", questions=QUESTIONS),
                    [(500, "boom with secret-kev-key inside")])
    assert failed.status == TaskStatus.FAILED and "secret-kev-key" not in failed.error and "***" in failed.error
    monkeypatch.setenv("KEV_API_KEY", "from-env")                         # the environment first
    _, calls = run(handler, task("kev/models"), [(200, MODELS)])
    assert calls[0][3] == {"Authorization": "Bearer from-env"}


def retried(error: str) -> bool:
    service = StatelessRetryService.__new__(StatelessRetryService)
    service.non_retryable_errors = set()
    return service._is_retryable_error(Mock(error_type="TaskError", error_msg=error))


@pytest.mark.parametrize("reply, code, again", [
    ((422, '{"detail": "state has 70000 tokens, limit 65536"}'), "[TASK_PARAMETER_ERROR]", False),
    ((401, "unauthorized"), "[AUTHENTICATION_FAILED]", False),
    ((503, "busy"), "[PROVIDER_ERROR]", True),
    ((400, "bad"), "[PROVIDER_ERROR]", False),
    ((200, "<html>not json</html>"), "[PROVIDER_ERROR]", True),
    (asyncio.TimeoutError(), "[PROVIDER_TIMEOUT]", True),
])
def test_errors_are_retried_only_when_they_can_pass(kev, reply, code, again):
    kev._model = {"run": "r"}
    result, _ = run(kev, task("kev/decide", state="x", questions=QUESTIONS), [reply])
    assert result.status == TaskStatus.FAILED and result.error.startswith(code), result.error
    assert retried(result.error) is again


def test_an_unreachable_server_says_how_to_start_it(kev):
    import aiohttp
    result, _ = run(kev, task("kev/decide", state="x", questions=QUESTIONS), [aiohttp.ClientConnectionError()])
    assert result.error.startswith("[NETWORK_UNREACHABLE]") and "kev.serve" in result.error
    assert retried(result.error)


def test_models_asks_the_server_again(kev):
    kev._model = {"run": "old"}
    result, calls = run(kev, task("kev/models"), [(200, MODELS)])
    assert result.result["model"] == "jaredpalmer/kev-0.8b@v1.0" and len(calls) == 1


def test_max_concurrent_takes_an_endpoint_slot(kev):
    kev.max_concurrent = 1
    kev._model = {"run": "r"}
    taken = []
    real = kev.slots.slot

    def slot(key, limit, *a, **k):
        taken.append((key, limit))
        return real(key, limit, *a, **k)
    with patch.object(kev.slots, "slot", side_effect=slot):
        result, _ = run(kev, task("kev/decide", state="x", questions=QUESTIONS), [(200, ANSWER)])
    assert result.status == TaskStatus.COMPLETED and taken == [("http://127.0.0.1:8009", 1)]


def test_gz_kev_builds_kev_tasks():
    @gz.workflow
    def triage(note):
        verdict = gz.kev.decide(note, QUESTIONS, separate=True)
        gz.kev.permute(note, QUESTIONS, "dept", n_perm=4)
        return verdict

    definition, _ = triage._build("Two charges on my card.")
    tasks = {t["name"]: t for t in definition["tasks"]}
    kinds = sorted((t["type"], t["method"]) for t in tasks.values())
    assert kinds == [("kev", "kev/decide"), ("kev", "kev/permute")]
    decide = next(t for t in tasks.values() if t["method"] == "kev/decide")
    assert decide["params"]["questions"] == QUESTIONS and decide["params"]["separate"] is True


def test_kev_tasks_are_agents_with_the_answering_checkpoint():
    rule = agents.rules({})
    node = {"method": "kev/decide", "params": {"state": "x", "questions": QUESTIONS, "model": "kev-latest"}}
    assert agents.detect(node, "kev", rule) == {"by": "method", "via": "kev/decide"}
    fields = agents.list_fields(node, "kev", rule, {"model": "jaredpalmer/kev-0.8b@v1.0",
                                                     "usage": {"input_tokens": 9, "output_tokens": 4}})
    assert fields["model"] == "jaredpalmer/kev-0.8b@v1.0" and fields["tokens"] == {"in": 9, "out": 4}
    prompt = agents._kev_prompt("Two charges on my card.", QUESTIONS)
    assert prompt.startswith("Two charges on my card.") and "[dept] (choice) Which team?" in prompt
    assert "    - billing: charges" in prompt and "    - shipping" in prompt and "    2. angry" in prompt
