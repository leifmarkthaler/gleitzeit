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
from conftest import REDIS_URL, TEST_DB, open_run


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
    w.redis = aioredis.from_url(REDIS_URL, db=TEST_DB)                  # a running `serve` uses database 0
    await w.redis.flushdb()
    await open_run(w.redis, "wf-json")                                  # its run (core/run_guard.py)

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


# ---------------------------------------------------------------- repairing almost-valid JSON (type: json)

@pytest.mark.parametrize("text,expected,changes", [
    ('{"approved": true}', {"approved": True}, []),
    ('Hier:\n```json\n{"a": 1}\n```', {"a": 1}, []),                         # found, nothing changed
    ('{"approved": false, "fixes": ["a", "b",],}', {"approved": False, "fixes": ["a", "b"]},
     ["trailing comma removed (line 1)"]),
    ("{'approved': False, 'fixes': ['a']}", {"approved": False, "fixes": ["a"]},
     ["single quotes -> double quotes (line 1)", "False -> false (line 1)"]),
    ('{\n  "approved": true // looks good\n}', {"approved": True}, ["comment removed (line 2)"]),
    ('{\n  "approved": true, # yes\n  /* block */ "fixes": []\n}', {"approved": True, "fixes": []},
     ["comment removed (lines 2, 3)"]),
    ('{approved: true, fixes: []}', {"approved": True, "fixes": []}, ["quotes added around a key (line 1)"]),
    ('{"approved": True, "fixes": None}', {"approved": True, "fixes": None},
     ["True -> true (line 1)", "None -> null (line 1)"]),
    ('{"fixes": ["Satz "Fadenzug" präzisieren"]}', {"fixes": ['Satz "Fadenzug" präzisieren']},
     ["quote inside a text escaped (line 1)"]),
    ('{"fixes": ["Zeile eins\nZeile zwei"]}', {"fixes": ["Zeile eins\nZeile zwei"]},
     ["line break inside a text escaped (line 1)"]),
    ("{'text': 'don\\'t'}", {"text": "don't"}, ["single quotes -> double quotes (line 1)"]),
    ('Hier:\n```json\n{\n "a": [1, 2,],\n}\n```', {"a": [1, 2]}, ["trailing comma removed (lines 4, 5)"]),
    ('Bausteine auf [Höhe]:\n{"a": 1,}', {"a": 1}, ["trailing comma removed (line 2)"]),
    ('[1, 2, 3,]', [1, 2, 3], ["trailing comma removed (line 1)"]),
])
def test_the_notation_is_repaired_and_the_changes_named(text, expected, changes):
    assert json_answer.repair(text) == (expected, changes)


@pytest.mark.parametrize("text,reason", [
    ('{"approved": false, "fixes": ["Fadenzug präzisieren", "Belastung erg', "truncated"),
    ('{"approved": false, "fixes": ["a",', "truncated"),
    ('{"a": 1 /* never closed', "truncated"),
    ("Die Bausteine sind gut, freigegeben.", "no JSON in the answer"),
    ("", "no JSON in the answer"),
    ('{"approved": yes}', "'yes' is not JSON"),
    ('{"fixes": ["Er sagte "ja", dann"]}', "is not JSON"),                    # unclear where the text ends
    ('Entwurf: {"approved": false}\nFinal: {"approved": true,}', "which one is meant is unclear"),
    ('{"a": 1}\n{"b": 2,}', "which one is meant is unclear"),
    ('```json\n{"a": 1,}\n```\n```json\n{"a": 2,}\n```', "2 fenced blocks"),
    ('[[[[[1}}}}}', "closes nothing it opened"),                            # more brackets wrong than a slip
])
def test_what_would_have_to_be_made_up_is_refused(text, reason):
    with pytest.raises(json_answer.RepairError, match=reason):
        json_answer.repair(text)


def test_a_valid_and_a_broken_object_are_unclear_for_extract_too():
    """It was: the valid one (the draft) was taken, silently."""
    with pytest.raises(json_answer.Unclear):
        json_answer.extract('Entwurf: {"approved": false}\nFinal: {"approved": true,}')


async def test_the_json_task():
    from gleitzeit.handlers.json_handler import JsonHandler
    handler = JsonHandler({})

    async def run(text):
        return await handler.execute(Task(id="t", name="repair_json", protocol="json/v1",
                                          method="json/repair", params={"text": text}))
    done = await run("{'approved': True,}")
    assert done.status == TaskStatus.COMPLETED
    assert done.result == {"json": {"approved": True}, "repaired": True,
                           "changes": ["single quotes -> double quotes (line 1)", "True -> true (line 1)",
                                       "trailing comma removed (line 1)"]}
    assert (await run('{"a": 1}')).result == {"json": {"a": 1}, "repaired": False, "changes": []}
    assert (await run({"a": 1})).result == {"json": {"a": 1}, "repaired": False, "changes": []}  # data already
    refused = await run('{"approved": false, "fixes": ["a",')
    assert refused.status == TaskStatus.FAILED
    assert refused.error.startswith("[TASK_RESULT_INVALID] cannot repair: the answer ends inside the JSON")


def test_the_json_task_is_checked_at_submit(loader):
    assert loader.validate_workflow(loaded({"type": "json", "method": "json/repair", "params": {"text": "x"}})) == []
    errors = loader.validate_workflow(loaded({"type": "json", "method": "json/repair", "params": {}}))
    assert any("missing required parameter 'text'" in e for e in errors), errors
    errors = loader.validate_workflow(loaded({"type": "json", "method": "json/repair",
                                              "params": {"text": "x", "mode": "strict"}}))
    assert any("unknown parameter 'mode'" in e for e in errors), errors


def test_repair_json_in_python():
    import gleitzeit as gz

    @gz.workflow
    def wf():
        answer = gz.shell("echo", "{'a': 1,}", name="answer")
        return gz.repair_json(answer.stdout)
    definition, _ = wf._build()
    repair = definition["tasks"][-1]
    assert (repair["type"], repair["method"], repair["name"]) == ("json", "json/repair", "repair_json")
    assert repair["params"] == {"text": "${answer.stdout}"}


@pytest.mark.api
async def test_a_repair_is_a_step_of_the_run():
    from test_e2e import run
    status, tasks = await run([
        {"name": "answer", "type": "shell", "params": {"command": "echo", "args": ["{'approved': True, 'fixes': [],}"]}},
        {"name": "fixed", "type": "json", "method": "json/repair", "depends_on": ["answer"],
         "params": {"text": "${answer.stdout}"}},
    ])
    assert status == "completed"
    assert tasks["fixed"]["result"]["json"] == {"approved": True, "fixes": []}
    assert tasks["fixed"]["result"]["repaired"] is True


@pytest.mark.api
async def test_a_truncated_answer_fails_the_repair_and_is_not_retried():
    from test_e2e import run
    status, tasks = await run([
        {"name": "answer", "type": "shell", "params": {"command": "echo", "args": ['{"fixes": ["a",']}},
        {"name": "fixed", "type": "json", "method": "json/repair", "depends_on": ["answer"],
         "params": {"text": "${answer.stdout}"}, "retry": {"max_attempts": 3, "delay": 1}},
    ])
    assert status == "failed"
    assert "truncated" in tasks["fixed"]["error"]
    assert int(tasks["fixed"]["attempts"]) == 1                                # retry: does not apply


# ---------------------------------------------------------------- checking JSON against a schema (json/validate)

VERDICT_SCHEMA = {
    "type": "object", "required": ["approved"],
    "properties": {"approved": {"type": "boolean"},
                   "fixes": {"type": "array", "items": {"type": "string", "minLength": 1}, "maxItems": 2}},
}


@pytest.mark.parametrize("data,errors", [
    ({"approved": True}, []),
    ({"approved": False, "fixes": ["a"]}, []),
    ({}, ["the answer: missing approved"]),
    ({"approved": "yes"}, ["approved: should be true or false, is a text"]),
    ({"approved": False, "fixes": ["a", "b", "c"]}, ["fixes: at most 2 items, has 3"]),
    ({"approved": False, "fixes": ["a", ""]}, ["fixes.1: at least 1 character, has 0"]),
    ("a text", ["the answer: should be an object, is a text"]),
])
def test_validate_says_what_is_wrong_and_where(data, errors):
    assert json_answer.validate(data, VERDICT_SCHEMA) == errors


def test_a_pydantic_schema_works_refs_and_optional_fields_included():
    from typing import Optional
    from pydantic import BaseModel, Field

    class Name(BaseModel):
        kurz: str
        en: Optional[str] = None

    class Phrases(BaseModel):
        name: Name                                                  # -> $defs / $ref
        verlauf: list[str] = Field(min_length=2, max_length=3)

    schema = Phrases.model_json_schema()
    assert json_answer.validate_problems({"schema": schema}) == []
    assert json_answer.validate({"name": {"kurz": "ACDF", "en": None}, "verlauf": ["a", "b"]}, schema) == []
    assert json_answer.validate({"name": {}, "verlauf": ["a"]}, schema) == [
        "name: missing kurz", "verlauf: at least 2 items, has 1"]


@pytest.mark.parametrize("params,expected", [
    ({"data": {}, "schema": {"type": "objekt"}}, "schema is not a valid JSON Schema"),
    ({"data": {}, "schema": "object"}, "schema must be a JSON Schema"),
    ({"data": {}, "schema": {"type": "object"}, "on_invalid": "skip"}, "on_invalid must be fail or keep"),
    ({"data": {}}, "missing required parameter 'schema'"),
])
def test_wrong_validate_tasks_are_refused_at_submit(loader, params, expected):
    errors = loader.validate_workflow(loaded({"type": "json", "method": "json/validate", "params": params}))
    assert any(expected in e for e in errors), errors


def test_a_schema_given_by_reference_is_checked_when_the_task_runs(loader):
    assert loader.validate_workflow(loaded({"type": "json", "method": "json/validate",
                                            "params": {"data": {}, "schema": "${schema.json}"}})) == []


async def test_the_validate_task():
    from gleitzeit.handlers.json_handler import JsonHandler
    handler = JsonHandler({})

    async def run(**params):
        return await handler.execute(Task(id="t", name="checked", protocol="json/v1",
                                          method="json/validate", params=params))
    ok = await run(data={"approved": True}, schema=VERDICT_SCHEMA)
    assert ok.status == TaskStatus.COMPLETED and ok.result == {"valid": True, "json": {"approved": True}, "errors": []}
    failed = await run(data={"approved": "yes"}, schema=VERDICT_SCHEMA)
    assert failed.status == TaskStatus.FAILED
    assert failed.error == "[TASK_RESULT_INVALID] not valid: approved: should be true or false, is a text"
    kept = await run(data={"approved": "yes"}, schema=VERDICT_SCHEMA, on_invalid="keep")
    assert kept.status == TaskStatus.COMPLETED and kept.result["valid"] is False
    assert kept.result["errors"] == ["approved: should be true or false, is a text"]
    late = await run(data={}, schema={"type": "objekt"})                         # resolved from a reference
    assert late.status == TaskStatus.FAILED and late.error.startswith("[INVALID_PARAMS] schema is not a valid")


def test_validate_json_in_python_takes_a_pydantic_class():
    import gleitzeit as gz
    from pydantic import BaseModel

    class Verdict(BaseModel):
        approved: bool

    @gz.workflow
    def wf():
        answer = gz.shell("echo", '{"approved": true}', extract="json", name="answer")
        return gz.validate_json(answer.json, Verdict, on_invalid="keep")
    definition, _ = wf._build()
    task = definition["tasks"][-1]
    assert (task["type"], task["method"]) == ("json", "json/validate")
    assert task["params"]["data"] == "${answer.json}" and task["params"]["on_invalid"] == "keep"
    assert task["params"]["schema"]["required"] == ["approved"]
    with pytest.raises(gz.DefinitionError, match="schema must be a JSON Schema"):
        @gz.workflow
        def bad():
            return gz.validate_json({"a": 1}, "object")
        bad._build()


@pytest.mark.api
async def test_answer_repair_validate_as_steps_of_a_run():
    """The chain for YAML: a model's almost-JSON answer, repaired, checked."""
    from test_e2e import run
    status, tasks = await run([
        {"name": "answer", "type": "shell", "params": {"command": "echo", "args": ["{'approved': False, 'fixes': ['a', '',],}"]}},
        {"name": "fixed", "type": "json", "method": "json/repair", "depends_on": ["answer"],
         "params": {"text": "${answer.stdout}"}},
        {"name": "checked", "type": "json", "method": "json/validate", "depends_on": ["fixed"],
         "params": {"data": "${fixed.json}", "schema": VERDICT_SCHEMA, "on_invalid": "keep"}},
    ])
    assert status == "completed"
    assert tasks["checked"]["result"] == {"valid": False, "json": {"approved": False, "fixes": ["a", ""]},
                                          "errors": ["fixes.1: at least 1 character, has 0"]}


@pytest.mark.api
async def test_an_invalid_answer_fails_the_validate_task():
    from test_e2e import run
    status, tasks = await run([
        {"name": "answer", "type": "shell", "params": {"command": "echo", "args": ['{"approved": "yes"}'],
                                                        "extract": "json"}},
        {"name": "checked", "type": "json", "method": "json/validate", "depends_on": ["answer"],
         "params": {"data": "${answer.json}", "schema": VERDICT_SCHEMA}},
    ])
    assert status == "failed"
    assert tasks["checked"]["error"] == "[TASK_RESULT_INVALID] not valid: approved: should be true or false, is a text"
    assert int(tasks["checked"]["attempts"]) == 1



@pytest.mark.parametrize("text,value,change", [
    # a small model closing the last list of a long answer with '}' (TrialGPT matching, qwen3.5:4b)
    ('{\n  "0": ["reason", [3], "not enough information"],\n  "1": ["reason", [], "not excluded"\n  }\n}',
     {"0": ["reason", [3], "not enough information"], "1": ["reason", [], "not excluded"]}, "'}' -> ']'"),
    ('{"a": [1, 2}', {"a": [1, 2]}, "']' added before '}'"),                    # a ']' missing
    ('[{"a": 1], 2]', [{"a": 1}, 2], "']' -> '}'"),
])
def test_a_closing_bracket_that_does_not_match_is_repaired_when_only_one_reading_works(text, value, change):
    """Read both ways - a wrong bracket, or a missing one before it; repaired only if exactly
    one reading gives valid JSON (or both the same value)."""
    repaired, changes = json_answer.repair(text)
    assert repaired == value
    assert any(change in c for c in changes), changes
