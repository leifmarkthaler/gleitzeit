"""The archive protocol (0.5.9): a run leaves Redis only through one fenced,
atomic decision - and an archiver that lost its ownership can neither make that
decision nor delete anything, even if it resumes later.

Phases of one run (docs/features/archive.md, independent review
2026-12-12-archive-lease-fencing.md):

    acquire     lease + fencing token: one script on the run's hash slot - the
                fence (INCR, never reused) is the archiver's identity
    stage       blobs, graph objects, seals, task index; the manifest under its
                own digest (manifests/sha256/<hex>.json) - all content-addressed,
                nothing authoritative yet; the lease is renewed meanwhile
    commit      one script: holder, fence, run finished, the finish generation
                that was checked, not archived yet, no resume requested - then
                the state transition to archived (the tombstone names fence and
                manifest digest) is the FIRST write; what follows is derivable
                from it (purge set, lock release) and repaired by recover()
    publish     the archive pointer archived/<id>.json, created once from the
                tombstone's digest, read back: the same digest - done (or a
                repeat); another - ArchiveIntegrityError, nothing deleted
    purge       only for a committed run whose read-back pointer and manifest
                match; idempotent; cross-slot entries first, the run's own slot
                last, its state hash in the final script

Lua scripts do not roll back: every script checks all it can fail on (key
types, values) before its first write, and its later writes are repairable.
Redis failover with asynchronous replication is not covered (stated in
docs/guarantees.md).
"""

import asyncio
import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional

from .sharding import default_sharding

logger = logging.getLogger(__name__)

POINTER_FORMAT = 1


def lock_key(wf: str) -> str:
    return f"{{shard:{default_sharding.get_shard(wf)}}}:archive:lock:{wf}"


def fence_key(wf: str) -> str:
    return f"{{shard:{default_sharding.get_shard(wf)}}}:archive:fence:{wf}"


# runs kept in Redis because their archive was found incomplete before purging
# (their state carries `archive_problem`); read by `gleitzeit doctor`
ARCHIVE_PROBLEMS = b"{shard:0}:archive:problems"


def deadline_key(wf: str) -> str:
    """The current archiver's hard deadline (epoch ms, Redis TIME) - set when the
    lease is taken; the commit refuses at or past it (C6, independent validation A3)."""
    return f"{{shard:{default_sharding.get_shard(wf)}}}:archive:deadline:{wf}"


def state_key(wf: str) -> str:
    return default_sharding.get_workflow_key("state", wf)


def purge_key(shard: int) -> str:
    """Committed runs not purged yet, per shard (derivable from the tombstones)."""
    return f"{{shard:{shard}}}:archive:purge"


def _finished_csv() -> str:
    from .statuses import WORKFLOW_FINAL
    return ",".join(sorted(WORKFLOW_FINAL))


# ---------------------------------------------------------------- scripts

# A key of an unexpected type is refused before any write (amendment D1).
_TYPES = """
local function kind(k) return redis.call('TYPE', k)['ok'] end
local function want(k, allowed)
  local t = kind(k)
  for a in string.gmatch(allowed, '[^,]+') do if t == a then return true end end
  return false
end
"""

# Redis's clock in ms - every time the protocol compares is the server's.
_NOW = """
local function now_ms() local t = redis.call('TIME') return tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000) end
"""

# KEYS: lock, fence, state, deadline. ARGV: token, lease ms, max ms (the hard deadline).
# >0 the fence; 0 held by another; -3 committed already; -5 no run state; -10 key type.
# Writes: the fence (INCR), the lock, the deadline - a failure after the first
# leaves a higher fence and no lock: harmless (fences only grow), retried.
_ACQUIRE = _TYPES + _NOW + """
if not want(KEYS[1], 'string,none') or not want(KEYS[2], 'string,none') or not want(KEYS[4], 'string,none') then
  return -10
end
if kind(KEYS[3]) ~= 'hash' then return -5 end
if redis.call('HEXISTS', KEYS[3], 'archived_fence') == 1 then return -3 end
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
local f = redis.call('INCR', KEYS[2])
local lease = math.min(tonumber(ARGV[2]), tonumber(ARGV[3]))
redis.call('SET', KEYS[1], ARGV[1] .. '|' .. f, 'PX', lease)
redis.call('SET', KEYS[4], tostring(now_ms() + tonumber(ARGV[3])), 'PX', tonumber(ARGV[3]) + tonumber(ARGV[2]))
return f
"""

# KEYS: lock, deadline. ARGV: holder value, lease ms. 1 renewed - never past
# the hard deadline (capped to the time left); 0 not the holder any more, or the
# deadline reached.
_RENEW = _NOW + """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
local deadline = tonumber(redis.call('GET', KEYS[2]) or '0')
local left = deadline - now_ms()
if left <= 0 then return 0 end
return redis.call('PEXPIRE', KEYS[1], math.min(tonumber(ARGV[2]), left))
"""

# KEYS: lock. ARGV: holder value. Release only while it is still this holder's.
_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""

# The archival decision. KEYS: lock, fence, state, purge set, deadline.
# ARGV: holder value, fence, checked finish generation, manifest digest, run id,
#       finished statuses (comma), fail_after (tests: raise after that write; 0 never).
# 1 committed; -1 not the holder; -2 fenced out; -3 committed already; -4 the run
# changed (not finished, another finish generation, a resume requested);
# -5 no run state; -6 the hard deadline reached (Redis TIME); -10 key type;
# -11 bad digest. Nothing is written unless 1 -
# except after a runtime error past the first write (Lua does not roll back):
# then the state says archived and recover() completes the bookkeeping.
_COMMIT = _TYPES + _NOW + """
if not want(KEYS[1], 'string,none') or not want(KEYS[2], 'string,none') or not want(KEYS[4], 'set,none')
   or not want(KEYS[5], 'string,none') then
  return -10
end
if kind(KEYS[3]) ~= 'hash' then return -5 end
if string.len(ARGV[4]) ~= 71 or not string.match(ARGV[4], '^sha256:[0-9a-f]+$') then return -11 end
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return -1 end
if redis.call('GET', KEYS[2]) ~= ARGV[2] then return -2 end
local deadline = tonumber(redis.call('GET', KEYS[5]) or '0')
if now_ms() >= deadline then return -6 end
local st = redis.call('HMGET', KEYS[3], 'status', 'finish_generation', 'archived_fence', 'resume_requested')
if st[3] then return -3 end
local finished = false
for s in string.gmatch(ARGV[6], '[^,]+') do if s == st[1] then finished = true end end
if not finished or (st[2] or '') ~= ARGV[3] or st[4] then return -4 end
local now = redis.call('TIME')
redis.call('HSET', KEYS[3], 'archived_fence', ARGV[2], 'archived_manifest', ARGV[4],
           'archived_generation', ARGV[3], 'archived_at', now[1] .. '.' .. string.format('%06d', tonumber(now[2])))
if ARGV[7] == '1' then error('injected failure after write 1') end
redis.call('SADD', KEYS[4], ARGV[5])
if ARGV[7] == '2' then error('injected failure after write 2') end
redis.call('DEL', KEYS[1])
return 1
"""

# Delete some of a committed run's own keys. KEYS: state, then the keys.
# ARGV: fence. Only while the state says archived with that fence.
_PURGE_KEYS = """
if redis.call('HGET', KEYS[1], 'archived_fence') ~= ARGV[1] then return -1 end
local n = 0
for i = 2, #KEYS do n = n + redis.call('DEL', KEYS[i]) end
return n
"""

# The last purge step. KEYS: state, purge set, fence counter, lock, then sorted
# sets / sets of the run's slot to leave. ARGV: fence, run id, fail_after.
# The state hash (the tombstone) goes last: until then every step can be repeated.
_PURGE_FINAL = _TYPES + """
local fence = redis.call('HGET', KEYS[1], 'archived_fence')
if not fence then
  if kind(KEYS[1]) == 'none' then redis.call('SREM', KEYS[2], ARGV[2]) return 0 end
  return -1
end
if fence ~= ARGV[1] then return -1 end
for i = 5, #KEYS do
  if not want(KEYS[i], 'zset,set,none') then return -10 end
end
for i = 5, #KEYS do
  if kind(KEYS[i]) == 'zset' then redis.call('ZREM', KEYS[i], ARGV[2]) else redis.call('SREM', KEYS[i], ARGV[2]) end
end
if ARGV[3] == '1' then error('injected failure after the indexes') end
redis.call('DEL', KEYS[3])
redis.call('DEL', KEYS[4])
redis.call('DEL', KEYS[1])
redis.call('SREM', KEYS[2], ARGV[2])
return 1
"""


# ---------------------------------------------------------------- lease

class Lease:
    """An archiver's hold on one run: its fence, renewed in the background while
    it works - only while it is still the holder, never past `max_seconds`.
    `lost` turns true when a renewal fails or the deadline passes; the archiver
    stops at its next phase. Correctness does not depend on renewal: the commit
    checks holder and fence itself."""

    def __init__(self, redis, wf: str, token: str, fence: int, lease_seconds: float, max_seconds: float):
        self.redis, self.wf, self.fence = redis, wf, fence
        self.value = f"{token}|{fence}"
        self.lease_ms = int(lease_seconds * 1000)
        # this process's view of the hard deadline; Redis holds the authoritative
        # one (deadline_key, its own clock) and the commit checks that
        self.deadline = time.monotonic() + max_seconds
        self.lost = False
        self._task: Optional[asyncio.Task] = None

    def expired(self) -> bool:
        return self.lost or time.monotonic() >= self.deadline

    def start(self) -> "Lease":
        self._task = asyncio.ensure_future(self._renew())
        return self

    async def _renew(self):
        interval = self.lease_ms / 3000
        while not self.lost:
            await asyncio.sleep(interval)
            if time.monotonic() >= self.deadline:
                logger.warning(f"Archiving {self.wf}: max_archive_seconds reached - stopping")
                self.lost = True
                return
            try:
                renewed = await asyncio.wait_for(
                    self.redis.eval(_RENEW, 2, lock_key(self.wf), deadline_key(self.wf), self.value, self.lease_ms),
                    timeout=interval)
            except Exception as e:
                logger.warning(f"Archiving {self.wf}: lease renewal failed ({e}) - stopping")
                renewed = 0
            if not renewed:
                self.lost = True

    async def stop(self, release: bool = True):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if release:
            try:
                await self.redis.eval(_RELEASE, 1, lock_key(self.wf), self.value)
            except Exception:
                pass


async def acquire(redis, wf: str, settings: Dict[str, Any], owner: str = "archive") -> Any:
    """A Lease, or the reason none was given: "held", "committed", "gone"."""
    token = f"{owner}:{uuid.uuid4().hex}"
    lease_ms = int(settings["lease_seconds"] * 1000)
    f = await redis.eval(_ACQUIRE, 4, lock_key(wf), fence_key(wf), state_key(wf), deadline_key(wf), token, lease_ms,
                         int(settings["max_archive_seconds"] * 1000))
    if f > 0:
        return Lease(redis, wf, token, int(f), settings["lease_seconds"], settings["max_archive_seconds"]).start()
    return {0: "held", -3: "committed", -5: "gone", -10: "a key of the run has an unexpected type"}.get(f, str(f))


COMMIT_OUTCOMES = {1: "committed", -1: "its lease ran out (another holder, or none) - left to the next round",
                   -6: "its hard deadline (max_archive_seconds) passed - left to the next round",
                   -2: "fenced out - another archiver took the run over",
                   -3: "committed already", -4: "the run changed since it was checked (resumed, finished again)",
                   -5: "the run is gone", -10: "a key of the run has an unexpected type", -11: "bad manifest digest"}


async def commit(redis, lease: Lease, generation: str, digest: str, fail_after: int = 0) -> int:
    shard = default_sharding.get_shard(lease.wf)
    return await redis.eval(_COMMIT, 5, lock_key(lease.wf), fence_key(lease.wf), state_key(lease.wf),
                            purge_key(shard), deadline_key(lease.wf), lease.value, str(lease.fence), generation,
                            digest, lease.wf,
                            _finished_csv(), str(fail_after))


# ---------------------------------------------------------------- publish

async def tombstone(redis, wf: str) -> Optional[Dict[str, str]]:
    """The commit's record in the run's state, or None (not committed / gone)."""
    raw = await redis.hmget(state_key(wf), ["archived_fence", "archived_manifest", "archived_generation",
                                            "archived_at"])
    if raw[0] is None:
        return None
    f, m, g, a = (v.decode() if isinstance(v, bytes) else v for v in raw)
    return {"fence": f, "manifest": m, "generation": g, "archived_at": a}


async def publish(redis, archive, wf: str, rebuild=None) -> Dict[str, Any]:
    """Create the run's pointer from its tombstone and read it back. The
    manifest the tombstone names must be there first; if it is missing (garbage
    collected in a race), it is rebuilt from the still-live run and must have
    the same digest - else nothing is published. Returns the pointer."""
    from .archive import ArchiveIntegrityError
    stone = await tombstone(redis, wf)
    if stone is None:
        raise RuntimeError(f"{wf} is not committed - nothing to publish")
    await ensure_manifest(redis, archive, wf, stone["manifest"], rebuild)
    record = {"format": POINTER_FORMAT, "run_id": wf, "manifest": stone["manifest"],
              "finish_generation": stone["generation"], "fence": int(stone["fence"]),
              "archived_at": _iso(stone["archived_at"])}
    pointer = await archive.create_pointer(wf, record)
    if pointer.get("manifest") != stone["manifest"]:
        logger.critical(f"ARCHIVE INTEGRITY: {wf}: its archive pointer names manifest {pointer.get('manifest')}, "
                        f"Redis committed {stone['manifest']} - nothing deleted; an administrator has to decide")
        raise ArchiveIntegrityError(f"{wf}: the archive pointer names another manifest than the one committed")
    return pointer


async def ensure_manifest(redis, archive, wf: str, digest: str, rebuild=None) -> None:
    """The committed manifest is in the archive - or is rebuilt with that digest."""
    from .archive import ArchiveIntegrityError, build_manifest, canonical_bytes, digest_of_bytes
    if await archive.has_manifest(digest):
        return
    manifest = await (rebuild or build_manifest)(redis, wf)
    data = canonical_bytes(manifest)
    if digest_of_bytes(data) != digest:
        logger.critical(f"ARCHIVE INTEGRITY: {wf}: committed manifest {digest[:23]}... is missing and the run "
                        f"rebuilds to another one - not published, nothing deleted")
        raise ArchiveIntegrityError(f"{wf}: the committed manifest is missing and cannot be rebuilt identically")
    await archive.put_manifest(data)
    logger.warning(f"{wf}: committed manifest was missing - rebuilt identically")


def _iso(server_time: Optional[str]) -> Optional[str]:
    from datetime import datetime, timezone
    try:
        return datetime.fromtimestamp(float(server_time), timezone.utc).replace(tzinfo=None).isoformat()
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- purge

async def purge(redis, archive, wf: str, fail_after: int = 0) -> str:
    """Remove a committed, published run from Redis. Idempotent - any worker
    may run it again after an interruption. Refuses unless the pointer read
    back from the archive and the manifest it names match the commit."""
    from .archive import ArchiveIntegrityError, _definition, _graph_tasks, finished_index_key, run_keys
    from .run_index import unindex_live
    from .timers import due_index_key
    from .statuses import WORKFLOW_ALL
    from ..workers.signal_worker import SIGNALS_ANNOUNCED
    from . import run_graph
    shard = default_sharding.get_shard(wf)
    stone = await tombstone(redis, wf)
    if stone is None:
        if not await redis.exists(state_key(wf)):
            await redis.srem(purge_key(shard), wf)                 # purged before
            return "purged"
        return "not committed"
    pointer = await archive.get_pointer(wf)
    if not pointer or pointer.get("manifest") != stone["manifest"]:
        if pointer:
            raise ArchiveIntegrityError(f"{wf}: the archive pointer names another manifest - not purged")
        return "not published"
    if not await archive.has_manifest(stone["manifest"]):
        raise ArchiveIntegrityError(f"{wf}: the manifest its pointer names is missing - not purged")
    # every dependency of the run in the archive, verified - and restored from
    # the still-live Redis copy where it is missing or wrong - before anything of
    # the run leaves Redis (owner requirements S2, S3, S11)
    problems = await verify_dependencies(redis, archive, wf, stone["manifest"])
    if problems:
        text = "; ".join(problems[:5]) + (f" (+{len(problems) - 5} more)" if len(problems) > 5 else "")
        logger.error(f"ARCHIVE: {wf} is not purged - its archive is incomplete: {text}")
        await redis.hset(state_key(wf), "archive_problem", text[:2000])   # the archive's own record (doctor)
        await redis.sadd(ARCHIVE_PROBLEMS, wf)                             # listed by `gleitzeit doctor`
        return "dependencies incomplete"
    await redis.hdel(state_key(wf), "archive_problem")
    await redis.srem(ARCHIVE_PROBLEMS, wf)

    # the run's keys and the entries in shared indexes, derived while its state is here
    definition = await _definition(redis, wf)
    graph_tasks = await _graph_tasks(redis, wf) or list(definition.get("tasks", []))
    task_ids = [t["id"] for t in graph_tasks if t.get("id")]
    keys = [k for k in await run_keys(redis, wf, definition) if k != state_key(wf)] + [deadline_key(wf)]
    # 1. outside the run's slot (idempotent, any order)
    await unindex_live(redis, wf)
    await redis.hdel(b"{shard:0}:index:workflow_shards", wf.encode())
    if task_ids:
        await redis.hdel(run_graph.TASK_WORKFLOW_INDEX, *[t.encode() for t in task_ids])
        await redis.zrem(due_index_key(shard).encode(),
                         *[default_sharding.get_timer_key("metadata", wf, t).encode() for t in task_ids])
    for t in graph_tasks:
        params = t.get("params") or {}
        for name in list(params.get("signal_names") or []) + ([params["signal_name"]] if params.get("signal_name") else []):
            registry = f"signal:registry:{wf}:{name}"
            await redis.delete(registry.encode())
            await redis.srem(SIGNALS_ANNOUNCED, registry.encode())
    retry = [f"retry:config:workflow:{wf}", f"retry:budget:workflow:{wf}", f"retry:budget:refill:workflow:{wf}",
             f"retry:metrics:{wf}", f"retry:metrics:window:{wf}"]
    retry += [f"retry:{kind}:task:{wf}:{t}" for t in task_ids for kind in ("config", "metrics")]
    for k in retry:
        await redis.delete(k.encode())
    # 2. the run's own keys, in batches - each only while the tombstone is there
    for i in range(0, len(keys), 200):
        batch = keys[i:i + 200]
        if await redis.eval(_PURGE_KEYS, 1 + len(batch), state_key(wf), *batch, stone["fence"]) < 0:
            return "not committed"
    # 3. the indexes in the run's slot, the fence, the lock and the state - last
    indexes = [f"{{shard:{shard}}}:workflows:by_status:{s}" for s in sorted(WORKFLOW_ALL)]
    indexes += [finished_index_key(shard).decode(), f"{{shard:{shard}}}:index:workflows"]
    done = await redis.eval(_PURGE_FINAL, 4 + len(indexes), state_key(wf), purge_key(shard), fence_key(wf),
                            lock_key(wf), *indexes, stone["fence"], wf, str(fail_after))
    return "purged" if done in (0, 1) else "not committed"


async def verify_dependencies(redis, archive, wf: str, digest: str) -> List[str]:
    """What the archived run needs for reconstruction and deep verification -
    present and matching what the commit names. Problems found (empty: all is
    there). Missing or wrong content-addressed objects are restored: a blob from
    the run's Redis copy only if those bytes hash to the digest the committed
    manifest names; a graph object from the committed manifest itself; then read
    back and checked again. The committed manifest and the digests it expects
    are never changed: what cannot be restored to exactly them is a problem.

    Checked: the manifest (by digest); every blob it names (re-hashed); every
    graph object (its address); every seal (byte-identical to the run's seals
    in Redis - never overwritten); every file a task wrote or read (its SHA-256;
    files exist only in the archive's file store - not restorable)."""
    from .archive import digest_of_bytes
    from .blobs import blob_key
    from .evidence import seal_bytes
    from . import files as run_files, objects
    manifest = await archive.get_manifest(digest)
    if manifest is None:
        return [f"manifest {digest[:23]}... missing or not matching its digest"]
    problems: List[str] = []
    for blob in manifest.get("blobs") or []:
        data = await archive.get_blob(blob)
        if data is not None and digest_of_bytes(data) == blob:
            continue
        live = await redis.get(blob_key(wf, blob))
        if live is None or digest_of_bytes(live) != blob:
            problems.append(f"blob {blob[:23]}... {'wrong' if data is not None else 'missing'} in the archive, "
                            f"not restorable from Redis")
            continue
        await archive.store.put(_blob_key(blob), live)      # the committed digest's own bytes
        again = await archive.get_blob(blob)
        if again is None or digest_of_bytes(again) != blob:
            problems.append(f"blob {blob[:23]}... does not read back after restoring it")
        else:
            logger.warning(f"ARCHIVE: {wf}: blob {blob[:23]}... was {'wrong' if data is not None else 'missing'}"
                           f" - restored from Redis")
    for address, value in ((manifest.get("graph") or {}).get("objects") or {}).items():
        data = await archive.get_object(address)
        if data is not None and objects.verify(address, data):
            continue
        canonical = objects.canonical(value)
        if not objects.verify(address, canonical):
            problems.append(f"graph object {address[:23]}... does not match its address in the manifest")
            continue
        await archive.store.put(_object_key(address), canonical)
        again = await archive.get_object(address)
        if again is None or not objects.verify(address, again):
            problems.append(f"graph object {address[:23]}... does not read back after restoring it")
    live_seals = [json.loads(x) for x in await redis.lrange(default_sharding.get_workflow_key("seals", wf).encode(), 0, -1)]
    for obj in manifest.get("seals") or []:
        version = obj["envelope"]["version"]
        expected = seal_bytes(obj)
        held = await archive.get_seal(wf, version)
        if held is None:
            await archive.put_seal(wf, version, expected)      # written once; read back below
            held = await archive.get_seal(wf, version)
        if held != expected:
            problems.append(f"seal {version} in the archive differs from the committed one")
        elif version <= len(live_seals) and seal_bytes(live_seals[version - 1]) != expected:
            problems.append(f"seal {version} in Redis differs from the committed one")
    for task in manifest.get("tasks") or []:
        state = task.get("state") or {}
        records = list(run_files.records_of(state))
        try:
            records += [r for r in json.loads(state.get("input_files") or "[]") if isinstance(r, dict)]
        except (TypeError, ValueError):
            pass
        for rec in records:
            sha = rec.get("sha256")
            if not sha:
                continue
            try:
                data = await run_files.read(sha)
            except ValueError:
                data = None
            if data is None or digest_of_bytes(data) != (sha if sha.startswith("sha256:") else f"sha256:{sha}"):
                problems.append(f"file {rec.get('name')} ({str(sha)[:23]}...) missing or wrong in the file store")
    return problems


def _blob_key(digest: str) -> str:
    from .archive import blob_object
    return blob_object(digest)


def _object_key(address: str) -> str:
    from .archive import graph_object
    return graph_object(address)


# ---------------------------------------------------------------- recovery

async def committed_runs(redis) -> List[str]:
    """Runs committed and not purged: the purge sets, plus tombstones the purge
    set misses (a commit interrupted after its first write)."""
    from .archive import finished_index_key
    found = set()
    for shard in range(default_sharding.num_shards):
        found |= {m.decode() if isinstance(m, bytes) else m for m in await redis.smembers(purge_key(shard))}
        for raw in await redis.zrange(finished_index_key(shard), 0, -1):
            wf = raw.decode() if isinstance(raw, bytes) else raw
            if wf not in found and await redis.hexists(state_key(wf), "archived_fence"):
                found.add(wf)
    return sorted(found)


async def complete(redis, archive, wf: str, rebuild=None) -> str:
    """Finish a committed run: repair its bookkeeping, publish, index, purge.
    Safe to repeat at any point."""
    from .run_index import index_archived
    stone = await tombstone(redis, wf)
    if stone is None:
        return await purge(redis, archive, wf)
    await redis.sadd(purge_key(default_sharding.get_shard(wf)), wf)       # derivable from the tombstone
    await publish(redis, archive, wf, rebuild)
    manifest = await archive.get_run(wf)
    if manifest:
        await index_archived(redis, manifest)       # listed as archived before it leaves Redis
    return await purge(redis, archive, wf)


async def recover(redis, archive) -> Dict[str, Any]:
    """Complete every committed run (after a crash, an outage, a failover of
    the archiver). {"completed": [ids], "failed": {id: error}}."""
    out: Dict[str, Any] = {"completed": [], "failed": {}}
    for wf in await committed_runs(redis):
        try:
            outcome = await complete(redis, archive, wf)
            if outcome == "purged":
                out["completed"].append(wf)
            else:
                out["failed"][wf] = outcome
        except Exception as e:
            logger.error(f"Completing the archiving of {wf} failed: {e}")
            out["failed"][wf] = str(e)
    return out


# ---------------------------------------------------------------- one run

class Crash(BaseException):
    """Tests: the archiver dies here - nothing after it runs, not even releasing
    its lease (a BaseException, so no handler on the way catches it)."""


PHASES = ("checked", "staged", "manifest", "committed", "published", "read_back", "purged")


async def archive_one(redis, archive, wf: str, settings: Dict[str, Any], owner: str = "archive",
                      hooks: Optional[Dict[str, Any]] = None, verify=None, fail_after: int = 0) -> Dict[str, Any]:
    """Archive one finished run through every phase. {"outcome": archived |
    skipped | failed, "why"?}. `verify(redis, archive, wf)` -> (why, manifest):
    the evidence check before archiving (archive._evidence_before_archiving).
    `hooks`: {phase: async callable(wf)} run after that phase (tests: crashes,
    pauses, garbage collection in between)."""
    from .archive import (ArchiveIntegrityError, CreateOnlyUnsupported, canonical_bytes,
                          _evidence_before_archiving)
    hooks = hooks or {}

    async def phase(name):
        if name in hooks:
            await hooks[name](wf)

    if not await archive.verify_create_only():
        return {"outcome": "failed", "why": "the archive storage does not support create-only writes - "
                                            "archiving is refused on it"}
    got = await acquire(redis, wf, settings, owner)
    if not isinstance(got, Lease):
        if got == "committed":                       # an earlier archiver committed and stopped
            outcome = await complete(redis, archive, wf)
            return {"outcome": "archived" if outcome == "purged" else "skipped", "why": f"completed ({outcome})"}
        why = {"held": "being archived by another worker", "gone": "not found"}.get(got, got)
        return {"outcome": "skipped", "why": why}
    lease, release = got, True
    try:
        why, manifest = await (verify or _evidence_before_archiving)(redis, archive, wf)
        if why:
            return {"outcome": "skipped", "why": why}
        await phase("checked")
        if lease.lost:
            return {"outcome": "skipped", "why": "its lease was lost while it was checked - left to the next round"}
        await stage(redis, archive, wf, manifest)
        await phase("staged")
        digest = await archive.put_manifest(canonical_bytes(manifest))
        await phase("manifest")
        if lease.expired():
            return {"outcome": "skipped", "why": "its lease was lost (or its hard deadline passed) before the commit "
                                                 "- left to the next round"}
        generation = str((manifest.get("state") or {}).get("finish_generation") or "")
        code = await commit(redis, lease, generation, digest, fail_after)
        if code != 1:
            return {"outcome": "skipped", "why": COMMIT_OUTCOMES.get(code, str(code))}
        release = False                              # the commit released it
        await phase("committed")
        await publish(redis, archive, wf)
        await phase("published")
        pointer = await archive.get_pointer(wf)       # read back
        if not pointer or pointer.get("manifest") != digest:
            raise ArchiveIntegrityError(f"{wf}: the pointer does not read back with the committed manifest")
        await phase("read_back")
        outcome = await complete(redis, archive, wf)
        await phase("purged")
        if outcome != "purged":
            return {"outcome": "failed", "why": f"committed, not purged ({outcome}) - completed later"}
        logger.info(f"Archived {wf} (manifest {digest[:23]}..., fence {lease.fence})")
        return {"outcome": "archived", "manifest": digest}
    except (ArchiveIntegrityError, CreateOnlyUnsupported) as e:
        return {"outcome": "failed", "why": str(e)}
    except Crash:
        release = False                              # a dead archiver releases nothing
        raise
    finally:
        await lease.stop(release=release)


async def stage(redis, archive, wf: str, manifest: Dict[str, Any]) -> None:
    """Everything a manifest refers to, content-addressed (harmless to repeat,
    nothing authoritative): blobs (re-hashed), graph objects, the history ref,
    the task index, the seals."""
    from .blobs import blob_key
    from . import objects
    from .evidence import seal_bytes
    for digest in manifest["blobs"]:
        data = await redis.get(blob_key(wf, digest))
        if data is not None:
            await archive.put_blob(digest, data)
    graph = manifest.get("graph") or {}
    for address, value in (graph.get("objects") or {}).items():
        await archive.put_object(address, objects.canonical(value))
    if graph.get("commits"):
        await archive.put_ref(wf, graph["commits"][-1], len(graph["commits"]) - 1, redis=redis)
    for task in manifest["tasks"]:
        await archive.put_task_index(task["task_id"], wf)
    for obj in manifest.get("seals") or []:
        await archive.put_seal(wf, obj["envelope"]["version"], seal_bytes(obj))
