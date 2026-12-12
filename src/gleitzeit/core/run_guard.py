"""Run-scoped writes only to a run that exists (0.5.9; independent acceptance
criteria R1, R2, R5).

Once a run is archived and purged its keys are gone. A writer that arrives late
- a task finishing on a worker that was frozen, a retry, a timer, a signal, a
reconciliation pass - used to write its keys again: orphan keys of a run that
no longer exists, a task hash, an index entry. Every run-scoped write now
checks, in the same script as its write, that the run's state hash exists and
that the run is not committed to the archive (`archived_fence`); else it writes
nothing and the caller records the outcome ("gone" / "archived").

Only explicit run creation (core/run_ids.claim: create-if-absent) creates the
state; nothing else can, because every other write requires it to exist.

Two forms:
- `RUN_CLOSED` - a Lua function for the scripts that already do one atomic step
  (completion, failure counting, retries, signals, timers, commits): their
  first line refuses an absent or archived run.
- `write(redis, workflow_id, ops)` - plain writes made atomic with the check:
  HSET, HDEL, HINCRBY, SADD, SREM, ZADD, ZREM, RPUSH, LSET, DEL, EXPIRE, SET,
  XADD in the run's hash slot, in one script.

Eligible states: unless a caller names statuses (`allow`), any state that
exists and is not archived - a finished run is still written to (its seal,
checks, late bookkeeping until it is archived).
"""

import json
import logging
from typing import Iterable, List, Optional, Sequence, Tuple

from .sharding import default_sharding

logger = logging.getLogger(__name__)

# A Lua function for scripts: run_closed(<the run's state key>) is false for a
# run that exists and is not archived, else "gone" / "archived".
RUN_CLOSED = """
local function run_closed(state)
  if redis.call('TYPE', state)['ok'] ~= 'hash' then return 'gone' end
  if redis.call('HEXISTS', state, 'archived_fence') == 1 then return 'archived' end
  return false
end
"""

# Key types checked before a script's first write (C2, C4): a wrongly typed key
# is the one realistic way a script fails after it has written (Redis checks
# memory only before a script's first write) - refused before anything changes.
# typed(KEYS[1], 'set', KEYS[2], 'hash', ...) - each key of that type or absent.
TYPED = """
local function typed(...)
  local spec = {...}
  for i = 1, #spec, 2 do
    local t = redis.call('TYPE', spec[i])['ok']
    if t ~= 'none' and t ~= spec[i + 1] then
      return redis.error_reply('WRONGTYPE ' .. spec[i] .. ' is a ' .. t .. ', expected ' .. spec[i + 1])
    end
  end
  return false
end
"""

LATE_WRITES = b"{shard:0}:runs:late_writes"      # refused writes, by kind (metrics; not run-scoped)

_WRITE = RUN_CLOSED + """
local closed = run_closed(KEYS[1])
if closed then return closed end
if ARGV[1] ~= '' then
  local status = redis.call('HGET', KEYS[1], 'status')
  local ok = false
  for s in string.gmatch(ARGV[1], '[^,]+') do if s == status then ok = true end end
  if not ok then return 'status:' .. tostring(status) end
end
local shape = cjson.decode(ARGV[2])
local a = 3
for _, op in ipairs(shape) do
  local args = {}
  for i = 1, op[3] do args[i] = ARGV[a + i - 1] end
  a = a + op[3]
  redis.call(op[1], KEYS[op[2]], unpack(args))
end
return ''
"""

ALLOWED = {"HSET", "HDEL", "HINCRBY", "HSETNX", "SADD", "SREM", "ZADD", "ZREM", "RPUSH", "LPUSH",
           "LSET", "DEL", "EXPIRE", "SET", "XADD", "LTRIM"}

Op = Tuple  # (command, key, *args)


class RunClosed(Exception):
    """The run does not exist (purged, never created) or is archived."""

    def __init__(self, workflow_id: str, why: str):
        super().__init__(f"run {workflow_id} is {why} - nothing written")
        self.workflow_id, self.why = workflow_id, why


def state_key(workflow_id: str) -> str:
    return default_sharding.get_workflow_key("state", workflow_id)


def _b(v) -> bytes:
    if isinstance(v, bytes):
        return v
    return str(v).encode() if not isinstance(v, str) else v.encode()


async def write(redis, workflow_id: str, ops: Sequence[Op], allow: Optional[Iterable[str]] = None,
                strict: bool = False, kind: str = "write") -> Optional[str]:
    """Run `ops` atomically if the run exists and is not archived (and its
    status is in `allow`). Returns None if written, else why not ("gone",
    "archived", "status:<s>") - a refusal of a closed run is recorded under
    `kind`; `strict`: raise RunClosed instead. Every key must be in the run's
    hash slot."""
    if not ops:
        return None
    keys: List[bytes] = [_b(state_key(workflow_id))]
    index = {keys[0]: 1}
    shape, args = [], []
    for op in ops:
        cmd, key, *rest = op
        cmd = cmd.upper()
        if cmd not in ALLOWED:
            raise ValueError(f"run_guard.write: {cmd} is not supported")
        k = _b(key)
        if k not in index:
            keys.append(k)
            index[k] = len(keys)
        shape.append([cmd, index[k], len(rest)])
        args += [_b(x) for x in rest]
    why = await redis.eval(_WRITE, len(keys), *keys, ",".join(allow or []), json.dumps(shape), *args)
    why = why.decode() if isinstance(why, bytes) else why
    if not why:
        return None
    if why in ("gone", "archived"):
        await refused(redis, kind, workflow_id, why)
    else:
        logger.info(f"Not written to run {workflow_id}: it is {why}")
    if strict:
        raise RunClosed(workflow_id, why)
    return why


async def refused(redis, kind: str, workflow_id: str, why: str) -> None:
    """Record a write refused because the run is closed: a log line and a
    counter per kind (GET /system/... and tests read it)."""
    logger.warning(f"{kind}: run {workflow_id} is {why} - nothing written")
    try:
        await redis.hincrby(LATE_WRITES, f"{kind}:{why}".encode(), 1)
    except Exception:
        pass


def hset(key, mapping: dict) -> Op:
    """An HSET op from a mapping."""
    flat = []
    for k, v in mapping.items():
        flat += [k, v]
    return ("HSET", key, *flat)


class RunWriter:
    """The write calls of a Redis client (hset, hsetnx, hincrby, sadd, zadd,
    xadd, and a pipeline), each one guarded script for one run: a call for a
    run that is gone or archived writes nothing and records why. A pipeline's
    calls run as one guarded write when it executes."""

    def __init__(self, redis, workflow_id: str, kind: str = "write"):
        self.redis, self.workflow_id, self.kind = redis, workflow_id, kind
        self._ops: Optional[List[Op]] = None

    async def _do(self, ops: List[Op]) -> int:
        if self._ops is not None:                 # inside a pipeline: collected
            self._ops.extend(ops)
            return 0
        return 0 if await write(self.redis, self.workflow_id, ops, kind=self.kind) else 1

    def _queue(self, ops: List[Op]):
        """A pipeline call: queued (not awaited), like redis-py's."""
        self._ops.extend(ops)
        return self

    def hset(self, key, field=None, value=None, mapping=None):
        flat = dict(mapping or {})
        if field is not None:
            flat[field] = value
        return self._call([hset(key, flat)])

    def hsetnx(self, key, field, value):
        return self._call([("HSETNX", key, field, value)])

    def hincrby(self, key, field, amount=1):
        return self._call([("HINCRBY", key, field, amount)])

    def sadd(self, key, *members):
        return self._call([("SADD", key, *members)])

    def zadd(self, key, mapping: dict, nx: bool = False):
        flat = []
        for member, score in mapping.items():
            flat += [repr(float(score)), member]
        return self._call([("ZADD", key, *(["NX"] if nx else []), *flat)])

    def xadd(self, key, fields: dict, maxlen=None, approximate: bool = True):
        flat = []
        for k, v in fields.items():
            flat += [k, v]
        trim = ["MAXLEN", "~" if approximate else "=", maxlen] if maxlen else []
        return self._call([("XADD", key, *trim, "*", *flat)])

    def _call(self, ops):
        if self._ops is not None:
            return self._queue(ops)
        return self._do(ops)

    def pipeline(self, transaction: bool = True) -> "RunWriter":
        pipe = RunWriter(self.redis, self.workflow_id, self.kind)
        pipe._ops = []
        return pipe

    async def execute(self) -> int:
        ops, self._ops = self._ops or [], None
        return await self._do(ops)
