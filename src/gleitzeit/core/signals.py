"""Delivering a signal to a run - one implementation for `signal/send` tasks
(TaskExecutionWorker) and for signals sent from outside (API, CLI: a person
approving a step, another system).

The SignalWorker picks it up: the run's signal stream, the registry entry
(with a TTL, so orphaned signals expire) and the announce index it reads.
"""

import json
import re
import time
from datetime import datetime
from typing import Any, Dict, Optional

from .sharding import default_sharding

SIGNALS_ANNOUNCED = "signal:announced"
DEFAULT_REGISTRY_TTL = 3600
SENT_TTL = 7 * 24 * 3600          # how long a task's "sent" mark is kept (a re-run comes within minutes)
NAME = re.compile(r"^[A-Za-z0-9_.:\-]{1,200}$")

# Once per key: the mark and the stream entry together (both in the target
# run's hash slot). A signal/send task that ran again - its worker died after
# sending and before the task's status was written - finds the mark and sends
# nothing a second time.
_DELIVER_ONCE = """
if redis.call('EXISTS', KEYS[1]) == 1 then return false end
local id = redis.call('XADD', KEYS[2], '*', unpack(ARGV, 2))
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
        # the signal's own expiry: the registry entry expires after `registry_ttl`, the
        # mailbox entry stays - a later wait must not receive it (GPT-89)
        b"expires_at": f"{time.time() + registry_ttl:.3f}".encode(),
    }
    stream = default_sharding.get_workflow_key("signals", target_workflow).encode()
    if once is None:
        entry = await redis.xadd(stream, fields)
    else:
        entry = await redis.eval(_DELIVER_ONCE, 2, sent_key(target_workflow, once).encode(), stream,
                                 SENT_TTL, *[x for kv in fields.items() for x in kv])
    registry_entry_key = f"signal:registry:{target_workflow}:{name}"
    if not await redis.exists(registry_entry_key):
        # re-announcing a name whose registry entry expired: entries of it written by v0.5.9
        # (no expiry of their own) expired with it - never let one win over this payload (GPT-127)
        await drop_unexpiring(redis, target_workflow, name, keep=entry)
    await redis.setex(registry_entry_key, registry_ttl, "1")
    await redis.sadd(SIGNALS_ANNOUNCED, registry_entry_key)
    if entry is None:
        return None
    return entry.decode() if isinstance(entry, bytes) else entry


def expired(data: Dict[bytes, bytes], now: Optional[float] = None) -> bool:
    """A mailbox entry past its own expiry (entries written before 0.5.9.1 have none: never)."""
    raw = data.get(b"expires_at")
    if not raw:
        return False
    try:
        return float(raw) <= (time.time() if now is None else now)
    except ValueError:
        return False


async def drop_unexpiring(redis, workflow_id: str, name: str, keep=None) -> int:
    """Remove the mailbox entries of `name` that carry no expiry (written by v0.5.9) - called
    when the name's registry entry is gone: under v0.5.9's rules they expired with it (GPT-127).
    A still-announced old entry is not touched and is delivered as before. Returns how many."""
    stream = default_sharding.get_workflow_key("signals", workflow_id).encode()
    keep = keep.encode() if isinstance(keep, str) else keep
    old = [mid for mid, data in await redis.xrange(stream, count=1000)
           if mid != keep and data.get(b"signal", b"").decode() == name and not data.get(b"expires_at")]
    if old:
        await redis.xdel(stream, *old)
    return len(old)
