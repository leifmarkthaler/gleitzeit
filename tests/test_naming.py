"""A task has one name (core/naming.py)."""

import asyncio
import warnings

import pytest

from gleitzeit.api.routes.workflows import _check_workflow


def check(*tasks):
    _, errors, warns = asyncio.run(_check_workflow({"name": "n", "tasks": list(tasks)}))
    return errors, warns


def py(**fields):
    return {"type": "python", "params": {"code": "result = 1"}, **fields}


def test_name_is_the_identifier():
    errors, warns = check(py(name="a"), py(name="b", depends_on=["a"]))
    assert not errors and not warns


def test_id_still_works_with_a_warning():
    errors, warns = check(py(id="a"), py(name="b", depends_on=["a"]))
    assert not errors and any("write name: instead of id:" in w for w in warns)


def test_one_task_two_names_is_an_error():
    errors, _ = check(py(id="fetch", name="Fetch Data"))
    assert any("a task has one name" in e for e in errors)


@pytest.mark.parametrize("bad", ["Fetch Data", "a.b", "x[1]", "${x}"])
def test_names_are_usable_in_references(bad):
    errors, _ = check(py(name=bad))
    assert any("may contain letters, digits" in e for e in errors), errors


def test_a_task_needs_a_name():
    errors, _ = check(py(name="a"), py())
    assert any("Task 2 needs a name" in e for e in errors)


def test_python_api_id_is_the_old_spelling():
    import gleitzeit
    from gleitzeit.builder import shell

    @gleitzeit.workflow
    def wf():
        shell("echo", "hi", name="greet")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            shell("echo", "old", id="old_style")
        assert any("name= instead of id=" in str(w.message) for w in caught)

    names = [t["name"] for t in wf.to_dict()["tasks"]]
    assert names == ["greet", "old_style"]
