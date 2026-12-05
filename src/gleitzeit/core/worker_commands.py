"""
Commands to individual workers (stop / restart / reload), by exact worker id.

A command is a short-lived Redis key the worker checks on every heartbeat; the
worker then shuts itself down (or reloads) cleanly. So the sender never kills
processes itself, and it works wherever the worker runs (native, Docker, another
machine).

- stop:    the worker exits with EXIT_STOPPED; `gleitzeit serve` does not restart it
- restart: the worker exits normally; `gleitzeit serve` starts it again
- reload:  the worker reloads its configuration
"""

import json
import time
from typing import Any, Dict, Optional
from .worker_registry import list_workers

COMMANDS = ("stop", "restart", "reload")

# Exit code of a worker stopped on request (the supervisor doesn't restart it)
EXIT_STOPPED = 3

# Stopping these would take down what the stop was sent through
NOT_STOPPABLE = {"api", "ui"}

COMMAND_TTL = 60


def command_key(worker_id: str) -> str:
    return f"{{shard:0}}:worker:command:{worker_id}"


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else (value or "")


async def find_worker(redis, worker_id: str) -> Optional[Dict[str, str]]:
    """The registry entry of the worker with this id, or None. Without the
    machine part (`timer-0` for `timer-0@host`) it matches if only one
    machine has such a worker; ValueError if several do."""
    if not worker_id:
        return None
    workers = await list_workers(redis)
    exact = next((w for w in workers if w.get("worker_id") == worker_id), None)
    if exact or "@" in worker_id:
        return exact
    matches = [w for w in workers if (w.get("worker_id") or "").split("@", 1)[0] == worker_id]
    if len(matches) > 1:
        raise ValueError(f"'{worker_id}' runs on several machines: "
                         f"{', '.join(sorted(w['worker_id'] for w in matches))} - give the full id")
    return matches[0] if matches else None


async def send_worker_command(redis, worker_id: str, command: str,
                              reason: Optional[str] = None) -> Dict[str, Any]:
    """Send a command to one registered worker.

    Raises LookupError for an unknown worker id, ValueError for a command that
    is not allowed (unknown command, stopping the API or UI).
    """
    if command not in COMMANDS:
        raise ValueError(f"Unknown command '{command}' (allowed: {', '.join(COMMANDS)})")
    worker = await find_worker(redis, worker_id)
    if not worker:
        raise LookupError(f"Worker '{worker_id}' not found")
    worker_type = worker.get("worker_type", "")
    if command == "stop" and worker_type in NOT_STOPPABLE:
        raise ValueError(f"The {worker_type} worker can't be stopped this way - use `gleitzeit stop`")

    payload = {"command": command, "timestamp": time.time(),
               "reason": reason or f"{command} requested"}
    worker_id = worker.get("worker_id") or worker_id          # the full id (with the machine)
    await redis.setex(command_key(worker_id).encode(), COMMAND_TTL, json.dumps(payload))
    return {"worker_id": worker_id, "worker_type": worker_type, "command": command,
            "status": "sent", "reason": payload["reason"], "timestamp": payload["timestamp"]}
