"""Which tasks a replay re-runs and which reuse the original's results (core/replay.py)."""

import pytest

from gleitzeit.core.replay import plan, submittable


def loaded(*tasks, name="wf"):
    """A loaded definition: tasks as (key, deps, params[, protocol])."""
    out = []
    for t in tasks:
        key, deps, params = t[:3]
        out.append({"id": f"id-{key}", "key": key, "protocol": t[3] if len(t) > 3 else "python/v1",
                    "method": "python/execute", "params": params,
                    "dependencies": [f"id-{d}" for d in deps], "retry": {"max_retries": 2}})
    return {"id": "workflow-x", "name": name, "tasks": out}


A = ("a", [], {"code": "result = 1"})
B = ("b", ["a"], {"code": "result = inputs['a'] + 1"})
C = ("c", ["b"], {"code": "result = inputs['b'] * 2"})
D = ("d", [], {"code": "result = 'side'"})
ALL = {"a", "b", "c", "d"}


def test_plain_replay_runs_everything():
    p = plan(loaded(A, B, C, D), loaded(A, B, C, D), ALL)
    assert p["rerun"] == ["a", "b", "c", "d"] and p["reuse"] == {}


def test_from_task_reruns_it_and_downstream_only():
    p = plan(loaded(A, B, C, D), loaded(A, B, C, D), ALL, from_task="b")
    assert p["rerun"] == ["b", "c"]
    assert p["reuse"] == {"a": "id-a", "d": "id-d"}


def test_changed_task_reruns_with_downstream():
    fixed = ("b", ["a"], {"code": "result = inputs['a'] + 100"})
    p = plan(loaded(A, B, C, D), loaded(A, fixed, C, D), ALL)
    assert p["changed"] == ["b"] and p["rerun"] == ["b", "c"]
    assert set(p["reuse"]) == {"a", "d"}


def test_tasks_that_did_not_complete_run_again():
    p = plan(loaded(A, B, C, D), loaded(A, B, C, D), {"a", "d"}, from_task="d")
    assert p["rerun"] == ["b", "c", "d"] and set(p["reuse"]) == {"a"}


def test_added_and_removed_tasks():
    E = ("e", ["a"], {"code": "result = 5"})
    p = plan(loaded(A, B, C, D), loaded(A, B, E), ALL)
    assert p["added"] == ["e"] and p["removed"] == ["c", "d"]
    assert p["rerun"] == ["e"] and set(p["reuse"]) == {"a", "b"}


def test_validation_tasks_are_always_re_evaluated():
    V = ("v", ["a"], {"conditions": []}, "validation/v1")
    W = ("w", ["v"], {"code": "result = 1"})
    p = plan(loaded(A, V, W, D), loaded(A, V, W, D), {"a", "v", "w", "d"}, from_task="d")
    assert p["rerun"] == ["d", "v", "w"] and set(p["reuse"]) == {"a"}


def test_unknown_from_task():
    with pytest.raises(ValueError, match="nope"):
        plan(loaded(A), loaded(A), {"a"}, from_task="nope")


def test_submittable_uses_task_names():
    s = submittable(loaded(A, B))
    assert [t["name"] for t in s["tasks"]] == ["a", "b"] and not any("id" in t for t in s["tasks"])
    assert s["tasks"][1]["depends_on"] == ["a"] and "dependencies" not in s["tasks"][1]
    assert s["name"] == "wf" and "id" not in s
