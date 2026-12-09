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
    assert p["changed"] == ["b"] and p["rerun"] == ["b"] and p["check"] == ["c"]   # c: by its input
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
    assert p["rerun"] == ["d", "v"] and p["check"] == ["w"] and set(p["reuse"]) == {"a"}


def test_unknown_from_task():
    with pytest.raises(ValueError, match="nope"):
        plan(loaded(A), loaded(A), {"a"}, from_task="nope")


def test_submittable_uses_task_names():
    s = submittable(loaded(A, B))
    assert [t["name"] for t in s["tasks"]] == ["a", "b"] and not any("id" in t for t in s["tasks"])
    assert s["tasks"][1]["depends_on"] == ["a"] and "dependencies" not in s["tasks"][1]
    assert s["name"] == "wf" and "id" not in s


def _with_map(body_code, run_id, join="all_done"):
    """A loaded definition with a map whose body is fetch -> parse - ids differ per run, as when loaded."""
    wf = loaded(A, D)
    wf["tasks"].append({"id": f"{run_id}-papers", "key": "papers", "protocol": "python/v1", "method": "python/execute",
                        "params": {}, "dependencies": ["id-a"], "map": "${a}", "max_items": 1000, "join": join,
                        "tasks": [
                            {"id": f"{run_id}-fetch", "key": "fetch", "protocol": "http/v1", "method": "http/get",
                             "params": {"url": "https://x/${item}"}, "dependencies": []},
                            {"id": f"{run_id}-parse", "key": "parse", "protocol": "python/v1",
                             "method": "python/execute", "params": {"code": body_code}, "dependencies": ["fetch"]}]})
    return wf


def test_a_changed_map_body_is_a_change():
    """It was not: the body was not part of the signature - a corrected parse
    in a map counted as no change (everything ran again), or, with another
    change, the map's old results were reused."""
    original = _with_map("result = 1", "run1")
    p = plan(original, _with_map("result = 2", "run2"), ALL | {"papers"})
    assert p["changed"] == ["papers"] and p["rerun"] == ["papers"]
    assert p["reuse"] == {"a": "id-a", "d": "id-d"}
    fixed_d = _with_map("result = 2", "run2")
    fixed_d["tasks"][1]["params"] = {"code": "result = 'other'"}
    assert plan(original, fixed_d, ALL | {"papers"})["changed"] == ["d", "papers"]     # not reused


def test_an_unchanged_body_with_new_ids_is_no_change():
    p = plan(_with_map("result = 1", "run1"), _with_map("result = 1", "run2"), ALL | {"papers"}, from_task="d")
    assert p["changed"] == [] and p["rerun"] == ["d"]


def test_a_changed_join_rule_is_a_change():
    p = plan(_with_map("result = 1", "run1"), _with_map("result = 1", "run2", join="any_succeeded"),
             ALL | {"papers"})
    assert p["changed"] == ["papers"]


def test_a_changed_loop_body_or_limit_is_a_change():
    def with_loop(code, max_iterations, run_id):
        wf = loaded(A)
        wf["tasks"].append({"id": f"{run_id}-polish", "key": "polish", "protocol": "python/v1",
                            "method": "python/execute", "params": {}, "dependencies": ["id-a"],
                            "loop": {"start": "${a}", "start_task": "id-a", "max_iterations": max_iterations,
                                     "tasks": [{"id": f"{run_id}-improve", "key": "improve", "protocol": "python/v1",
                                                "method": "python/execute", "params": {"code": code},
                                                "dependencies": []}]}})
        return wf
    original = with_loop("result = 1", 2, "r1")
    assert plan(original, with_loop("result = 1", 2, "r2"), {"a", "polish"}, from_task="a")["changed"] == []
    assert plan(original, with_loop("result = 2", 2, "r2"), {"a", "polish"})["changed"] == ["polish"]
    assert plan(original, with_loop("result = 1", 3, "r2"), {"a", "polish"})["changed"] == ["polish"]


def test_maps_and_loops_with_gaps():
    """A failed or cancelled instance leaves a gap in its map / loop - and in
    the maps around it; skipped / blocked (a validation's decision) do not."""
    from gleitzeit.core.replay import with_gaps
    tasks = [
        {"id": "m", "key": "papers"},
        {"id": "m0", "key": "categorize[0]", "template": "m"},
        {"id": "m1", "key": "categorize[1]", "template": "m"},
        {"id": "outer", "key": "outer"},
        {"id": "inner", "key": "inner[0]", "template": "outer"},
        {"id": "i0", "key": "step[0][0]", "template": "inner"},
        {"id": "g", "key": "gated"},
        {"id": "g0", "key": "route[0]", "template": "g"},
    ]
    status = {"m0": "completed", "m1": "failed", "i0": "cancelled", "g0": "skipped"}
    assert with_gaps(tasks, status) == {"papers", "inner[0]", "outer"}
    assert with_gaps(tasks, {"m1": "completed", "i0": "blocked", "g0": "skipped"}) == set()


def test_from_task_forces_its_downstream_no_check_below_it():
    fixed = ("a", [], {"code": "result = 2"})
    p = plan(loaded(A, B, C, D), loaded(fixed, B, C, D), ALL, from_task="b")
    assert p["rerun"] == ["a", "b", "c"] and p["check"] == [] and set(p["reuse"]) == {"d"}


def test_a_check_spreads_down_a_chain_and_stops_at_independent_tasks():
    E = ("e", ["c"], {"code": "result = 1"})
    fixed = ("a", [], {"code": "result = 2"})
    p = plan(loaded(A, B, C, D, E), loaded(fixed, B, C, D, E), ALL | {"e"})
    assert p["rerun"] == ["a"] and p["check"] == ["b", "c", "e"] and set(p["reuse"]) == {"d"}


def test_replay_always_runs_and_its_dependents_are_checked():
    always = ("b", ["a"], {"code": "result = inputs['a'] + 1"})
    new = loaded(A, always, C, D)
    new["tasks"][1]["replay"] = "always"
    old = loaded(A, always, C, D)
    old["tasks"][1]["replay"] = "always"
    p = plan(old, new, ALL, from_task="d")
    assert p["rerun"] == ["b", "d"] and p["check"] == ["c"] and set(p["reuse"]) == {"a"}


def test_replay_field_is_checked():
    from gleitzeit.core.naming import unknown_fields
    assert unknown_fields({"name": "t", "type": "python", "replay": "always"}) == []
    assert "replay must be 'always'" in unknown_fields({"name": "t", "type": "python", "replay": "never"})[0]
