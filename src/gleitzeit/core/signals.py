"""Delivering a signal to a run - one implementation for `signal/send` tasks
(TaskExecutionWorker) and for signals sent from outside (API, CLI: a person
approving a step, another system).

The SignalWorker picks it up: the run's signal stream, the registry entry
(with a TTL, so orphaned signals expire) and the announce index it reads.
"""

import json
import re
from datetime import datetime
from typing import Any, Dict, Optional

from .sharding import default_sharding
from .run_guard import RUN_CLOSED

SIGNALS_ANNOUNCED = "signal:announced"
DEFAULT_REGISTRY_TTL = 3600
SENT_TTL = 7 * 24 * 3600          # how long a task's "sent" mark is kept (a re-run comes within minutes)
NAME = re.compile(r"^[A-Za-z0-9_.:\-]{1,200}$")


def valid_name(name) -> bool:
    """A signal name - one rule for the API, `signal/send` and `signal/wait*`
    tasks (identifier review G3, G7). fullmatch: `$` also matches before a
    final newline."""
    return isinstance(name, str) and NAME.fullmatch(name) is not None


def name_problems(method: str, params) -> list:
    """Problems with a signal task's names, at validation. A name taken from a
    reference (`${...}`) is checked when it is resolved (the handler)."""
    if not isinstance(params, dict):
        return []
    if method in ("signal/wait", "signal/send", "signal/broadcast"):
        names = [params.get("signal_name")]
    elif method in ("signal/wait_any", "signal/wait_all"):
        names = params.get("signal_names") if isinstance(params.get("signal_names"), list) else []
    else:
        return []
    return [f"signal name {n!r}: letters, digits, . _ : - (1-200)" for n in names
            if n is not None                                  # missing: a required parameter
            and not (isinstance(n, str) and "${" in n) and not valid_name(n)]

# Once per key: the mark and the stream entry together (both in the target
# run's hash slot). A signal/send task that ran again - its worker died after
# sending and before the task's status was written - finds the mark and sends
# nothing a second time.
# KEYS: the mark ('' key: no idempotency key), the target's signal stream, the
# target run's state - a run gone or archived gets nothing: 'closed' (its
# mailbox was created again after the purge: criterion R5). ARGV: mark TTL,
# then the entry's fields.
_DELIVER_ONCE = RUN_CLOSED + """
if run_closed(KEYS[3]) then return 'closed' end
if ARGV[1] == '0' then return redis.call('XADD', KEYS[2], '*', unpack(ARGV, 2)) end
if redis.call('EXISTS', KEYS[1]) == 1 then return false end
-- no mark: the entry may be in the mailbox already - a send whose script failed
-- after the entry and before the mark (Lua does not roll back; C4): found by its
-- key, marked, not sent twice
local recent = redis.call('XREVRANGE', KEYS[2], '+', '-', 'COUNT', 1000)
for _, entry in ipairs(recent) do
  local f = entry[2]
  for i = 1, #f, 2 do
    if f[i] == 'once' and f[i + 1] == KEYS[1] then
      redis.call('SET', KEYS[1], entry[1], 'EX', tonumber(ARGV[1]))
      return false
    end
  end
end
local id = redis.call('XADD', KEYS[2], '*', 'once', KEYS[1], unpack(ARGV, 2))
redis.call('SET', KEYS[1], id, 'EX', tonumber(ARGV[1]))
return id
"""


def sent_key(target_workflow: str, once: str) -> str:
    return default_sharding.get_workflow_key(f"signal:sent:{once}", target_workflow)


async def deliver(redis, target_workflow: str, name: str, payload: Optional[Dict[str, Any]] = None,
                  sender: str = "", registry_ttl: int = DEFAULT_REGISTRY_TTL,
                  once: Optional[str] = None) -> Optional[str]:
    """Deliver signal `name` to a run; returns the stream entry id.

    `once`: an idempotency key (a signal/send task: its run and task id) -
    delivered at most once per key and target; a second delivery returns None.
    The registry entry and the announcement are written either way (they are
    idempotent): a worker that died after the stream entry and before them
    completes them when the task runs again."""
    fields = {
        b"signal": name.encode(),
        b"payload": json.dumps(payload or {}).encode(),
        b"sender_workflow": (sender or "").encode(),
        b"timestamp": datetime.utcnow().isoformat().encode(),
    }
    stream = default_sharding.get_workflow_key("signals", target_workflow).encode()
    state = default_sharding.get_workflow_key("state", target_workflow).encode()
    mark = sent_key(target_workflow, once or "-").encode()
    entry = await redis.eval(_DELIVER_ONCE, 3, mark, stream, state, SENT_TTL if once is not None else 0,
                             *[x for kv in fields.items() for x in kv])
    if entry in (b"closed", "closed"):
        from . import run_guard
        await run_guard.refused(redis, "signal_send", target_workflow, "gone or archived")
        return None
    registry_entry_key = f"signal:registry:{target_workflow}:{name}"
    await redis.setex(registry_entry_key, registry_ttl, "1")
    await redis.sadd(SIGNALS_ANNOUNCED, registry_entry_key)
    if entry is None:
        return None
    return entry.decode() if isinstance(entry, bytes) else entry
