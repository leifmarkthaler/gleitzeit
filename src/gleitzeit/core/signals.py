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

SIGNALS_ANNOUNCED = "signal:announced"
DEFAULT_REGISTRY_TTL = 3600
NAME = re.compile(r"^[A-Za-z0-9_.:\-]{1,200}$")


async def deliver(redis, target_workflow: str, name: str, payload: Optional[Dict[str, Any]] = None,
                  sender: str = "", registry_ttl: int = DEFAULT_REGISTRY_TTL) -> str:
    """Deliver signal `name` to a run; returns the stream entry id."""
    entry = await redis.xadd(
        default_sharding.get_workflow_key("signals", target_workflow).encode(),
        {
            b"signal": name.encode(),
            b"payload": json.dumps(payload or {}).encode(),
            b"sender_workflow": (sender or "").encode(),
            b"timestamp": datetime.utcnow().isoformat().encode(),
        })
    registry_entry_key = f"signal:registry:{target_workflow}:{name}"
    await redis.setex(registry_entry_key, registry_ttl, "1")
    await redis.sadd(SIGNALS_ANNOUNCED, registry_entry_key)
    return entry.decode() if isinstance(entry, bytes) else entry
