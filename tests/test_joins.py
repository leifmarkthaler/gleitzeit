"""Join rules (core/joins.py) - the decision table."""

import pytest

from gleitzeit.core import joins as J

C, F, S, B, X, O = J.COMPLETED, J.FAILED, J.SKIPPED, J.BLOCKED, J.CANCELLED, J.OPEN


def ev(join, *outcomes):
    return J.evaluate(join, {f"d{i}": o for i, o in enumerate(outcomes)})


def test_all_succeeded_is_todays_rule():
    assert ev(None, C, C) == J.READY and ev("all_succeeded", C, O) == J.WAIT
    assert ev(None, C, S) == J.SKIP and ev(None, C, F) == J.BLOCK and ev(None, S, F) == J.BLOCK
    assert ev(None, C, X) == J.CANCEL and ev(None, X, F) == J.BLOCK and ev(None, X, S) == J.CANCEL
    assert ev(None, X, O) == J.CANCEL                    # decided without waiting


def test_all_done_waits_for_everything_and_runs_anyway():
    assert ev("all_done", C, F, S) == J.READY and ev("all_done", C, O) == J.WAIT


def test_any_succeeded_merges_after_a_choice():
    assert ev("any_succeeded", C, S) == J.READY          # one branch ran, the other was skipped
    assert ev("any_succeeded", C, O) == J.WAIT           # waits for all to be final
    assert ev("any_succeeded", S, S) == J.SKIP and ev("any_succeeded", F, S) == J.BLOCK


def test_min_succeeded_is_a_quorum():
    q = {"min_succeeded": 3}
    assert ev(q, C, C, C, O, O) == J.READY               # without waiting for the rest
    assert ev(q, C, C, F, F, O) == J.WAIT                # 3 still reachable
    assert ev(q, C, F, F, F, O) == J.BLOCK               # not reachable, failures
    assert ev(q, C, S, S, S, O) == J.SKIP                # not reachable, only skips
    assert ev(q, C, X, X, X, O) == J.CANCEL


def test_first_succeeded_is_a_quorum_of_one():
    assert ev("first_succeeded", C, O, O) == J.READY and ev("first_succeeded", F, O) == J.WAIT
    assert ev("first_succeeded", F, X) == J.BLOCK and ev("first_succeeded", X, S) == J.CANCEL


def test_failure_tolerance():
    assert not J.tolerates_failure(None) and not J.tolerates_failure("all_succeeded")
    assert all(J.tolerates_failure(j) for j in ("all_done", "any_succeeded", {"min_succeeded": 2}))


@pytest.mark.parametrize("join,deps,error", [
    ("any_succeeded", 2, None), ({"min_succeeded": 2}, 2, None), (None, 0, None),
    ({"min_succeeded": 3}, 2, "only 2 dependencies"), ({"min_succeeded": 0}, 2, "N >= 1"),
    ({"min_succeeded": True}, 2, "N >= 1"), ("most", 2, "unknown join"), ({"x": 1}, 2, "unknown join"),
    ("first_succeeded", 2, None),
])
def test_check(join, deps, error):
    result = J.check(join, deps)
    assert (result is None) if error is None else (error in result)


@pytest.mark.parametrize("join,cancel,error", [
    ("first_succeeded", True, None), ({"min_succeeded": 1}, True, None), ("any_succeeded", False, None),
    ("any_succeeded", True, "needs join"), (None, True, "needs join"), ("first_succeeded", "yes", "true or false"),
])
def test_check_cancel_remaining(join, cancel, error):
    result = J.check(join, 2, cancel)
    assert (result is None) if error is None else (error in result)
