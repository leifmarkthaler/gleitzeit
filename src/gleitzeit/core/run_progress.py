"""How far a run is - one rule for the DependencyWorker and the reconciliation.

- `dispatch_counter(task)`: which in-flight counter a dispatched task counts in
  (running / scheduled / waiting) - used when it is dispatched *and* when it
  ends, so the counters return to 0. (A timer stayed in `scheduled_tasks` and a
  signal task in `waiting_tasks` after the run; `signal/send` counted as waiting.)
- `count_tasks(redis, run)`: the run's tasks by category, from their statuses
  (the truth; the counters in the run state are a fast copy).
- `final_status(counts)`: None while tasks are open, else the run's final
  status. The DependencyWorker decides completion with it, and the
  reconciliation repairs with it - they used to have their own rules (the
  reconciliation never recognised a run with skipped tasks as complete).
  Join rules will extend this function.
"""

from typing import Dict, Optional

from . import run_graph
from .sharding import default_sharding

# task status -> category
_CATEGORY = {
    "pending": "pending", "": "pending",
    "running": "running", "executing": "running", "queued": "running", "routed": "running",
    "validating": "running", "retry_pending": "running", "rewound": "running",
    "waiting": "waiting", "waiting_signal": "waiting",
    "scheduled": "scheduled", "sleeping": "scheduled",
    "completed": "completed", "failed": "failed", "skipped": "skipped",
    "blocked": "blocked", "cancelled": "cancelled", "paused": "paused",
}
CATEGORIES = ("pending", "running", "waiting", "scheduled", "paused",
              "completed", "failed", "skipped", "blocked", "cancelled")
OPEN = ("pending", "running", "waiting", "scheduled", "paused")

_WAITING_METHODS = {"signal/wait", "signal/wait_any", "signal/wait_all"}


def category(status) -> str:
    if isinstance(status, bytes):
        status = status.decode()
    return _CATEGORY.get(status or "", "running")       # unknown in-flight statuses count as running


def dispatch_counter(task: Optional[Dict]) -> bytes:
    """The run-state counter a dispatched task counts in until it ends."""
    task = task or {}
    if (task.get("protocol") or "").startswith("timer/"):
        return b"scheduled_tasks"
    if task.get("method") in _WAITING_METHODS:
        return b"waiting_tasks"
    return b"running_tasks"


def empty_counts() -> Dict[str, int]:
    return {c: 0 for c in CATEGORIES}


async def count_tasks(redis, workflow_id: str) -> Dict[str, int]:
    """The run's tasks by category, from their statuses."""
    counts = empty_counts()
    ids = await run_graph.task_ids(redis, workflow_id)
    if not ids:
        return counts
    async with redis.pipeline(transaction=False) as pipe:
        for task_id in ids:
            pipe.hget(default_sharding.get_task_key(task_id, workflow_id).encode(), b"status")
        statuses = await pipe.execute()
    for status in statuses:
        counts[category(status)] += 1
    return counts


async def absorbed_failures(redis, workflow_id: str) -> int:
    """How many failed tasks a join rule (or optional: true) absorbed - the
    DependencyWorker records them in the run's tasks:failure_absorbed set."""
    return await redis.scard(default_sharding.get_workflow_key("tasks:failure_absorbed", workflow_id).encode())


def open_tasks(counts: Dict[str, int]) -> int:
    return sum(counts.get(c, 0) for c in OPEN)


def failure_ends_run(counts: Dict[str, int], absorbed: int = 0) -> bool:
    """A failure nothing absorbed ends the run at once (the hard-fail policy);
    failures absorbed by join rules (core/joins.py) do not."""
    return counts.get("failed", 0) - absorbed > 0


def final_status(counts: Dict[str, int], absorbed: int = 0) -> Optional[str]:
    """None while tasks are open; else the run's final status. `absorbed`:
    how many of the failed tasks a join rule (or optional: true) absorbed."""
    if sum(counts.values()) == 0 or open_tasks(counts) > 0:
        return None
    if counts.get("failed", 0) - absorbed > 0 or counts.get("blocked", 0):
        return "failed"
    if counts.get("cancelled", 0):
        return "cancelled"
    if absorbed:
        return "completed_with_failures"
    if counts.get("skipped", 0):
        return "completed_with_skips"
    return "completed"


def progress_status(counts: Dict[str, int]) -> str:
    """The status of a run that is not finished: running, else waiting (only
    signal waits open), else scheduled (only timers open)."""
    if counts.get("running", 0) or counts.get("pending", 0) or counts.get("paused", 0):
        return "running"
    if counts.get("waiting", 0):
        return "waiting"
    if counts.get("scheduled", 0):
        return "scheduled"
    return "running"
