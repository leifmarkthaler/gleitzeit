"""Rewriting a body for one map item / loop iteration (core/scopes.py) - and
that map and loop give the same results through it as before."""

import pytest

from gleitzeit.core import loops, mapping, scopes


def test_values_keep_their_type_whole_and_become_text_inside():
    out = scopes.rewrite({"a": "${item}", "b": "Doc ${item_index}: ${item.title}", "c": ["${item.tags}"],
                          "d": "$${item}", "e": "${other.x}"},
                         values={"item": {"title": "X", "tags": [1, 2]}, "item_index": 3}, fields=["item"])
    assert out == {"a": {"title": "X", "tags": [1, 2]}, "b": "Doc 3: X", "c": [[1, 2]],
                   "d": "$${item}", "e": "${other.x}"}


def test_field_paths_only_where_allowed_and_errors_name_the_field():
    assert scopes.rewrite("${iteration.x}", values={"iteration": 2}) == "${iteration.x}"   # no fields: stays
    assert scopes.rewrite("${item.-1}", values={"item": [1, 2]}, fields=["item"]) == 2
    with pytest.raises(scopes.ScopeError, match=r"\$\{item.nope\}: no 'nope'"):
        scopes.rewrite("${item.nope}", values={"item": {}}, fields=["item"])


def test_references_and_local_names():
    out = scopes.rewrite({"t": "${previous.text}", "n": "${critique.notes}", "o": "${draft}", "i": "${iteration}"},
                         values={"iteration": 2}, references={"previous": "revise#1"},
                         local={"critique", "revise"}, suffix="#2")
    assert out == {"t": "${revise#1.text}", "n": "${critique#2.notes}", "o": "${draft}", "i": 2}


def test_map_and_loop_rewrite_as_before():
    assert mapping.substitute({"a": "${item}", "b": "Doc ${item_index}: ${item.title}"}, {"title": "X"}, 3) == \
        {"a": {"title": "X"}, "b": "Doc 3: X"}
    with pytest.raises(mapping.MapError, match="item 0 has no 'x'"):
        mapping.substitute("${item.x}", {}, 0)
    local = {"critique", "revise"}
    assert loops.rewrite({"t": "${previous}", "n": "${iteration}"}, 1, local, "${draft}") == \
        {"t": "${draft}", "n": 1}
    assert loops.rewrite({"t": "${previous.text}", "c": "${critique.notes}", "x": "round ${iteration}"},
                         2, local, "${revise#1}") == \
        {"t": "${revise#1.text}", "c": "${critique#2.notes}", "x": "round 2"}
    assert loops.rewrite({"t": "${previous}", "s": "is ${previous.v}"}, 1, local, {"v": "hi"}) == \
        {"t": {"v": "hi"}, "s": "is hi"}
    with pytest.raises(loops.LoopError, match="no 'x'"):
        loops.rewrite("${previous.x}", 1, local, {})


def test_an_outer_level_rewrites_a_nested_body_but_leaves_its_own_placeholders():
    loop_task = {"key": "polish", "type": "loop", "dependencies": ["draft"], "loop": {
        "start": "${draft}", "max_iterations": 3,
        "tasks": [{"key": "grow", "dependencies": [], "params": {
            "p": "${previous}", "d": "${draft.text}", "i": "${item}", "n": "${iteration}"}}]}}
    out = scopes.instance(loop_task, ids={"draft": "id-d", "polish": "id-p"}, suffix="[0]",
                          values={"item": "a", "item_index": 0}, fields=["item"])
    assert out["dependencies"] == ["id-d"]
    spec = out["loop"]
    assert spec["start"] == "${draft[0]}" and spec["start_task"] == "id-d"
    body = spec["tasks"][0]
    assert body["key"] == "grow[0]" and body["base_key"] == "grow"
    # the map's ${item} is filled in, the loop's own ${previous} / ${iteration} stay
    assert body["params"] == {"p": "${previous}", "d": "${draft[0].text}", "i": "a", "n": "${iteration}"}


def test_a_nested_map_keeps_its_item():
    map_task = {"key": "fan", "map": "${previous.items}", "dependencies": [],
                "params": {"x": "${item}", "p": "${previous}"}}
    out = scopes.instance(map_task, ids={"fan": "id-f"}, suffix="#2",
                          values={"iteration": 2}, references={"previous": "total#1"}, fields=["previous"])
    assert out["map"] == "${total#1.items}"                       # the item list: the loop's scope
    assert out["params"] == {"x": "${item}", "p": "${total#1}"}   # its own ${item} stays


def test_depth():
    assert scopes.depth({"key": "x"}) == 0
    inner = {"key": "l", "loop": {"tasks": [{"key": "a"}]}}
    assert scopes.depth({"map": [1], "tasks": [inner]}) == 2
