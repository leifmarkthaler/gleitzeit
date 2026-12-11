"""Handler defaults that decide a task's result (audit 0.5.6, R4).

A task that does not set `model` gets the handler's `default_model` from
gleitzeit.yaml; one without `options` its `default_options`; a Python task
runs in the configured mode / container image. These are inputs too: a
replay reused a task after `default_model` or the temperature changed,
though running it again would have used another model.

Each handler says which of its settings count (`BaseHandler.replay_defaults`):
`if_unset` - applies when the task's params do not have that key;
`if_empty` - also when the key is there but null or empty;
`always` - applies to every task. The task worker publishes them per protocol
(DEFAULTS_KEY) and records on each task what it applied (`handler_defaults`).
A replay reuses a task only if what would apply now is what applied then. Runs
recorded before 0.5.8 have no record: not compared.
"""

import json
from typing import Any, Dict, List, Optional

DEFAULTS_KEY = b"{shard:0}:handler:defaults"      # "<protocol>|<worker id>" -> spec (JSON)
FIELD = b"handler_defaults"                       # on the task hash: what it applied (JSON)


def applied(spec: Optional[Dict[str, Any]], params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """What of `spec` applies to a task with these params."""
    if not spec:
        return {}
    params = params if isinstance(params, dict) else {}
    out = {k: v for k, v in (spec.get("if_unset") or {}).items() if k not in params}
    # `if_empty`: also for a key given as null / "" - for a handler that reads
    # `params.get(k) or default` (adversarial audit R03)
    out.update({k: v for k, v in (spec.get("if_empty") or {}).items() if not params.get(k)})
    out.update(spec.get("always") or {})
    return out


def encode(values: Dict[str, Any]) -> bytes:
    return json.dumps(values, sort_keys=True, separators=(",", ":"), default=str).encode()


async def publish(redis, protocol: str, spec: Optional[Dict[str, Any]], worker_id: str = "") -> None:
    """Per worker: workers of one protocol may be configured differently (one
    machine's default_model is not another's) - one entry per protocol let the
    worker started last speak for all (adversarial audit R02)."""
    if spec:
        await redis.hset(DEFAULTS_KEY, f"{protocol}|{worker_id}".encode(), encode(spec))


async def current(redis, protocol: Optional[str]) -> List[Dict[str, Any]]:
    """The specs of the live workers for a protocol (one per distinct
    configuration) - those a task of it may run on now."""
    from .worker_registry import is_alive, worker_type_of
    prefix = f"{protocol or ''}|"
    specs = {}
    for field, raw in (await redis.hgetall(DEFAULTS_KEY)).items():
        name = field.decode() if isinstance(field, bytes) else field
        if not name.startswith(prefix):
            continue
        worker = name[len(prefix):]
        if worker and not await is_alive(redis, worker_type_of(worker), worker):
            continue                                  # its worker is gone - not where a task runs now
        specs[raw if isinstance(raw, bytes) else raw.encode()] = json.loads(raw)
    return list(specs.values())


async def difference(redis, protocol: Optional[str], params: Optional[Dict[str, Any]],
                     recorded: Optional[bytes]) -> Optional[str]:
    """Why a task completed with `recorded` defaults would not be the same now -
    None if it would (or nothing was recorded: before 0.5.8)."""
    if recorded is None:
        return None
    then = json.loads(recorded) if recorded else {}
    specs = await current(redis, protocol)
    if not specs:
        return "its handler's current defaults are not known" if then else None
    nows = {encode(applied(spec, params)) for spec in specs}
    if len(nows) > 1:
        # the task would get other defaults depending on the worker it lands on
        return "workers of its protocol run with different handler defaults - not reused"
    now = json.loads(nows.pop())
    if now == then:
        return None
    keys = sorted(k for k in set(now) | set(then) if now.get(k) != then.get(k))
    return "a handler default from gleitzeit.yaml differs: " + ", ".join(keys)
