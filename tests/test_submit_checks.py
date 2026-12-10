"""What validation refuses at submit (no Redis, no server): fields that are
not part of a definition, duplicate names, retry settings, a validation's
on_failure. Each used to be ignored - silently changing what ran."""

import asyncio

import pytest

from gleitzeit.api.routes.workflows import _check_workflow


def errors(workflow):
    return asyncio.run(_check_workflow(workflow))[1]


def py(name, **extra):
    return {"name": name, "type": "python", "params": {"code": "result = 1"}, **extra}


def test_unknown_fields_are_errors_with_a_suggestion():
    found = errors({"name": "w", "tasks": [py("a"), py("b", depend_on=["a"])]})
    assert found == ["Task b: 'depend_on' is not a field - did you mean depends_on?"]
    assert any("'timeot' is not a field" in e for e in errors({"name": "w", "timeot": 3, "tasks": [py("a")]}))


def test_a_name_twice_and_a_workflow_without_a_name_are_errors():
    assert any("'a' is used twice" in e for e in errors({"name": "w", "tasks": [py("a"), py("a")]}))
    assert "The workflow needs a name (name: ...)" in errors({"tasks": [py("a")]})


@pytest.mark.parametrize("retry,message", [
    ({"max_atempts": 2}, "did you mean max_attempts"),
    ({"backoff": "exp"}, "backoff must be exponential, linear or fixed"),
    ({"max_attempts": 0}, "max_attempts must be a whole number >= 1"),
    (3, "retry must be a mapping"),
    ({"delay": "ten"}, "delay must be a number of seconds >= 0"),
    ({"max_delay": -5}, "max_delay must be a number of seconds >= 0"),
    ({"multiplier": 0}, "multiplier must be a number > 0"),
    ({"jitter": "yes"}, "jitter must be true or false"),
    ({"max_retries": 2.5}, "max_retries must be a whole number >= 0"),
    ({"max_attempts": 3, "max_retries": 5}, "max_attempts and max_retries say the same"),
    ({"delay": 1, "base_delay": 2}, "delay and base_delay say the same"),
])
def test_retry_settings_are_checked(retry, message):
    assert any(message in e for e in errors({"name": "w", "tasks": [py("a", retry=retry)]}))


def validation(on_failure):
    return {"name": "v", "tasks": [
        {"name": "check", "type": "validation",
         "params": {"conditions": [{"name": "c", "expression": "1 > 0"}], "context": {}, "on_failure": on_failure}},
        py("after", depends_on=["check"])]}


@pytest.mark.parametrize("value", ["skip", "block", "fail", "continue", "${settings.on_failure}"])
def test_on_failure_values(value):
    assert not [e for e in errors(validation(value)) if "on_failure" in e]


def test_a_misspelt_on_failure_is_an_error():
    """`skp` let the dependents run (like continue) instead of skipping them."""
    assert errors(validation("skp")) == [
        "Task check: on_failure must be one of skip, block, fail, continue, not 'skp' - did you mean skip?"]
    assert "did you mean" not in errors(validation("stop"))[0]


def test_a_name_with_a_trailing_newline_is_refused():
    """`$` matches before a final newline - "build\\n" passed as a valid name
    (found by the Claude Code review example)."""
    assert any("a name may contain" in e for e in errors({"name": "w", "tasks": [py("build\n")]}))


def test_good_retry_settings_and_the_stored_form_pass():
    """What the docs show, and the form the loader stores (a replay submits it again)."""
    from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
    good = {"max_attempts": 5, "backoff": "exponential", "delay": 0.5, "max_delay": 60, "multiplier": 3, "jitter": False}
    stored = WorkflowLoaderWorkerV2._create_retry_config(None, good)
    for retry in (good, stored, {"max_retries": 0}, {"delay": 0}):
        assert errors({"name": "w", "tasks": [py("a", retry=retry)]}) == [], retry


async def test_data_is_never_spliced_into_code():
    """Audit 0.5.6, S6: `${fetch.body}` in `code` made a fetched page Python
    source. A reference to a task's data (or a map item, a loop's previous
    result) in a code-like parameter is refused - it goes through `inputs`,
    `args` or the validation's `context`. Gleitzeit's own values
    (`${item_index}`, `${iteration}`, `${workflow.id}`) and text that names no
    task (a shell's `${HOME}`) stay."""
    from gleitzeit.workers.base import WorkerConfig
    from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
    worker = WorkflowLoaderWorkerV2(WorkerConfig(worker_type="l", worker_id="s6", consumer_group="g"))

    async def errors(*tasks):
        loaded = await worker.transform_workflow({"name": "s6", "tasks": [
            {"name": "fetch", "type": "python", "params": {"code": "result = {'body': 'x'}"}}, *tasks]}, "workflow-s6")
        return [e for e in worker.validate_workflow(loaded) if "part of the code" in e]

    def task(**params):
        return {"name": "t", "type": params.pop("type", "python"), "depends_on": ["fetch"], **params}
    refused = [
        task(params={"code": "result = ${fetch.body}"}),
        task(method="python/eval", params={"expression": "1 + ${fetch}"}),
        task(type="shell", params={"command": "${fetch.body}"}),
        task(type="shell", params={"command": ["${fetch}", "x"]}),
        task(type="validation", params={"context": {}, "conditions": ["${fetch.body} == 1"]}),
    ]
    for t in refused:
        assert await errors(t), t
    allowed = [
        task(params={"code": "result = inputs['b']", "inputs": {"b": "${fetch.body}"}}),
        task(type="shell", params={"command": "echo", "args": ["${fetch.body}"]}),
        task(params={"code": "result = '${HOME} ${workflow.id}'"}),
        task(type="validation", params={"context": "${fetch}", "conditions": ["body == 'x'"]}),
    ]
    for t in allowed:
        assert not await errors(t), t
