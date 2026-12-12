"""Fault injection into Lua scripts - for tests only (criterion C4).

`inject(client, script, k)` makes the given script fail right after its k-th
write command (Redis does not roll back a script's earlier writes - the state
such a failure leaves is what recovery has to handle). It rewrites the script
text on its way to Redis in this test's client: every `redis.call(` goes
through a counter. Nothing in src/ knows about it - it cannot be switched on
in production - and it refuses a Redis not designated for tests.

`positions(client, script, scenario)` runs a scenario with k = 1, 2, ... until
a run passes without the injection firing: every write position the scenario
reaches, each in a fresh scenario."""

import contextlib

WRITES = ("SET", "SETEX", "HSET", "HSETNX", "HDEL", "HINCRBY", "SADD", "SREM", "ZADD", "ZREM",
          "ZREMRANGEBYSCORE", "XADD", "XDEL", "XTRIM", "DEL", "RPUSH", "LPUSH", "LSET", "LREM", "INCR",
          "INCRBY", "EXPIRE", "PEXPIRE")
MARK = "gz-injected-fault"

_PRELUDE = """
local __gz_k = %d
local __gz_n = 0
local __gz_w = {%s}
local function __gz_call(cmd, ...)
  local r = redis.call(cmd, ...)
  if __gz_w[string.upper(cmd)] then
    __gz_n = __gz_n + 1
    if __gz_n == __gz_k then error('%s after write ' .. __gz_k) end
  end
  return r
end
"""


def rewrite(script: str, k: int) -> str:
    body = script.replace("redis.call(", "__gz_call(")
    table = ", ".join(f"{w}=true" for w in WRITES)
    return _PRELUDE % (k, table, MARK) + body


class Injection:
    def __init__(self):
        self.fired = False


@contextlib.asynccontextmanager
async def inject(client, script: str, k: int):
    """While inside: `script` fails after its k-th write (each call of it)."""
    from conftest import _redis_designated
    if _redis_designated() is not True:                 # the marker in database 0 (conftest.py)
        raise RuntimeError("fault injection only into a Redis designated for tests")
    real = client.eval
    state = Injection()

    def chosen(text):
        return script(text) if callable(script) else text == script

    async def evaluating(text, numkeys, *args):
        if isinstance(text, bytes):
            text = text.decode()
        if chosen(text):
            try:
                return await real(rewrite(text, k), numkeys, *args)
            except Exception as e:
                if MARK in str(e):
                    state.fired = True
                raise
        return await real(text, numkeys, *args)
    client.eval = evaluating
    try:
        yield state
    finally:
        client.eval = real


async def positions(client, script: str, scenario, limit: int = 60):
    """Run `scenario(k, injection_context)` for k = 1, 2, ... until the
    injection does not fire. Returns how many write positions were covered.
    `scenario` sets up its own fresh state, runs the operation inside the
    context it is given, then recovers and checks."""
    for k in range(1, limit):
        fired = await scenario(k, lambda: inject(client, script, k))
        if not fired:
            return k - 1
    raise AssertionError("the injection still fires after %d positions" % limit)


VOLATILE = ("timestamp", "time", "since", "started_at", "completed_at", "failed_at", "updated_at",
            "loaded_at", "cancelled_at", "queued_at", "finished_at", "signal_received_at", "sealed_at",
            "anchored_at", "executed_at", "last_attempt_at", "wake_time", "created_at", "fired_at")


def _clean(fields: dict) -> dict:
    return {k: v for k, v in fields.items()
            if not any(k.decode().endswith(x) for x in VOLATILE)}


async def state_of(client) -> dict:
    """Everything in the test database, without what differs between two clean
    runs anyway (times, stream entry ids): what recovery must reproduce."""
    out = {}
    for key in sorted(await client.keys("*")):
        kind = (await client.type(key)).decode()
        if kind == "hash":
            out[key] = ("hash", _clean(await client.hgetall(key)))
        elif kind == "set":
            out[key] = ("set", await client.smembers(key))
        elif kind == "zset":
            out[key] = ("zset", sorted(await client.zrange(key, 0, -1)))
        elif kind == "list":
            out[key] = ("list", await client.lrange(key, 0, -1))
        elif kind == "string":
            out[key] = ("string", await client.get(key))
        elif kind == "stream":
            # at-least-once: a message added again by a redelivery is a duplicate
            # its consumer counts once - the set of distinct entries is the state
            entries = {tuple(sorted(_clean(f).items())) for _, f in await client.xrange(key)}
            out[key] = ("stream", sorted(entries))
    return out


def _subst(text: str) -> str:
    import re
    text = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<id>", text)
    text = re.sub(r"\b\d{13}-\d+\b", "<sid>", text)
    text = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+", "<t>", text)
    text = re.sub(r"exec_[0-9a-f]{12}", "<exec>", text)
    text = re.sub(r"evt_[0-9a-f]{12}", "<event>", text)
    text = re.sub(r"\b[0-9a-f]{64}\b", "<digest>", text)          # addresses over content with generated ids
    text = re.sub(r"\b1\d{9}(\.\d+)?\b", "<epoch>", text)
    return text


def _canon(value, ordered=False):
    """Generated ids and times replaced first, then sorted - two clean runs
    with different ids give the same text."""
    if isinstance(value, (bytes, str)):
        return _subst(value.decode("utf-8", "replace") if isinstance(value, bytes) else value)
    if isinstance(value, dict):
        return "{" + ", ".join(sorted(f"{_canon(k)}: {_canon(v)}" for k, v in value.items())) + "}"
    if isinstance(value, (set, frozenset)):
        return "{" + ", ".join(sorted(_canon(v) for v in value)) + "}"
    if isinstance(value, (list, tuple)):
        items = [_canon(v) for v in value]
        return "[" + ", ".join(items if ordered else sorted(items)) + "]"
    return _subst(repr(value))


def _normal(state: dict) -> str:
    """What differs between two clean runs anyway: generated ids, stream entry
    ids, times. Lists (attempt records, the commit chain) keep their order."""
    out = []
    for key, (kind, value) in state.items():
        out.append(f"{_canon(key)} {kind} {_canon(value, ordered=(kind == 'list'))}")
    return "\n".join(sorted(out))


async def redelivery_equivalent(client, script: str, setup, operation, normalize=None, limit: int = 40,
                                again=None):
    """For every write position k of `script` reached by `operation`: a fresh
    `setup()`, the operation failing after write k, the operation delivered
    again - the state equals that of a clean run (setup, operation once).
    Returns the positions covered; raises with the first that differs."""
    normalize = normalize or _normal
    again = again or operation
    await client.flushdb()
    await setup()
    await operation()
    clean = normalize(await state_of(client))
    for k in range(1, limit):
        await client.flushdb()
        await setup()
        async with inject(client, script, k) as inj:
            try:
                await operation()
            except Exception as e:
                if MARK not in str(e):
                    raise
        if not inj.fired:
            return k - 1
        await again()                                # delivered again
        got = normalize(await state_of(client))
        if got != clean:
            import difflib
            diff = "\n".join(list(difflib.unified_diff(clean.split("\n"), got.split("\n"), lineterm=""))[:40])
            raise AssertionError(f"after a failure at write {k}, delivering again differs:\n{diff}")
    raise AssertionError("the injection still fires after %d positions" % limit)
