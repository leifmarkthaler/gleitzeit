"""JSON answers checked on the server (core/json_answer.py): `extract: json`
finds the JSON in a model's (or program's) text answer; `invalid_json` says
whether an answer without valid JSON fails the task or is asked for again -
each attempt recorded with its raw answer."""


import pytest
import redis.asyncio as aioredis

from gleitzeit.core import json_answer
from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.core.task_record import get_attempts, start_attempt
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
from conftest import REDIS_URL


# ---------------------------------------------------------------- finding the JSON

@pytest.mark.parametrize("text,expected", [
    ('{"a": 1}', {"a": 1}),
    ('  [1, 2]\n', [1, 2]),
    ('```json\n{"a": 1}\n```', {"a": 1}),
    ('```\n{"a": 1}\n```', {"a": 1}),
    ('Here you go:\n```json\n{"a": [1, 2]}\n```\nAnything else?', {"a": [1, 2]}),
    ('Sure! {"approved": true, "fixes": []} - done.', {"approved": True, "fixes": []}),
    ('a [note] first, then {"a": 1}', {"a": 1}),           # a bracket that is not JSON is skipped
    ('"just a string"', "just a string"),
    ('42', 42),
])
def test_the_json_is_found(text, expected):
    assert json_answer.extract(text) == expected


@pytest.mark.parametrize("text", ["", "   ", "no json here", '{"a": 1', "{'a': 1}", "```json\n{a: 1}\n```"])
def test_no_valid_json_is_an_error_with_a_reason(text):
    with pytest.raises(ValueError) as e:
        json_answer.extract(text)
    assert str(e.value)


@pytest.mark.parametrize("text", [
    '{approved: true, fixes: []}',                      # unquoted keys: the [] inside is not the answer
    '{"approved": true, "fixes": ["a" "b"], "x": {"y": 1}}',
    'Ergebnis: {"fixes": [1, 2], approved}',
])
def test_a_fragment_of_a_broken_object_is_not_taken_for_the_answer(text):
    """It was: the search found `[]` inside the broken object and returned it -
    wrong data, no error."""
    with pytest.raises(ValueError, match="no valid JSON"):
        json_answer.extract(text)


@pytest.mark.parametrize("text", [
    'Entwurf: {"approved": false}\nFinal: {"approved": true}',
    '```json\n{"a": 1}\n```\nOr:\n```json\n{"a": 2}\n```',
])
def test_several_json_values_are_unclear(text):
    with pytest.raises(ValueError, match="2 JSON values in the answer"):
        json_answer.extract(text)


def test_the_text_answer_per_method():
    assert json_answer.text_of("ollama/generate", {"response": "x"}) == "x"
    assert json_answer.text_of("openai/chat", {"response": "x", "message": {}}) == "x"
    assert json_answer.text_of("shell/exec", {"stdout": "x", "stderr": "", "exit_code": 0}) == "x"
    with pytest.raises(ValueError, match="no text"):
        json_answer.text_of("ollama/chat", {"response": None})


# ---------------------------------------------------------------- the policy

def test_retries():
    assert json_answer.retries({"prompt": "x"}) is None                       # no JSON asked for
    assert json_answer.retries({"extract": "json"}) == 0                       # default: fail
    assert json_answer.retries({"extract": "json", "invalid_json": "fail"}) == 0
    assert json_answer.retries({"extract": "json", "invalid_json": {"retry": 3}}) == 3


def test_asking_again_notes_why():
    note = json_answer.retry_params({"prompt": "Write JSON."}, "no valid JSON")["prompt"]
    assert note.startswith("Write JSON.") and "not valid JSON (no valid JSON)" in note
    messages = json_answer.retry_params({"messages": [{"role": "user", "content": "x"}]}, "e")["messages"]
    assert len(messages) == 2 and messages[-1]["role"] == "user" and "not valid JSON" in messages[-1]["content"]
    shell = {"command": "claude", "args": ["-p", "x"]}
    assert json_answer.retry_params(shell, "e") == shell                      # a program runs again as it is


# ---------------------------------------------------------------- the loader checks the settings

@pytest.fixture
def loader():
    return WorkflowLoaderWorkerV2(WorkerConfig(worker_type="workflow_loader", worker_id="t", consumer_group="g"))


def loaded(task):
    return {"name": "w", "tasks": [{"id": "t1", "key": "t1", **task}]}


@pytest.mark.parametrize("task", [
    {"type": "ollama", "params": {"model": "m", "prompt": "p", "extract": "json"}},
    {"type": "ollama", "params": {"model": "m", "prompt": "p", "extract": "json", "invalid_json": "fail"}},
    {"type": "ollama", "params": {"model": "m", "prompt": "p", "extract": "json", "invalid_json": {"retry": 2}}},
    {"type": "openai", "params": {"model": "m", "prompt": "p", "extract": "json", "invalid_json": {"retry": 1}}},
    {"type": "shell", "params": {"command": "claude", "args": ["-p", "x"], "extract": "json"}},
])
def test_valid_settings_pass(loader, task):
    assert loader.validate_workflow(loaded(task)) == []


@pytest.mark.parametrize("params,expected", [
    ({"extract": "yaml"}, "extract must be json"),
    ({"extract": "json", "invalid_json": "retry"}, "invalid_json must be fail or {retry: n}"),
    ({"extract": "json", "invalid_json": {"retry": 0}}, "invalid_json must be fail"),
    ({"extract": "json", "invalid_json": {"retry": 11}}, "n from 1 to 10"),
    ({"extract": "json", "invalid_json": {"retries": 2}}, "invalid_json must be fail"),
    ({"invalid_json": "fail"}, "invalid_json needs extract: json"),
])
def test_wrong_settings_are_refused(loader, params, expected):
    errors = loader.validate_workflow(loaded({"type": "ollama", "params": {"model": "m", "prompt": "p", **params}}))
    assert any(expected in e for e in errors), errors


def test_only_for_tasks_that_answer_with_text(loader):
    errors = loader.validate_workflow(loaded({"type": "python", "params": {"code": "result = 1", "extract": "json"}}))
    assert any("for tasks that answer with text" in e for e in errors), errors
    assert not any("unknown parameter 'extract'" in e for e in errors)         # one message, not two


# ---------------------------------------------------------------- the worker asks again, records every attempt

class Answers:
    """A handler that answers with the given texts, one per call."""

    def __init__(self, *texts):
        self.texts, self.prompts = list(texts), []

    async def execute(self, task):
        self.prompts.append(task.params.get("prompt"))
        assert "extract" not in task.params and "invalid_json" not in task.params   # not the handler's business
        from gleitzeit.core.models import TaskResult
        return TaskResult(task_id=task.id, status=TaskStatus.COMPLETED,
                          result={"response": self.texts.pop(0), "model": "m"})

    def create_result(self, task, status, result=None, error=None, **kwargs):
        from gleitzeit.core.models import TaskResult
        return TaskResult(task_id=task.id, status=status, result=result, error=error, **kwargs)


@pytest.fixture
async def worker():
    from gleitzeit.workers.task_execution_worker import TaskExecutionWorker
    w = TaskExecutionWorker(WorkerConfig(worker_type="task_execution", worker_id="json-test",
                                         consumer_group="json-test", redis_url=REDIS_URL))
    w.redis = aioredis.from_url(REDIS_URL, db=15)                  # a running `serve` uses database 0
    await w.redis.flushdb()

    async def quiet(*args, **kwargs):
        return None
    w.log_worker_warning = quiet
    yield w
    await w.redis.flushdb()
    await w.redis.aclose()


async def _run(worker, handler, invalid_json):
    task = Task(id="t1", name="write", protocol="ollama/v1", method="ollama/generate",
                params={"model": "m", "prompt": "Write JSON.", "extract": "json",
                        **({"invalid_json": invalid_json} if invalid_json else {})})
    await start_attempt(worker.redis, "wf-json", "t1", "json-test", "exec-1")
    result = await worker._execute_checked(handler, task, "t1", "wf-json", "exec-1")
    return result, await get_attempts(worker.redis, "wf-json", "t1")


@pytest.mark.redis
async def test_valid_json_is_added_to_the_result(worker):
    result, attempts = await _run(worker, Answers('Here:\n```json\n{"approved": true}\n```'), None)
    assert result.status == TaskStatus.COMPLETED
    assert result.result == {"response": 'Here:\n```json\n{"approved": true}\n```', "model": "m",
                             "json": {"approved": True}}
    assert len(attempts) == 1


@pytest.mark.redis
async def test_without_retry_the_task_fails_at_once(worker):
    handler = Answers("I think the phrases are fine.")
    result, attempts = await _run(worker, handler, "fail")
    assert result.status == TaskStatus.FAILED and len(handler.prompts) == 1
    assert result.error.startswith("[TASK_RESULT_INVALID] no valid JSON after 1 attempt:")
    assert attempts[-1]["status"] == "failed" and attempts[-1]["answer"] == "I think the phrases are fine."


@pytest.mark.redis
async def test_retry_asks_again_and_records_every_answer(worker):
    handler = Answers("not json", '{"a": 1', '{"a": 1}')
    result, attempts = await _run(worker, handler, {"retry": 2})
    assert result.status == TaskStatus.COMPLETED and result.result["json"] == {"a": 1}
    assert [a["status"] for a in attempts] == ["invalid_json", "invalid_json", "running"]   # the last: completed later
    assert [a.get("answer") for a in attempts[:2]] == ["not json", '{"a": 1']
    assert handler.prompts[0] == "Write JSON."
    assert all(p.count("not valid JSON") == 1 for p in handler.prompts[1:])   # one note, not one per round


@pytest.mark.redis
async def test_retries_run_out(worker):
    handler = Answers("no", "still no")
    result, attempts = await _run(worker, handler, {"retry": 1})
    assert result.status == TaskStatus.FAILED and "no valid JSON after 2 attempts" in result.error
    assert [a["status"] for a in attempts] == ["invalid_json", "failed"]


def test_an_invalid_answer_is_not_retried_by_the_tasks_own_retry():
    """`retry` is for the infrastructure; the answer was asked for again already."""
    from gleitzeit.core.stateless_retry_service import RetryContext, StatelessRetryService
    service = StatelessRetryService.__new__(StatelessRetryService)
    service.non_retryable_errors = set()
    context = RetryContext.__new__(RetryContext)
    context.error_type, context.error_msg = "Exception", "[TASK_RESULT_INVALID] no valid JSON after 3 attempts: x"
    assert service._is_retryable_error(context) is False
