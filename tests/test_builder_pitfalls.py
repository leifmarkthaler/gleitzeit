"""
Builder pitfalls B1 and B2 (M9-8, M9-9), found writing the pedtriage pilot
workflow with the 0.5.8 builder.

B1: gz.validate_json took only a literal schema (a dict or a pydantic class); a
schema produced by a task - loaded from a protocol file - raised
DefinitionError, so users fell back to gz.custom("json", method="json/validate").

B2: gz.custom(..., timeout=) is the task's own time limit (at most 3600 s); on
signal/wait it is easily taken for the wait's timeout, and a value above the
limit went into the definition unchecked. Now: a DefinitionError naming the
limit, for signal/wait pointing to gz.approval(timeout=).
"""

import json

import pytest

import gleitzeit as gz
from gleitzeit.builder import DefinitionError


def _tasks(workflow):
    return {t["name"]: t for t in workflow.to_dict()["tasks"]}


# ---------------------------------------------------------------- B1

def test_validate_json_takes_a_schema_from_a_task():
    @gz.workflow
    def checked():
        loaded = gz.custom("file", method="file/load", name="schema_file", path="/protocol/schema.json")
        schema = gz.repair_json(loaded.content, name="schema")
        return gz.validate_json({"a": 1}, schema.json, on_invalid="keep", name="check")

    tasks = _tasks(checked)
    assert tasks["check"]["params"]["schema"] == "${schema.json}"
    assert "schema" in tasks["check"]["depends_on"]
    assert tasks["check"]["method"] == "json/validate"


def test_a_literal_schema_is_unchanged():
    @gz.workflow
    def literal():
        return gz.validate_json({"a": 1}, {"type": "object"}, name="check")

    assert _tasks(literal)["check"]["params"]["schema"] == {"type": "object"}


def test_anything_else_is_still_refused():
    @gz.workflow
    def wrong():
        return gz.validate_json({"a": 1}, "not a schema")

    with pytest.raises(DefinitionError, match="task's result"):
        wrong.to_dict()


@pytest.mark.api
def test_a_schema_loaded_from_a_file_validates_at_run_time(tmp_path):
    from conftest import API_URL
    path = tmp_path / "schema.json"
    path.write_text(json.dumps({"type": "object", "required": ["a"],
                                "properties": {"a": {"type": "integer"}}}))

    @gz.workflow
    def screened():
        loaded = gz.custom("file", method="file/load", name="schema_file", path=str(path))
        schema = gz.repair_json(loaded.content, name="schema")
        good = gz.validate_json({"a": 1}, schema.json, on_invalid="keep", name="good")
        bad = gz.validate_json({"a": "one"}, schema.json, on_invalid="keep", name="bad")
        return gz.validate_json({"good": good.valid, "bad": bad.valid}, {"type": "object"}, name="both")

    run = screened.run(api_url=API_URL, timeout=120)
    assert run.ok, run.errors
    assert run["good"]["valid"] is True
    assert run["bad"]["valid"] is False and run["bad"]["errors"]


# ---------------------------------------------------------------- B2

def test_the_task_time_limit_is_accepted():
    @gz.workflow
    def at_limit():
        return gz.custom("timer", method="timer/sleep", duration=1, timeout=3600, name="t")

    assert _tasks(at_limit)["t"]["timeout"] == 3600


def test_above_the_limit_is_refused_naming_it():
    @gz.workflow
    def above():
        return gz.custom("timer", method="timer/sleep", duration=1, timeout=3601, name="t")

    with pytest.raises(DefinitionError, match="at most 3600 s") as raised:
        above.to_dict()
    assert "gz.approval" not in str(raised.value)


def test_a_long_wait_on_signal_wait_points_to_approval():
    @gz.workflow
    def wait():
        return gz.custom("signal", method="signal/wait", signal_name="go", timeout=2592000, name="w")

    with pytest.raises(DefinitionError) as raised:
        wait.to_dict()
    text = str(raised.value)
    assert "at most 3600 s" in text and "gz.approval(signal, timeout=...)" in text


def test_approval_puts_a_long_wait_on_the_wait_parameter():
    @gz.workflow
    def person():
        return gz.approval("go", timeout=2592000, name="w")

    task = _tasks(person)["w"]
    assert task["method"] == "signal/wait"
    assert task["params"]["timeout"] == 2592000
    assert "timeout" not in task                # not the task's own limit
