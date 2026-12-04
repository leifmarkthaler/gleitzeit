"""Join rules: when a task with dependencies may run (docs/design/control-flow.md).

    join: all_succeeded        (default) every dependency completed
    join: all_done             every dependency finished, however
    join: any_succeeded        all finished, at least one completed
    join: {min_succeeded: N}   N completed - without waiting for the rest

`evaluate(join, outcomes)` decides for one task, given the outcome of each of
its dependencies: "ready", "wait", "skip" or "block". Pure - the
DependencyWorker calls it whenever a dependency reaches a final state.

A failure is *absorbed* when every dependent of the failed task tolerates
failures (all joins but all_succeeded), or the task has no dependents and is
`optional: true`; the run then continues and ends `completed_with_failures`
(unless something is blocked after all).
"""

from typing import Any, Dict, List, Optional, Tuple

ALL_SUCCEEDED, ALL_DONE, ANY_SUCCEEDED, MIN_SUCCEEDED = "all_succeeded", "all_done", "any_succeeded", "min_succeeded"
DEFAULT = ALL_SUCCEEDED
NAMED = (ALL_SUCCEEDED, ALL_DONE, ANY_SUCCEEDED)
LATER = ("first_succeeded",)            # with per-task cancel (cancel_remaining)

READY, WAIT, SKIP, BLOCK = "ready", "wait", "skip", "block"

# a dependency's outcome
COMPLETED, FAILED, SKIPPED, BLOCKED, CANCELLED, OPEN = (
    "completed", "failed", "skipped", "blocked", "cancelled", "open")


def parse(join: Any) -> Tuple[str, int]:
    """(kind, n) of a join spec; n is only meaningful for min_succeeded."""
    if join is None or join == "":
        return DEFAULT, 0
    if isinstance(join, str):
        return join, 0
    if isinstance(join, dict) and set(join) == {MIN_SUCCEEDED}:
        return MIN_SUCCEEDED, join[MIN_SUCCEEDED]
    return repr(join), 0


def check(join: Any, dependency_count: int) -> Optional[str]:
    """An error message for an invalid join spec, else None."""
    kind, n = parse(join)
    if kind in LATER:
        return f"join '{kind}' is not available yet (it comes with cancelling single tasks)"
    if kind == MIN_SUCCEEDED:
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            return "join {min_succeeded: N} needs a whole number N >= 1"
        if n > dependency_count:
            return f"join {{min_succeeded: {n}}} but the task has only {dependency_count} dependencies"
        return None
    if kind not in NAMED:
        return (f"unknown join {join!r} - use all_succeeded, all_done, any_succeeded "
                "or {min_succeeded: N}")
    return None


def is_default(join: Any) -> bool:
    return parse(join)[0] == DEFAULT


def tolerates_failure(join: Any) -> bool:
    """Whether a task with this join can still run (or be decided) after one of
    its dependencies failed for good."""
    return not is_default(join)


def evaluate(join: Any, outcomes: Dict[str, str]) -> str:
    """READY / WAIT / SKIP / BLOCK for a task whose dependencies have `outcomes`
    ({dependency id: completed | failed | skipped | blocked | cancelled | open})."""
    kind, n = parse(join)
    values: List[str] = list(outcomes.values())
    completed = values.count(COMPLETED)
    failed = values.count(FAILED) + values.count(BLOCKED) + values.count(CANCELLED)
    skipped = values.count(SKIPPED)
    open_ = values.count(OPEN)

    if kind == ALL_DONE:
        return WAIT if open_ else READY
    if kind == ANY_SUCCEEDED:
        if open_:
            return WAIT
        if completed:
            return READY
        return BLOCK if failed else SKIP
    if kind == MIN_SUCCEEDED:
        if completed >= n:
            return READY
        if completed + open_ < n:
            return BLOCK if failed else SKIP
        return WAIT
    # all_succeeded (today's rule)
    if failed:
        return BLOCK
    if skipped:
        return SKIP
    return WAIT if open_ else READY
