"""The statuses of workflows (runs) and tasks - the one list.

Every place that asks "is this run/task finished?" uses these sets. They used
to be copied into the client, the archive, replay, the API, the workers and the
UI - and drifted: the client did not know `completed_with_skips` (waiting ran
into the timeout), the timer worker did not know `skipped`/`blocked`.
"""

# Workflows (runs)
WORKFLOW_ACTIVE = ("pending", "submitted", "loaded", "running", "waiting", "scheduled", "paused")
# completed_with_warnings: a loop ended at max_iterations without meeting its `until`
# completed_with_failures: every task finished, every failure absorbed by a join rule
WORKFLOW_FINAL_ORDERED = ("completed", "completed_with_skips", "completed_with_warnings", "completed_with_failures",
                          "failed", "cancelled")
WORKFLOW_FINAL = frozenset(WORKFLOW_FINAL_ORDERED)
WORKFLOW_ALL = WORKFLOW_ACTIVE + WORKFLOW_FINAL_ORDERED
WORKFLOW_SUCCEEDED = frozenset({"completed", "completed_with_skips", "completed_with_warnings"})

# Tasks: a final task never runs (again) in this run
TASK_FINAL = frozenset({"completed", "failed", "cancelled", "skipped", "blocked"})


def workflow_finished(status) -> bool:
    return _text(status) in WORKFLOW_FINAL


def task_finished(status) -> bool:
    return _text(status) in TASK_FINAL


def _text(status) -> str:
    if isinstance(status, bytes):
        return status.decode()
    return str(getattr(status, "value", status) or "")
