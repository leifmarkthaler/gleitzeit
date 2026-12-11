"""Handler defaults that decide a task's result (audit 0.5.6, R4).

A task that does not set `model` gets the handler's `default_model` from
gleitzeit.yaml; one without `options` its `default_options`; a Python task
runs in the configured mode / container image. These are inputs too: a
replay reused a task after `default_model` or the temperature changed,
though running it again would have used another model.

Each handler says which of its settings count (`BaseHandler.replay_defaults`):
`if_unset` - applies when the task's params do not have that key;
`always` - applies to every task. The task worker publishes them per protocol
(DEFAULTS_KEY) and records on each task what it applied (`handler_defaults`).
A replay reuses a task only if what would apply now is what applied then. Runs
recorded before 0.5.8 have no record: not compared.
"""

import json
from typing import Any, Dict, Optional

DEFAULTS_KEY = b"{shard:0}:handler:defaults"      # protocol -> spec (JSON)
FIELD = b"handler_defaults"                       # on the task hash: what it applied (JSON)


def applied(spec: Optional[Dict[str, Any]], params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """What of `spec` applies to a task with these params."""
    if not spec:
        return {}
    params = params if isinstance(params, dict) else {}
    out = {k: v for k, v in (spec.get("if_unset") or {}).items() if k not in params}
    out.update(spec.get("always") or {})
    return out


def encode(values: Dict[str, Any]) -> bytes:
    return json.dumps(values, sort_keys=True, separators=(",", ":"), default=str).encode()


async def publish(redis, protocol: str, spec: Optional[Dict[str, Any]]) -> None:
    if spec:
        await redis.hset(DEFAULTS_KEY, protocol.encode(), encode(spec))


async def current(redis, protocol: Optional[str]) -> Optional[Dict[str, Any]]:
    raw = await redis.hget(DEFAULTS_KEY, (protocol or "").encode())
    return json.loads(raw) if raw else None


async def difference(redis, protocol: Optional[str], params: Optional[Dict[str, Any]],
                     recorded: Optional[bytes]) -> Optional[str]:
    """Why a task completed with `recorded` defaults would not be the same now -
    None if it would (or nothing was recorded: before 0.5.8)."""
    if recorded is None:
        return None
    then = json.loads(recorded) if recorded else {}
    spec = await current(redis, protocol)
    if spec is None:
        return "its handler's current defaults are not known" if then else None
    now = applied(spec, params)
    if now == then:
        return None
    keys = sorted(k for k in set(now) | set(then) if now.get(k) != then.get(k))
    return "a handler default from gleitzeit.yaml differs: " + ", ".join(keys)
