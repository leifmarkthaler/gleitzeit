"""Join rules: when a task with dependencies may run (docs/decisions/control-flow.md).

    join: all_succeeded        (default) every dependency completed
    join: all_done             every dependency finished, however
    join: any_succeeded        all finished, at least one completed
    join: {min_succeeded: N}   N completed - without waiting for the rest
    join: first_succeeded      the first one completed (= {min_succeeded: 1})

    cancel_remaining: true     (with min_succeeded / first_succeeded) cancel the
                               dependencies still open once the join fires

`evaluate(join, outcomes)` decides for one task, given the outcome of each of
its dependencies: "ready", "wait", "skip", "block" or "cancel" (a cancelled
dependency, nothing failed: the task is cancelled too). Pure - the
DependencyWorker calls it whenever a dependency reaches a final state.

A failure (or a cancel) is *absorbed* when every dependent of the task
tolerates it (all joins but all_succeeded), or the task has no dependents and
is `optional: true`; the run then continues and ends `completed_with_failures`
(absorbed cancels count like skips) - unless something is blocked after all.
"""

from typing import Any, Dict, List, Optional, Tuple

ALL_SUCCEEDED, ALL_DONE, ANY_SUCCEEDED, MIN_SUCCEEDED = "all_succeeded", "all_done", "any_succeeded", "min_succeeded"
DEFAULT = ALL_SUCCEEDED
FIRST_SUCCEEDED = "first_succeeded"
NAMED = (ALL_SUCCEEDED, ALL_DONE, ANY_SUCCEEDED, FIRST_SUCCEEDED)
CAN_CANCEL_REMAINING = (MIN_SUCCEEDED, FIRST_SUCCEEDED)   # the others wait for every dependency

READY, WAIT, SKIP, BLOCK, CANCEL = "ready", "wait", "skip", "block", "cancel"

# a dependency's outcome
COMPLETED, FAILED, SKIPPED, BLOCKED, CANCELLED, OPEN = (
    "completed", "failed", "skipped", "blocked", "cancelled", "open")


def parse(join: Any) -> Tuple[str, int]:
    """(kind, n) of a join spec; n is only meaningful for min_succeeded."""
    if join is None or join == "":
        return DEFAULT, 0
    if join == FIRST_SUCCEEDED:
        return MIN_SUCCEEDED, 1
    if isinstance(join, str):
        return join, 0
    if isinstance(join, dict) and set(join) == {MIN_SUCCEEDED}:
        return MIN_SUCCEEDED, join[MIN_SUCCEEDED]
    return repr(join), 0


def check(join: Any, dependency_count: int, cancel_remaining: Any = None) -> Optional[str]:
    """An error message for an invalid join spec, else None."""
    kind, n = parse(join)
    if cancel_remaining is not None:
        if not isinstance(cancel_remaining, bool):
            return "cancel_remaining must be true or false"
        if cancel_remaining and kind not in CAN_CANCEL_REMAINING:
            return ("cancel_remaining needs join {min_succeeded: N} or first_succeeded "
                    "(the other joins wait for every dependency)")
    if kind == MIN_SUCCEEDED:
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            return "join {min_succeeded: N} needs a whole number N >= 1"
        if n > dependency_count:
            return f"join {{min_succeeded: {n}}} but the task has only {dependency_count} dependencies"
        return None
    if kind not in NAMED:
        return (f"unknown join {join!r} - use all_succeeded, all_done, any_succeeded, "
                "first_succeeded or {min_succeeded: N}")
    return None


def is_default(join: Any) -> bool:
    return parse(join)[0] == DEFAULT


def tolerates_failure(join: Any) -> bool:
    """Whether a task with this join can still run (or be decided) after one of
    its dependencies failed for good."""
    return not is_default(join)


def evaluate(join: Any, outcomes: Dict[str, str]) -> str:
    """READY / WAIT / SKIP / BLOCK / CANCEL for a task whose dependencies have
    `outcomes` ({dependency id: completed | failed | skipped | blocked |
    cancelled | open}). When it can never run: blocked if a dependency failed
    (or was blocked), else cancelled if one was cancelled, else skipped."""
    kind, n = parse(join)
    values: List[str] = list(outcomes.values())
    completed = values.count(COMPLETED)
    failed = values.count(FAILED) + values.count(BLOCKED)
    cancelled = values.count(CANCELLED)
    open_ = values.count(OPEN)

    def never():
        return BLOCK if failed else CANCEL if cancelled else SKIP

    if kind == ALL_DONE:
        return WAIT if open_ else READY
    if kind == ANY_SUCCEEDED:
        if open_:
            return WAIT
        return READY if completed else never()
    if kind == MIN_SUCCEEDED:
        if completed >= n:
            return READY
        if completed + open_ < n:
            return never()
        return WAIT
    # all_succeeded (the default)
    if completed < len(values) - open_:      # one did not complete
        return never()
    return WAIT if open_ else READY
