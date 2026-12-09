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

from typing import Dict, Optional, Tuple

from . import run_graph
from .sharding import default_sharding

# task status -> category
_CATEGORY = {
    "pending": "pending", "": "pending",
    "running": "running", "executing": "running", "queued": "running", "routed": "running",
    "validating": "running", "retry_pending": "running", "rewound": "running",
    "mapping": "running", "looping": "running",             # a map / loop waiting for its tasks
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


COLLECTING = (b"mapping", b"looping")


async def collectors_waiting(redis, workflow_id: str) -> int:
    """Maps and loops of the run waiting for their tasks (`mapping`,
    `looping`): counted as running by count_tasks, but no work of their own."""
    ids = await run_graph.task_ids(redis, workflow_id)
    if not ids:
        return 0
    async with redis.pipeline(transaction=False) as pipe:
        for task_id in ids:
            pipe.hget(default_sharding.get_task_key(task_id, workflow_id).encode(), b"status")
        statuses = await pipe.execute()
    return sum(1 for s in statuses if s in COLLECTING)


async def count_tasks(redis, workflow_id: str) -> Dict[str, int]:
    """The run's tasks by category, from their statuses. A task dispatched but
    without a status yet (its worker has not picked it up) counts by its type -
    running, waiting (signal waits) or scheduled (timers); one not dispatched
    yet is pending. A failed task whose failure the DependencyWorker has not
    processed yet is still running: the RetryWorker marks it failed before it
    sends the failure, and only processing decides whether a join rule (or
    optional: true) absorbs it - counted as failed in between, the
    reconciliation finished such a run "failed". For FAILURE_IN_FLIGHT_S at
    most (from its failed_at): a failure never processed counts as failed
    after that, so the run still ends."""
    counts = empty_counts()
    ids = await run_graph.task_ids(redis, workflow_id)
    if not ids:
        return counts
    async with redis.pipeline(transaction=False) as pipe:
        for task_id in ids:
            pipe.hmget(default_sharding.get_task_key(task_id, workflow_id).encode(), b"status", b"failed_at")
        pipe.smembers(default_sharding.get_workflow_key("tasks:failure_counted", workflow_id).encode())
        *values, counted = await pipe.execute()
    counted = {m.decode() if isinstance(m, bytes) else m for m in counted}
    statuses = [v[0] for v in values]
    failed_at = dict(zip(ids, (v[1] for v in values)))
    dispatched = None
    graph = None
    for task_id, status in zip(ids, statuses):
        kind = category(status)
        if kind == "failed" and task_id not in counted and _recent(failed_at.get(task_id)):
            counts["running"] += 1                      # its failure is on its way
            continue
        if kind == "pending":
            if dispatched is None:
                dispatched = {m.decode() if isinstance(m, bytes) else m for m in await redis.smembers(
                    default_sharding.get_workflow_key("tasks:running", workflow_id).encode())}
            if task_id in dispatched:
                graph = graph or await run_graph.load(redis, workflow_id)
                kind = dispatch_counter(graph.task(task_id) if graph else None).decode().replace("_tasks", "")
        counts[kind] += 1
    return counts


FAILURE_IN_FLIGHT_S = 120


def _recent(timestamp) -> bool:
    """failed_at within FAILURE_IN_FLIGHT_S (UTC ISO, as the workers write it)."""
    from datetime import datetime
    if isinstance(timestamp, bytes):
        timestamp = timestamp.decode()
    try:
        return (datetime.utcnow() - datetime.fromisoformat(timestamp)).total_seconds() < FAILURE_IN_FLIGHT_S
    except (TypeError, ValueError):
        return False


ABSORBED = "tasks:absorbed"     # failed/cancelled tasks whose outcome a join rule (or optional) absorbed


async def absorbed(redis, workflow_id: str) -> Tuple[int, int, int]:
    """(failed, cancelled, blocked) tasks whose outcome join rules absorbed -
    the DependencyWorker records them in the run's tasks:absorbed set (blocked
    ones: inside a map item the map tolerates, docs/decisions/control-flow.md, 2d)."""
    key = lambda name: default_sharding.get_workflow_key(name, workflow_id).encode()
    members = set(await redis.smembers(key(ABSORBED)))
    if not members:
        return 0, 0, 0
    counts = []
    for name in ("tasks:failed", "tasks:cancelled", "tasks:blocked"):
        counts.append(len(members & set(await redis.smembers(key(name)))))
    return counts[0], counts[1], counts[2]


def open_tasks(counts: Dict[str, int]) -> int:
    return sum(counts.get(c, 0) for c in OPEN)


def failure_ends_run(counts: Dict[str, int], absorbed_failed: int = 0) -> bool:
    """A failure nothing absorbed ends the run at once (the hard-fail policy);
    failures absorbed by join rules (core/joins.py) do not."""
    return counts.get("failed", 0) - absorbed_failed > 0


def final_status(counts: Dict[str, int], absorbed_failed: int = 0, absorbed_cancelled: int = 0,
                 absorbed_blocked: int = 0, limited: int = 0) -> Optional[str]:
    """None while tasks are open; else the run's final status. absorbed_*: how
    many failed / cancelled tasks a join rule (or optional: true) absorbed. A
    cancel nothing absorbed (a task cancelled on its own, its dependents
    cancelled with it) ends the run `cancelled` - once the rest has finished;
    an absorbed cancel counts like a skip (cancel_remaining after a quorum).
    limited: loops that ended at max_iterations with their `until` not met
    (on_limit: complete) - the run is `completed_with_warnings`: it has a
    result, but not the one its loop was waiting for (it used to be plain
    "completed", indistinguishable from a loop that met its condition)."""
    if sum(counts.values()) == 0 or open_tasks(counts) > 0:
        return None
    if counts.get("failed", 0) - absorbed_failed > 0 or counts.get("blocked", 0) - absorbed_blocked > 0:
        return "failed"
    if counts.get("cancelled", 0) - absorbed_cancelled > 0:
        return "cancelled"
    if absorbed_failed:
        return "completed_with_failures"
    if limited:
        return "completed_with_warnings"
    if counts.get("skipped", 0) or absorbed_cancelled:
        return "completed_with_skips"
    return "completed"


def progress_status(counts: Dict[str, int]) -> str:
    """The status of a run that is not finished, from what is in flight:
    running if any task runs; else waiting (signal waits), else scheduled
    (timers), else paused. Tasks not started yet do not count - they wait for
    the others (a task after a signal/wait kept the run "running" while it
    waited for a person); with only those left, they are about to start:
    running."""
    if counts.get("running", 0):
        return "running"
    if counts.get("waiting", 0):
        return "waiting"
    if counts.get("scheduled", 0):
        return "scheduled"
    if counts.get("paused", 0):
        return "paused"
    return "running"


LIMITED = "tasks:limited"   # loops that ended at max_iterations, `until` not met


async def limited(redis, workflow_id: str) -> int:
    """How many loops of the run ended at their limit with `until` not met."""
    from .sharding import default_sharding
    return int(await redis.scard(default_sharding.get_workflow_key(LIMITED, workflow_id).encode()) or 0)
