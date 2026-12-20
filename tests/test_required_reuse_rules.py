"""Required reuse in a replay: the request's rules, decided before anything is submitted.

A replay may name tasks, or concrete instances of a map or loop body (`step#1`, `fetch[0]`), that
must take the original's result. These are the checks on the names themselves and on what the
replay plan already knows: a name that cannot be reused in this replay is refused with its reason,
so that no protected replay quietly runs as an ordinary one. Pure functions - no services.
"""

import pytest

from gleitzeit.core import required_reuse as rr


# --------------------------------------------------------------------------- the names

@pytest.mark.parametrize("value", ["choice_model#1", {"a": 1}, 3, True, None])
def test_names_must_be_a_list(value):
    with pytest.raises(ValueError, match="list"):
        rr.check_names(value)


def test_an_empty_list_is_refused():
    with pytest.raises(ValueError, match="at least one"):
        rr.check_names([])


@pytest.mark.parametrize("bad", [[1], [None], [True], [["a"]], [""], ["  "], [" a"], ["a\n"]])
def test_each_name_is_a_non_empty_text_as_written(bad):
    with pytest.raises(ValueError):
        rr.check_names(bad)


def test_a_repeated_name_is_refused_not_merged():
    with pytest.raises(ValueError, match="more than once"):
        rr.check_names(["a", "b", "a"])


def test_too_many_or_too_long_names_are_refused():
    with pytest.raises(ValueError):
        rr.check_names([f"t{i}" for i in range(rr.MAX_NAMES + 1)])
    with pytest.raises(ValueError):
        rr.check_names(["x" * (rr.MAX_NAME + 1)])


def test_valid_names_keep_their_order():
    assert rr.check_names(["b", "a#1", "m[0]#2"]) == ["b", "a#1", "m[0]#2"]


@pytest.mark.parametrize("name, base", [("choice_model#1", "choice_model"), ("fetch[3]", "fetch"),
                                        ("critique[0]#2", "critique"), ("load", None), ("a#b", None)])
def test_an_instance_name_has_its_body_task_and_suffix(name, base):
    assert rr.instance_base(name) == base


# --------------------------------------------------------------------------- against the plan

def _loop(key, body):
    return {"id": f"id-{key}", "key": key, "type": "loop",
            "loop": {"max_iterations": 3, "tasks": body}}


def _task(key, protocol="python/v1", **extra):
    return {"id": f"id-{key}", "key": key, "protocol": protocol, "method": "python/execute", **extra}


NEW = {
    "setup": _task("setup"),
    "fresh": _task("fresh"),
    "edited": _task("edited"),
    "gate": _task("gate", protocol="validation/v1"),
    "live": _task("live", replay="always"),
    "after": _task("after"),
    "moments": _loop("moments", [_task("route"), _task("choice_model", protocol="llm/v1"),
                                 _task("check", protocol="validation/v1")]),
    "cache": _loop("cache", [_task("lookup")]),
}
PLAN = {"rerun": ["edited", "fresh", "gate", "live", "moments", "unfinished"], "check": ["after"],
        "reuse": {"setup": "o-setup", "cache": "o-cache"}, "forced": [], "changed": ["edited", "moments"],
        "added": ["fresh"]}
ORIGINAL = {"choice_model#1": "completed", "choice_model#2": "completed", "choice_model#3": "failed",
            "route#1": "completed", "lookup#1": "completed"}


def _refused(names, plan=PLAN, evidence=None, reuse_items=False, new=None):
    tasks = dict(new or NEW)
    if "unfinished" in plan["rerun"]:
        tasks.setdefault("unfinished", _task("unfinished"))
    return rr.refusals(names, tasks, plan, ORIGINAL, reuse_items=reuse_items, evidence=evidence or {})


def test_reusable_names_are_accepted():
    assert _refused(["setup", "after", "choice_model#1", "route#1"]) == {}


@pytest.mark.parametrize("name, reason", [
    ("nowhere", "no task or instance"),
    ("moments", "map or loop"),
    ("gate", "validation"),
    ("live", "replay: always"),
    ("edited", "definition changed"),
    ("fresh", "new"),
    ("unfinished", "did not complete"),
    ("choice_model", "body"),
    ("check#1", "validation"),
    ("choice_model#4", "no instance of that name"),
    ("choice_model#3", "did not complete"),
    ("nothing#1", "no task or instance"),
    ("lookup#1", "reused whole"),
])
def test_names_that_cannot_be_reused_are_refused_with_their_reason(name, reason):
    refused = _refused([name])
    assert set(refused) == {name}
    assert reason in refused[name]


def test_every_refused_name_is_listed_not_only_the_first():
    refused = _refused(["setup", "gate", "nowhere", "choice_model#1"])
    assert set(refused) == {"gate", "nowhere"}


def test_a_statically_reused_task_needs_readable_evidence_now():
    refused = _refused(["setup"], evidence={"setup": "value sha256:abc is not available"})
    assert "cannot be read" in refused["setup"] and "not available" in refused["setup"]


def test_a_task_under_from_task_runs_and_is_refused():
    plan = {**PLAN, "rerun": PLAN["rerun"] + ["after"], "check": [], "forced": ["after", "moments"]}
    refused = _refused(["after", "choice_model#1"], plan=plan)
    assert "from_task" in refused["after"]
    assert "runs every instance" in refused["choice_model#1"] and "reuse_items" in refused["choice_model#1"]


def test_reuse_items_lets_a_forced_loops_instances_be_required():
    plan = {**PLAN, "forced": ["moments"]}
    assert _refused(["choice_model#1"], plan=plan, reuse_items=True) == {}


def test_a_nested_instance_is_found_under_its_outer_collector():
    inner = {"id": "id-items", "key": "items", "map": "${x}", "tasks": [_task("score", protocol="llm/v1")]}
    new = {**NEW, "rounds": _loop("rounds", [inner])}
    original = {**ORIGINAL, "score[0]#1": "completed"}
    refused = rr.refusals(["score[0]#1"], new, {**PLAN, "rerun": PLAN["rerun"] + ["rounds"]}, original,
                          reuse_items=False, evidence={})
    assert refused == {}
    forced = {**PLAN, "rerun": PLAN["rerun"] + ["rounds"], "forced": ["rounds"]}
    assert "rounds" in rr.refusals(["score[0]#1"], new, forced, original, reuse_items=False,
                                   evidence={})["score[0]#1"]


# --------------------------------------------------------------------------- outcomes

@pytest.mark.parametrize("state, finished, outcome", [
    (None, True, "not reached"),
    (None, False, "pending"),
    ({"status": "completed", "reused_from": "wf/t"}, True, "reused"),
    ({"status": "failed", "required_reuse": "refused", "replay_decision": "refused: x"}, True, "refused"),
    ({"status": "skipped"}, True, "skipped"),
    ({"status": "blocked"}, True, "blocked"),
    ({"status": "cancelled"}, True, "cancelled"),
    ({"status": "completed"}, True, "ran"),
    ({"status": "failed"}, True, "ran"),
    ({"status": "executing"}, False, "ran"),
    ({"status": "pending"}, False, "pending"),
])
def test_each_required_name_has_one_outcome(state, finished, outcome):
    assert rr.outcome(state, finished)["outcome"] == outcome


def test_only_all_reused_is_satisfied():
    summary = rr.summary(["a", "b"], {"a": {"status": "completed", "reused_from": "o/1"}, "b": None},
                         finished=True)
    assert summary["satisfied"] is False
    assert summary["counts"] == {"reused": 1, "not reached": 1}
    summary = rr.summary(["a"], {"a": {"status": "completed", "reused_from": "o/1"}}, finished=True)
    assert summary["satisfied"] is True


# --------------------------------------------------------------------------- one stable copy

class Shifting(list):
    """A list that shows one thing when iterated and holds another."""
    def __iter__(self):
        return iter(["choice_model#1"])


class Text(str):
    pass


@pytest.mark.parametrize("value", [Shifting(["different"]), ("choice_model#1",), [Text("choice_model#1")]])
def test_only_a_plain_list_of_plain_texts_is_taken(value):
    with pytest.raises(ValueError):
        rr.check_names(value)


def test_the_names_returned_are_a_new_list():
    given = ["a", "b"]
    names = rr.check_names(given)
    assert names == given and names is not given


# --------------------------------------------------------------------------- single-task maps

def test_an_instance_of_a_single_task_map_is_found():
    """A map without a body: the map task itself is the template of its instances (score[0])."""
    score = {"id": "id-score", "key": "score", "map": "${up}", "protocol": "python/v1",
             "method": "python/execute"}
    new = {**NEW, "score": score}
    plan = {**PLAN, "rerun": PLAN["rerun"] + ["score"]}
    original = {**ORIGINAL, "score[0]": "completed", "score[1]": "completed"}
    assert rr.refusals(["score[0]"], new, plan, original, reuse_items=False, evidence={}) == {}
    assert "map or loop" in rr.refusals(["score"], new, plan, original, reuse_items=False, evidence={})["score"]
    reused = {**PLAN, "reuse": {**PLAN["reuse"], "score": "o-score"}}
    assert "reused whole" in rr.refusals(["score[0]"], new, reused, original, reuse_items=False,
                                         evidence={})["score[0]"]
    live = {**new, "score": {**score, "replay": "always"}}
    assert "replay: always" in rr.refusals(["score[0]"], live, plan, original, reuse_items=False,
                                           evidence={})["score[0]"]


def test_a_single_task_map_inside_a_loop_body_is_found_under_the_loop():
    inner = {"id": "id-pick", "key": "pick", "map": "${x}", "protocol": "llm/v1", "method": "llm/generate"}
    new = {**NEW, "rounds": _loop("rounds", [inner])}
    original = {**ORIGINAL, "pick#1[0]": "completed"}
    plan = {**PLAN, "rerun": PLAN["rerun"] + ["rounds"]}
    assert rr.refusals(["pick#1[0]"], new, plan, original, reuse_items=False, evidence={}) == {}
    forced = {**plan, "forced": ["rounds"]}
    assert "rounds" in rr.refusals(["pick#1[0]"], new, forced, original, reuse_items=False,
                                   evidence={})["pick#1[0]"]


# --------------------------------------------------------------------------- the stored requirement

def test_the_stored_requirement_verifies_only_when_every_copy_agrees():
    names = ["choice_model#1", "setup"]
    plan_names, digest, marker = rr.stored(names)
    assert rr.verify(plan_names, digest, marker) == (set(names), None)
    assert rr.verify(None, None, None) == (set(), None)                     # an ordinary replay
    for broken in [(None, digest, marker), (plan_names, None, marker), (plan_names, digest, None),
                   (b"not json", digest, marker), (plan_names, b"0" * 64, marker), (plan_names, digest, b"{"),
                   (b'["choice_model#1"]', digest, marker), (b"[1]", digest, marker)]:
        found, problem = rr.verify(*broken)
        assert problem, broken


@pytest.mark.parametrize("which", [0, 1, 2])
def test_bytes_that_are_no_text_in_any_copy_are_a_problem_not_an_error(which):
    copies = list(rr.stored(["choice_model#1"]))
    copies[which] = bytes([255, 0, 234])
    found, problem = rr.verify(*copies)
    assert found == set() and problem


def test_the_outcomes_must_belong_to_the_names():
    """A task refused for required reuse that is not among the names: the stored names were changed."""
    states = {"choice_model#1": {"status": "completed", "reused_from": "o/1"},
              "choice_model#2": {"status": "failed", "required_reuse": "refused", "replay_decision": "refused: x"}}
    assert rr.foreign_outcomes(["choice_model#1"], states) == ["choice_model#2"]
    assert rr.foreign_outcomes(["choice_model#1", "choice_model#2"], states) == []
