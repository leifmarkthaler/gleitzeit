"""Pausing a run: no new task of it starts until it is resumed.

What a pause does:
- Tasks running when it comes finish (their results are kept). Tasks that
  become ready while paused are not sent: the claim script refuses them
  (workers/dependency_worker.py _CLAIM_AND_SEND / _CLAIM_AND_REUSE) - they
  stay pending.
- A task already sent but not yet started (in task:ready) is parked by the
  execution worker that picks it up - kept in the run's `paused:parked` hash,
  not run.
- Timers keep running and signals are still received: a pause stops starts,
  not time. A timer or signal wait that ends while paused ends; what follows
  it waits for the resume.
- The run's status is `paused` while paused; the reconciliation does not take
  it for a stalled run.

Resume: the parked tasks go back to task:ready (one Lua script), the status
is `running` again, and the DependencyWorker sends every task that became
ready meanwhile (workflow:resume with kind "unpause" - its repair sweep).

Who paused or resumed it, when and why is kept in the run state and recorded
as events (workflow:paused / workflow:resumed) - the names are what the
caller gives (there are no users yet: docs/guarantees.md). A pause is not a
commit in the run's history: the graph does not change.
"""

import json
from datetime import datetime

from .sharding import default_sharding

PAUSED_AT = "paused_at"
# A run can be paused once it has started: before that the loader still
# writes its status (submitted, loaded) - a pause would be overwritten.
PAUSABLE = ("running", "waiting", "scheduled")

# KEYS: state, the old status index, the paused index. ARGV: now, by, reason, run id, score,
# the statuses it may be paused in. 1: paused; 0: paused already; -1: not pausable.
_PAUSE = """
local status = redis.call('HGET', KEYS[1], 'status')
if not status then return -1 end
if status == 'paused' and redis.call('HEXISTS', KEYS[1], 'paused_at') == 1 then return 0 end
local active = false
for i = 6, #ARGV do if ARGV[i] == status then active = true end end
if not active then return -1 end
-- the indexes first, the fields this script checks last: a failure part way
-- (Lua does not roll back) is repeated by a retry, nothing done twice (C4)
redis.call('ZREM', KEYS[2], ARGV[4])
redis.call('ZADD', KEYS[3], ARGV[5], ARGV[4])
redis.call('HDEL', KEYS[1], 'resumed_at', 'resumed_by')
redis.call('HSET', KEYS[1], 'paused_at', ARGV[1], 'paused_by', ARGV[2], 'paused_reason', ARGV[3],
           'status', 'paused', 'status_before_pause', status, 'pause_recorded', '0')
return 1
"""

# KEYS: state, parked hash, task:ready stream, paused index, running index.
# ARGV: now, by, run id, score. Returns the number of parked tasks sent again,
# or -1 if it is not paused.
_RESUME = """
if redis.call('HEXISTS', KEYS[1], 'paused_at') == 0 then return -1 end
local parked = redis.call('HGETALL', KEYS[2])
local n = 0
for i = 2, #parked, 2 do
    local message = cjson.decode(parked[i])
    local fields = {}
    for k, v in pairs(message) do
        table.insert(fields, k)
        table.insert(fields, v)
    end
    redis.call('XADD', KEYS[3], '*', unpack(fields))
    n = n + 1
end
redis.call('DEL', KEYS[2])
-- the indexes, the status, then `paused_at` (what this script checks) last: a
-- failure part way is completed by a retry (C4)
local status = redis.call('HGET', KEYS[1], 'status')
if status == 'paused' then
    redis.call('ZREM', KEYS[4], ARGV[3])
    redis.call('ZADD', KEYS[5], ARGV[4], ARGV[3])
    redis.call('HSET', KEYS[1], 'status', 'running')
end
redis.call('HSET', KEYS[1], 'resumed_at', ARGV[1], 'resumed_by', ARGV[2], 'resume_recorded', '0')
redis.call('HDEL', KEYS[1], 'paused_at', 'paused_by', 'paused_reason', 'status_before_pause', 'pause_recorded')
return n
"""

# KEYS: state, parked hash. ARGV: task id, the ready message as JSON.
# 1: parked (the run is paused); 0: not paused - run it.
_PARK = """
if redis.call('HEXISTS', KEYS[1], 'paused_at') == 0 then return 0 end
redis.call('HSET', KEYS[2], ARGV[1], ARGV[2])
return 1
"""


class PauseError(Exception):
    """The run cannot be paused or resumed (finished, or not paused)."""


def _key(name: str, workflow_id: str) -> bytes:
    return default_sharding.get_workflow_key(name, workflow_id).encode()


def _index(status: str, workflow_id: str) -> bytes:
    return f"{{shard:{default_sharding.get_shard(workflow_id)}}}:workflows:by_status:{status}".encode()


async def is_paused(redis, workflow_id: str) -> bool:
    return bool(await redis.hexists(_key("state", workflow_id), PAUSED_AT.encode()))


async def pause_run(redis, workflow_id: str, by: str = "", reason: str = "") -> bool:
    """Pause a run. True: paused now; False: it was paused already.
    Raises LookupError (no such run), PauseError (it is not active)."""
    state = _key("state", workflow_id)
    status = await redis.hget(state, b"status")
    if status is None:
        raise LookupError(f"Workflow {workflow_id} not found")
    now = datetime.utcnow()
    result = await redis.eval(_PAUSE, 3, state, _index(status.decode(), workflow_id), _index("paused", workflow_id),
                              now.isoformat(), by or "", reason or "", workflow_id, now.timestamp(),
                              *PAUSABLE)
    if result == -1:
        raise PauseError(f"Only a running run can be paused (this one is {status.decode()})")
    # recorded once: also when the pause before this one stopped between its
    # script and its event (pause_recorded still "0"; C4)
    unrecorded = result == 1 or await redis.hget(state, b"pause_recorded") == b"0"
    await _record(redis, workflow_id, "workflow:paused", {"by": by, "reason": reason}, unrecorded)
    if unrecorded:
        from . import run_guard
        await run_guard.write(redis, workflow_id, [("HSET", state, b"pause_recorded", b"1")])
    return result == 1


async def resume_run(redis, workflow_id: str, by: str = "") -> int:
    """Resume a paused run: parked tasks go back to task:ready, the
    DependencyWorker sends what became ready meanwhile. Returns how many
    parked tasks were sent again. Raises LookupError, PauseError (not paused)."""
    state = _key("state", workflow_id)
    if not await redis.exists(state):
        raise LookupError(f"Workflow {workflow_id} not found")
    now = datetime.utcnow()
    sent = await redis.eval(_RESUME, 5, state, _key("paused:parked", workflow_id),
                            default_sharding.get_stream_key("task:ready", workflow_id).encode(),
                            _index("paused", workflow_id), _index("running", workflow_id),
                            now.isoformat(), by or "", workflow_id, now.timestamp())
    if sent == -1:
        # resumed - unless the resume before this one stopped between its script
        # and what follows it (resume_recorded still "0"; C4): completed now
        if await redis.hget(state, b"resume_recorded") != b"0":
            raise PauseError("The run is not paused")
        sent = 0
    await redis.xadd(default_sharding.get_stream_key("workflow:resume", workflow_id).encode(), {
        b"workflow_id": workflow_id.encode(), b"kind": b"unpause",
        b"timestamp": now.isoformat().encode()})
    await _record(redis, workflow_id, "workflow:resumed", {"by": by, "parked_tasks_sent": sent}, True)
    from . import run_guard
    await run_guard.write(redis, workflow_id, [("HSET", state, b"resume_recorded", b"1")])
    return sent


async def park(redis, workflow_id: str, task_id: str, message: dict) -> bool:
    """For the execution worker: park a task picked up while its run is paused
    (True) - it is sent again on resume. False: not paused, run it."""
    fields = {k: (v.decode() if isinstance(v, bytes) else v if isinstance(v, str) else json.dumps(v))
              for k, v in message.items()}
    return 1 == await redis.eval(_PARK, 2, _key("state", workflow_id), _key("paused:parked", workflow_id),
                                 task_id, json.dumps(fields))


async def _record(redis, workflow_id: str, event: str, data: dict, changed: bool) -> None:
    if not changed:
        return
    from .event_store import EventLevel, EventStore
    from .events import EventType
    await EventStore(redis).store_event(event_type=EventType(event), workflow_id=workflow_id,
                                        level=EventLevel.IMPORTANT, data=data)
