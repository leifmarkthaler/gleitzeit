"""Data is never a placeholder: a `${...}` inside a value - a map item, a
loop's start, a task's result (a document that mentions `${workflow.id}`, a
model's answer) - is passed on as text, not resolved. It used to be resolved:
a map over documents failed ("Cannot resolve ${workflow.x}"), and text such as
`${some_task}` in a model's answer could pull another task's result in."""

import pytest

from gleitzeit.core import scopes
from conftest import API_URL  # noqa: F401  (server URL for the e2e tests)
from test_e2e import py, run

SECRET = "the-secret-result"
TRICKY = ["${workflow.id}", "${secret}", "${secret.x}", "$${kept}", "plain"]


def produces(name, value, **extra):
    """A Python task whose result is `value` - its code spells `$` as \\x24, so
    the code itself holds no placeholder (the author's text would resolve)."""
    return py(name, "result = " + repr(value).replace("$", "\\x24"), **extra)


# ---------------------------------------------------------------- unit (no server)

def test_rewrite_escapes_what_it_puts_in():
    params = {"text": "Item: ${item}", "whole": "${item}", "field": "${item.t}"}
    out = scopes.rewrite(params, values={"item": {"t": "${secret}"}}, fields=["item"])
    assert out == {"text": 'Item: {"t": "$${secret}"}', "whole": {"t": "$${secret}"}, "field": "$${secret}"}
    # the author's own placeholders are not touched
    assert scopes.rewrite({"a": "${other} ${item}"}, values={"item": "x"}) == {"a": "${other} x"}


def test_raw_values_are_put_in_as_written():
    """The author's literal map list / loop start: its own references still resolve."""
    out = scopes.rewrite({"a": "${item}", "b": "x ${item}"}, values={"item": "${secret}"}, raw=["item"])
    assert out == {"a": "${secret}", "b": "x ${secret}"}


# ---------------------------------------------------------------- end to end


@pytest.mark.api
@pytest.mark.asyncio
async def test_map_items_with_placeholder_text_stay_text():
    status, tasks = await run([
        py("secret", f"result = {SECRET!r}"),
        produces("docs", TRICKY),
        {"name": "echo", "type": "shell", "depends_on": ["docs", "secret"], "map": "${docs}", "max_items": 10,
         "params": {"command": "printf", "args": ["%s", "Got ${item}"]}},
        {"name": "whole", "type": "python", "depends_on": ["docs"], "map": "${docs}", "max_items": 10,
         "params": {"code": "result = inputs['item']", "inputs": {"item": "${item}"}}},
    ], timeout=60)
    assert status == "completed", tasks
    assert [r["stdout"] for r in tasks["echo"]["result"]] == [f"Got {t}" for t in TRICKY]
    assert tasks["whole"]["result"] == TRICKY


@pytest.mark.api
@pytest.mark.asyncio
async def test_a_result_put_into_text_is_not_scanned_again():
    status, tasks = await run([
        py("secret", f"result = {SECRET!r}"),
        produces("answer", "see ${secret} and $${x}"),
        {"name": "both", "type": "shell", "depends_on": ["answer", "secret"],
         "params": {"command": "printf", "args": ["%s", "A=${answer} S=${secret} E=$${literal}"]}},
    ], timeout=60)
    assert status == "completed", tasks
    assert tasks["both"]["result"]["stdout"] == f"A=see ${{secret}} and $${{x}} S={SECRET} E=${{literal}}"


KEEP = {"name": "keep", "type": "python", "params": {"code": "result = inputs['p']", "inputs": {"p": "${previous}"}}}


@pytest.mark.api
@pytest.mark.asyncio
async def test_nested_map_and_loop_start_from_data_keep_the_text():
    status, tasks = await run([
        py("secret", f"result = {SECRET!r}"),
        produces("groups", [TRICKY[:2], TRICKY[2:]]),
        {"name": "outer", "depends_on": ["groups", "secret"], "map": "${groups.1}", "max_items": 5, "tasks": [
            {"name": "inner", "map": ["${item}", "fixed"], "max_items": 5, "type": "python",
             "params": {"code": "result = inputs['item']", "inputs": {"item": "${item}"}}},
        ]},
        {"name": "per_doc", "depends_on": ["groups", "secret"], "map": "${groups.0}", "max_items": 5, "tasks": [
            {"name": "again", "loop": {"start": "${item}", "max_iterations": 2, "tasks": [dict(KEEP)]}},
        ]},
    ], timeout=90)
    assert status == "completed", tasks
    assert tasks["outer"]["result"] == [[t, "fixed"] for t in TRICKY[2:]]
    assert tasks["per_doc"]["result"] == TRICKY[:2]


@pytest.mark.api
@pytest.mark.asyncio
async def test_the_authors_literal_list_and_start_are_taken_as_written():
    status, tasks = await run([
        py("secret", f"result = {SECRET!r}"),
        {"name": "lit", "type": "python", "depends_on": ["secret"], "map": ["${secret}", "x $${y}"], "max_items": 5,
         "params": {"code": "result = inputs['item']", "inputs": {"item": "${item}"}}},
        {"name": "again", "loop": {"start": {"text": "x $${y}"}, "max_iterations": 2, "tasks": [dict(KEEP)]}},
    ], timeout=60)
    assert status == "completed", tasks
    assert tasks["lit"]["result"] == [SECRET, "x ${y}"]        # its own reference resolves, $${ is literal
    assert tasks["again"]["result"] == {"text": "x ${y}"}
