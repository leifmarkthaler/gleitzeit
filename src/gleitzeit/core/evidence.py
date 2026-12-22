"""
The evidence seal (docs/design/evidence.md): when a run has finished and
settled, one record per task and one for the run are hashed (RFC 8785 JCS),
their Merkle root (RFC 6962) taken, and a seal over the root, the history's
head and the previous seal committed - in one Lua step that checks the run's
finish generation, so a run resumed meanwhile is never sealed from mixed
records.

Records hold digests only - no values: the seal can be shown and exported
without the run's data.
"""

import asyncio
import hashlib
import json
import logging
import platform
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from . import canonical, fingerprint, run_graph, run_result
from .pacing import Pace
from .blobs import is_ref
from .sharding import default_sharding
from .statuses import TASK_FINAL, WORKFLOW_FINAL

logger = logging.getLogger(__name__)

# 2 (0.5.7): a task's record names its node - the definition that ran (method,
# protocol, parameters as written), by its address in the run's history; schema
# 1 covered the parameters only through the input fingerprint: a task changed
# from llm/chat to python/exec still verified (audit 0.5.6, V2). A seal is
# checked with the records of its own schema.
SEAL_SCHEMA = 2
RULES = {"seal_schema": SEAL_SCHEMA, "canonicalization": canonical.CANONICALIZATION,
         "hash": canonical.HASH, "merkle": canonical.MERKLE,
         # the input-fingerprint rules the records were computed with; a seal
         # without this field (v0.5.9 and earlier) is checked with rules 2
         "input_fingerprint": fingerprint.FORMAT}


def input_rules(envelope: Dict[str, Any]) -> int:
    """The input-fingerprint rules a seal was made with: 3 if it says so, else v0.5.9's 2."""
    return (fingerprint.CURRENT_RULES if envelope.get("input_fingerprint") == fingerprint.FORMAT
            else fingerprint.FORMAT_V2_RULES)

STATES = ("pending", "sealed", "anchored", "verified", "mismatch")
SETTLE_SECONDS = 60          # a run that has not settled by then is sealed later (the archive worker)

# Finishing a run - its seal, its checks - runs on the event loop of the worker
# that finished it, the loop that also dispatches every other run's tasks.
# Records are made in parts (core/pacing.py), the loop's other work running between them; and
# at most FINALISING_AT_ONCE runs are finished at a time per loop, each
# building its whole manifest only while it holds a place (finalising()).
YIELD_EVERY = 50
FINALISING_AT_ONCE = 1
# the places per event loop; a semaphore refers to its loop, so the places of a
# loop that has closed are dropped here, not left to a weak reference
_PLACES: Dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}


# The computing part of finishing a run - its records and their root, its checks report - is
# pure computation over the run's manifest; a large run's takes seconds, much of it in stretches
# that never return to the loop. It runs to its end in a worker thread (the loop's default
# executor) with an event loop of its own, the worker's loop free meanwhile. The large values it
# needs are read from the worker's Redis on the worker's loop (OwnerReads), each read given at
# most READ_TIMEOUT_S. A job cancelled while it waits (a worker stopping) does not stop the
# thread: the computation ends on its own and its result is discarded - nothing is committed.
READ_TIMEOUT_S = 30.0


class OwnerReads:
    """`get` on the owning loop's Redis, from another thread's event loop."""

    def __init__(self, redis, loop: asyncio.AbstractEventLoop):
        self._redis, self._loop = redis, loop

    async def get(self, key):
        done = asyncio.run_coroutine_threadsafe(self._redis.get(key), self._loop)
        return await asyncio.wait_for(asyncio.wrap_future(done), READ_TIMEOUT_S)


async def off_loop(compute, *args):
    """`await compute(*args)` run to its end in a worker thread with its own event loop. Cancelled
    meanwhile, it still waits for the thread's computation to end before it raises: the caller's
    place (finalising()) is not given to a second computation while the first one still runs."""
    done = asyncio.ensure_future(asyncio.to_thread(lambda: asyncio.run(compute(*args))))
    try:
        return await asyncio.shield(done)
    except asyncio.CancelledError:
        while not done.done():
            try:
                await asyncio.shield(done)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not done.cancelled():
            done.exception()                 # its outcome is discarded, and not reported as unread
        raise


async def _records_and_root(manifest: Dict[str, Any], reads) -> Tuple[Dict[str, Any], List[Dict[str, Any]], str, Dict[str, str]]:
    run_rec, task_recs = await records_of(manifest, blobs=reads)
    root, leaves = root_of(run_rec, task_recs)
    return run_rec, task_recs, root, leaves


def finalising() -> asyncio.Semaphore:
    """The places for finishing runs on the running event loop."""
    loop = asyncio.get_running_loop()
    for closed in [kept for kept in _PLACES if kept.is_closed()]:
        del _PLACES[closed]
    places = _PLACES.get(loop)
    if places is None:
        places = _PLACES[loop] = asyncio.Semaphore(FINALISING_AT_ONCE)
    return places


def seals_key(workflow_id: str) -> bytes:
    return default_sharding.get_workflow_key("seals", workflow_id).encode()


def _state_key(workflow_id: str) -> bytes:
    return default_sharding.get_workflow_key("state", workflow_id).encode()


# --------------------------------------------------------------------------- digests

def value_digest(value: Any) -> str:
    """A value by its digest: a blob by the digest it is stored under (the deep
    verification re-hashes its content), anything else its JCS bytes."""
    if is_ref(value):
        return value["$blob"]
    try:
        return canonical.sha256_hex(canonical.jcs(value))
    except canonical.NotCanonical:                 # NaN and the like: as JSON writes them
        return "json-" + canonical.sha256_hex(json.dumps(value, sort_keys=True, default=str).encode())


def _text_digest(text: Optional[str]) -> Optional[str]:
    return canonical.sha256_hex(text.encode("utf-8")) if text else None


def _json_field(raw: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        return raw


# --------------------------------------------------------------------------- records

async def task_record(reader, workflow_id: str, node: Dict[str, Any], state: Dict[str, Any],
                      attempts: List[Dict[str, Any]], schema: int = SEAL_SCHEMA,
                      rules: int = fingerprint.CURRENT_RULES) -> Dict[str, Any]:
    """One task's record (design section 1). A field without a value is absent;
    an explicit null result stays null."""
    from .files import records_of
    from .commits import node_address
    status = state.get("status") or "pending"
    rec: Dict[str, Any] = {"task": node.get("key") or node["id"], "id": node["id"], "status": status}
    if schema >= 2:
        rec["node"] = node_address(node)
    if "result" in state:
        rec["result"] = value_digest(_json_field(state["result"]) if isinstance(state["result"], (str, bytes))
                                     else state["result"])
    if state.get("error"):
        rec["error"] = _text_digest(str(state["error"]))
    if status in TASK_FINAL:
        rec["input"] = await fingerprint.recorded(reader, workflow_id, node, state, rules)
    recorded = [a.get("input_fingerprint") for a in attempts if a.get("input_fingerprint")]
    if recorded:
        rec["input_recorded"] = recorded[-1]                 # what the handler was given
    written = sorted([r.get("name"), r.get("sha256")] for r in records_of(state))
    if written:
        rec["files_written"] = written
    read = fingerprint.files_read(_json_field(state.get("input_files")) or [])
    if read:
        rec["files_read"] = read
    if attempts:
        try:
            rec["attempts"] = canonical.sha256_hex(canonical.jcs(attempts))
        except canonical.NotCanonical:
            rec["attempts"] = "json-" + canonical.sha256_hex(json.dumps(attempts, sort_keys=True).encode())
    for field in ("reused_from", "reused_via", "replay_decision"):
        if state.get(field):
            rec[field] = state[field]
    return rec


async def run_record(manifest: Dict[str, Any], reader, archive=None) -> Dict[str, Any]:
    """The run's own record: final status, result, lineage, checks."""
    from .report import _value_loader
    state = manifest.get("state") or {}
    rec: Dict[str, Any] = {"run": manifest["workflow_id"], "status": state.get("status") or manifest.get("status")}
    definition = manifest.get("definition") or {}
    if definition.get("tasks"):
        by_name = {e["key"]: e.get("state") or {} for e in manifest.get("tasks") or []}
        try:
            value = await run_result.evaluate(run_result.spec_of(definition)["spec"], by_name,
                                              _value_loader(reader, archive))
            if value.get("available"):
                rec["result"] = value_digest(value.get("value"))
        except Exception:
            pass
    lineage = {k: state[k] for k in ("replay_of", "replay_from_version") if state.get(k)}
    if lineage:
        rec["lineage"] = lineage
    # computed from the records, not the stored summary: that one is written in
    # the background just after the run ends - a seal taken first would see
    # it missing, and its arrival would look like a change
    from .report import build_report
    try:
        rec["checks"] = (await build_report(manifest, reader=reader, archive=archive))["outcome"]["checks"]
    except Exception:
        pass
    for field in ("submitted_at", "completed_at", "failed_at", "cancelled_at"):
        if state.get(field):
            rec[field] = state[field]
    return rec


async def records_of(manifest: Dict[str, Any], blobs=None, archive=None,
                     schema: int = SEAL_SCHEMA,
                     rules: int = fingerprint.CURRENT_RULES) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """(run record, task records sorted by task id) of a run's manifest - live
    (`blobs`: the Redis it is in) or archived, the same code. `schema`: the
    records of that seal schema (a seal is checked with its own)."""
    from .archive import ManifestRedis
    wf = manifest["workflow_id"]
    reader = ManifestRedis(manifest, blobs=blobs)
    graph = await run_graph.load(reader, wf, cached=False)
    nodes = list(graph.tasks) if graph else list((manifest.get("definition") or {}).get("tasks") or [])
    entries = {e["task_id"]: e for e in manifest.get("tasks") or []}
    tasks = []
    pace = Pace(YIELD_EVERY)                  # a large run: the loop's other work runs between parts
    for node in sorted(nodes, key=lambda n: n["id"]):
        await pace()
        entry = entries.get(node["id"]) or {}
        tasks.append(await task_record(reader, wf, node, entry.get("state") or {}, entry.get("attempts") or [],
                                       schema, rules))
    return await run_record(manifest, reader, archive), tasks


def root_of(run_rec: Dict[str, Any], task_recs: List[Dict[str, Any]]) -> Tuple[str, Dict[str, str]]:
    """The evidence root (hex) and each leaf's hash by task id ("run" for the
    run's record) - the leaves name what changed."""
    data = [canonical.jcs(run_rec)] + [canonical.jcs(r) for r in task_recs]
    leaves = {"run": canonical.leaf_hash(data[0]).hex()}
    for rec, d in zip(task_recs, data[1:]):
        leaves[rec["id"]] = canonical.leaf_hash(d).hex()
    return canonical.merkle_root(data).hex(), leaves


def seal_hash(envelope: Dict[str, Any]) -> str:
    return canonical.sha256_hex(canonical.jcs(envelope))


# --------------------------------------------------------------------------- sealing

# KEYS: the run's state, its seals list. ARGV: finish generation read, the
# previous seal ('' none), version, seal hash, the seal object (JSON), sealed
# at, the final statuses (comma separated). 1: sealed; 0: this generation is
# sealed already; -1: not finished; -2: the generation changed (resumed); -3:
# another seal came first (previous is not the latest).
_COMMIT_SEAL = """
local status = redis.call('HGET', KEYS[1], 'status') or ''
local final = false
for s in string.gmatch(ARGV[7], '[^,]+') do if s == status then final = true end end
if not final then return -1 end
if (redis.call('HGET', KEYS[1], 'finish_generation') or '0') ~= ARGV[1] then return -2 end
if (redis.call('HGET', KEYS[1], 'sealed_generation') or '') == ARGV[1] then return 0 end
if (redis.call('HGET', KEYS[1], 'evidence_seal') or '') ~= ARGV[2] then return -3 end
redis.call('RPUSH', KEYS[2], ARGV[5])
redis.call('HSET', KEYS[1], 'evidence_seal', ARGV[4], 'evidence_version', ARGV[3], 'sealed_at', ARGV[6],
           'sealed_generation', ARGV[1], 'evidence_state', 'sealed')
if ARGV[9] == '1' then
  redis.call('XADD', KEYS[3], '*', 'workflow_id', ARGV[8], 'seal_version', ARGV[3])
end
return 1
"""

# KEYS: the run's state. ARGV: version. The seal anchored: only if it is still
# the latest and not checked since (verified / mismatch are later states).
_MARK_ANCHORED = """
if redis.call('HGET', KEYS[1], 'evidence_version') == ARGV[1] and
   redis.call('HGET', KEYS[1], 'evidence_state') == 'sealed' then
  redis.call('HSET', KEYS[1], 'evidence_state', 'anchored', 'anchored_at', ARGV[2])
  return 1
end
return 0
"""


def seal_bytes(obj: Dict[str, Any]) -> bytes:
    """A seal object as it is anchored: canonical (JCS) - the same bytes whoever writes it."""
    return canonical.jcs(obj)


async def anchor(redis, archive, workflow_id: str, version: int) -> str:
    """Write seal `version` to the archive, read it back, mark the run
    `anchored`. "anchored", "gone" (the run left Redis - archiving anchors its
    seals) or "stale" (a later seal exists - it gets its own entry)."""
    from .archive import SealConflict
    raw = await redis.lindex(seals_key(workflow_id), version - 1)
    if raw is None:
        return "gone"
    obj = json.loads(raw)
    data = seal_bytes(obj)
    try:
        await archive.put_seal(workflow_id, version, data)
    except SealConflict as e:              # the archive keeps its copy; the run is marked, never retried
        await _mismatch(redis, workflow_id, f"seal {version} differs from the archive's copy")
        logger.error(f"Evidence of {workflow_id} does not match the archive: {e}")
        return "conflict"
    if await archive.get_seal(workflow_id, version) != data:
        raise RuntimeError(f"seal {version} of {workflow_id}: the archive's copy does not read back")
    marked = await redis.eval(_MARK_ANCHORED, 1, _state_key(workflow_id), str(version),
                              datetime.utcnow().isoformat())
    return "anchored" if marked else "stale"


async def _mismatch(redis, workflow_id: str, problem: str) -> None:
    await redis.hset(_state_key(workflow_id), mapping={
        b"evidence_state": b"mismatch", b"evidence_problem": problem.encode(),
        b"evidence_checked_at": datetime.utcnow().isoformat().encode()})


async def _settled(redis, workflow_id: str) -> bool:
    """Finished, and every task final with no attempt still running - a run that
    failed fast can have siblings still writing their results."""
    status = await redis.hget(_state_key(workflow_id), b"status")
    if not status or status.decode() not in WORKFLOW_FINAL:
        return False
    from .task_record import attempts_key
    for task_id in await run_graph.task_ids(redis, workflow_id):
        tid = task_id.decode() if isinstance(task_id, bytes) else task_id
        raw = await redis.hget(default_sharding.get_task_key(tid, workflow_id).encode(), b"status")
        if not raw or raw.decode() not in TASK_FINAL:
            return False
        # a task cancelled while its handler runs is final at once - its attempt
        # is closed when the handler stops: sealed before that, the closing
        # looked like a change, and the run was kept as `mismatch` (audit 0.5.6, V4)
        for entry in await redis.lrange(attempts_key(tid, workflow_id).encode(), 0, -1):
            try:
                if json.loads(entry).get("status") == "running":
                    return False
            except ValueError:
                pass
    return True


async def seal(redis, workflow_id: str, retrospective: bool = False, archive=None) -> Dict[str, Any]:
    """Seal a finished, settled run. {"outcome": sealed | already | not_settled |
    resumed | raced, "seal"?, "version"?}."""
    from .archive import build_manifest
    if not await _settled(redis, workflow_id):
        return {"outcome": "not_settled"}
    generation, previous, version = await redis.hmget(
        _state_key(workflow_id), [b"finish_generation", b"evidence_seal", b"evidence_version"])
    generation = (generation or b"0").decode()
    previous = (previous or b"").decode()
    version = int(version or 0) + 1
    manifest = await build_manifest(redis, workflow_id, events=False)
    if archive is None:             # a finished run's own seal, on its worker's loop: computed off it
        reads = OwnerReads(redis, asyncio.get_running_loop())
        run_rec, task_recs, root, leaves = await off_loop(_records_and_root, manifest, reads)
    else:                           # a late seal by the archive worker (its archive store is its loop's)
        run_rec, task_recs = await records_of(manifest, blobs=redis, archive=archive)
        root, leaves = root_of(run_rec, task_recs)
    chain = (manifest.get("graph") or {}).get("commits") or []
    from .. import __version__
    sealed_at = datetime.utcnow().isoformat()
    envelope = {**RULES, "run": workflow_id, "version": version, "previous": previous or None,
                "finish_generation": int(generation), "retrospective": retrospective,
                "graph_head": chain[-1] if chain else None, "evidence_root": root,
                "tasks": len(task_recs), "sealed_at": sealed_at}
    digest = seal_hash(envelope)
    obj = {"envelope": envelope, "seal": digest, "leaves": leaves,
           "sealed_by": {"gleitzeit": __version__, "python": platform.python_version()}}
    from .commits import backup_enabled, outbox_key
    outcome = await redis.eval(_COMMIT_SEAL, 3, _state_key(workflow_id), seals_key(workflow_id),
                               outbox_key(workflow_id),
                               generation, previous, str(version), digest, json.dumps(obj), sealed_at,
                               ",".join(sorted(WORKFLOW_FINAL)), workflow_id,
                               "1" if backup_enabled() else "0")
    names = {1: "sealed", 0: "already", -1: "not_settled", -2: "resumed", -3: "raced"}
    result = {"outcome": names.get(int(outcome), str(outcome))}
    if int(outcome) == 1:
        result.update(seal=digest, version=version, root=root)
        logger.info(f"Sealed {workflow_id}: v{version} {digest[:23]} ({len(task_recs)} tasks)")
    return result


async def seal_when_settled(redis, workflow_id: str, timeout: float = SETTLE_SECONDS) -> Dict[str, Any]:
    """In the background when a run finishes (archive.mark_finished): wait until
    it has settled, then seal; still unsettled after `timeout` - it stays
    `pending`, the archive worker seals it later. Never raises."""
    deadline = time.monotonic() + timeout
    try:
        while True:
            async with finalising():         # not held while it waits to settle
                result = await seal(redis, workflow_id)
            if result["outcome"] != "not_settled" or time.monotonic() > deadline:
                return result
            await asyncio.sleep(1.0)
    except Exception as e:
        logger.error(f"Sealing {workflow_id} failed (it stays pending): {e}", exc_info=True)
        return {"outcome": "error", "error": str(e)}


async def seals(reader, workflow_id: str) -> List[Dict[str, Any]]:
    return [json.loads(s) for s in await reader.lrange(seals_key(workflow_id), 0, -1)]


# --------------------------------------------------------------------------- verifying

async def _deep_check(manifest: Dict[str, Any], live, archive) -> List[str]:
    """Re-hash the contents behind the digests: every blob a result refers to
    and every file a task wrote or read. Problems found (none: [])."""
    from .blobs import blob_key, digest_of
    from . import files as run_files
    problems, seen = [], set()

    def refs(v):
        if is_ref(v):
            yield v
        elif isinstance(v, dict):
            for x in v.values():
                yield from refs(x)
        elif isinstance(v, list):
            for x in v:
                yield from refs(x)
    for entry in manifest.get("tasks") or []:
        state = entry.get("state") or {}
        key = entry.get("key") or entry.get("task_id")
        result = _json_field(state.get("result")) if isinstance(state.get("result"), (str, bytes)) else state.get("result")
        for ref in refs(result):
            if ref["$blob"] in seen:
                continue
            seen.add(ref["$blob"])
            data = await live.get(blob_key(ref["run"], ref["$blob"])) if live is not None else None
            if data is None and archive is not None:
                data = await archive.get_blob(ref["$blob"])
            if data is None:
                problems.append(f"{key}: value {ref['$blob'][:23]} cannot be read")
            elif digest_of(data) != ref["$blob"]:
                problems.append(f"{key}: the stored value {ref['$blob'][:23]} does not match its digest")
        from .files import records_of
        for rec in list(records_of(state)) + list(_json_field(state.get("input_files")) or []):
            sha = rec.get("sha256")
            if not sha or rec.get("stored") is False or sha in seen:
                continue
            seen.add(sha)
            data = await run_files.read(sha)
            if data is None:
                problems.append(f"{key}: file {rec.get('name')} cannot be read")
            elif "sha256:" + hashlib.sha256(data).hexdigest() != sha:
                problems.append(f"{key}: file {rec.get('name')} does not match its digest")
    return problems


async def verify(manifest: Dict[str, Any], live=None, archive=None, deep: bool = False) -> Dict[str, Any]:
    """The three questions of docs/design/evidence.md section 4, for a run's
    manifest (`live`: the Redis it is in, else None - archived):

    1. the chain of seals (hashes, previous, versions, the anchored copies);
    2. the current records against the latest seal (which tasks changed; the
       input recorded at execution against the reconstruction);
    3. earlier seals against their archived snapshots.
    `deep`: re-hash the blobs and files behind the digests too."""
    wf = manifest["workflow_id"]
    all_seals = manifest.get("seals") or []
    state = manifest.get("state") or {}
    out: Dict[str, Any] = {"state": state.get("evidence_state") or ("unsealed" if not all_seals else "sealed"),
                           "version": len(all_seals), "deep": deep}
    # a seal the archive has beyond the run's own: its seals were deleted (or the latest ones)
    missing = (archive is not None and hasattr(archive, "get_seal")
               and await archive.get_seal(wf, len(all_seals) + 1) is not None)
    if not all_seals:
        if missing:
            out.update(verified=False, chain_verified=False, anchored=False, changed=[],
                       problems=["seal 1 is in the archive, but the run has no seal - its seals were deleted"])
        else:
            out.update(verified=None, reason="not sealed yet" if state.get("status") else "no run")
        return out

    # 1. the chain
    chain_problems, anchored = [], []
    for i, obj in enumerate(all_seals):
        env = obj["envelope"]
        if seal_hash(env) != obj["seal"]:
            chain_problems.append(f"seal {i + 1}: its hash does not match its contents")
        if env.get("version") != i + 1:
            chain_problems.append(f"seal {i + 1}: says version {env.get('version')}")
        if env.get("previous") != (all_seals[i - 1]["seal"] if i else None):
            chain_problems.append(f"seal {i + 1}: does not name seal {i} as previous")
        if archive is not None:
            copy = await archive.get_seal(wf, i + 1)
            if copy is None:
                anchored.append(False)
            elif copy != seal_bytes(obj):
                anchored.append(False)
                chain_problems.append(f"seal {i + 1}: differs from the archive's copy")
            else:
                anchored.append(True)
    if missing:
        chain_problems.append(f"seal {len(all_seals) + 1} is in the archive, not with the run - it was deleted")
    latest = all_seals[-1]
    out.update(sealed_at=latest["envelope"].get("sealed_at"), seal=latest["seal"],
               chain_verified=not chain_problems, anchored=bool(anchored) and all(anchored))

    # 2. the current records against the latest seal - of the seal's own schema
    schema = int(latest["envelope"].get("seal_schema") or 1)
    run_rec, task_recs = await records_of(manifest, blobs=live, archive=archive, schema=schema,
                                          rules=input_rules(latest["envelope"]))
    root, leaves = root_of(run_rec, task_recs)
    names = {r["id"]: r["task"] for r in task_recs}
    names["run"] = "(the run)"
    sealed_leaves = latest.get("leaves") or {}
    changed = sorted(names.get(k, k) for k in set(leaves) | set(sealed_leaves)
                     if leaves.get(k) != sealed_leaves.get(k))
    inputs_differ = sorted(r["task"] for r in task_recs
                           if r.get("input_recorded") and r.get("input") and r["input_recorded"] != r["input"])
    problems = list(chain_problems)
    if root != latest["envelope"]["evidence_root"]:
        problems.append("the records no longer match the latest seal")
    # the history the seal names is the run's (commits dropped and the head reset
    # passed: audit 0.5.6, V3), and what ran is in it - every task's node an
    # object of its commits (a definition changed beside the history: V2)
    graph = manifest.get("graph") or {}
    chain = graph.get("commits") or []
    sealed_head = latest["envelope"].get("graph_head")
    if sealed_head and (chain[-1] if chain else None) != sealed_head:
        problems.append("the run's history does not end where the latest seal says")
    if schema >= 2 and chain:
        objs = graph.get("objects") or {}
        in_history = {n for c in chain for n in ((objs.get(c) or {}).get("nodes") or [])}
        outside = sorted(r["task"] for r in task_recs if r.get("node") and r["node"] not in in_history)
        if outside:
            problems.append("the definition of " + ", ".join(outside[:10])
                            + " is not the one in the run's history")
    if deep:
        problems += await _deep_check(manifest, live, archive)
    # 3. earlier seals - only against an archived snapshot (made before a run is reopened)
    earlier = []
    for obj in all_seals[:-1]:
        v = obj["envelope"]["version"]
        snap = await archive.get_snapshot(wf, v) if archive is not None and hasattr(archive, "get_snapshot") else None
        if snap is None:
            earlier.append({"version": v, "verified": None, "reason": "no snapshot"})
        else:
            s_run, s_tasks = await records_of(snap, archive=archive,
                                              schema=int(obj["envelope"].get("seal_schema") or 1),
                                              rules=input_rules(obj["envelope"]))
            earlier.append({"version": v, "verified": root_of(s_run, s_tasks)[0] == obj["envelope"]["evidence_root"]})
    # an earlier seal its snapshot no longer matches is a finding too (audit 0.5.6, V7)
    if any(e.get("verified") is False for e in earlier):
        problems.append("an earlier seal does not match its archived snapshot")
    out.update(verified=not problems and not changed, changed=changed, inputs_differ=inputs_differ,
               problems=problems, earlier=earlier)
    return out


async def record_outcome(redis, workflow_id: str, result: Dict[str, Any]) -> None:
    """A live run's state after a verification: verified (with the time) or mismatch."""
    if result.get("verified") is None:
        return
    await redis.hset(_state_key(workflow_id), mapping={
        b"evidence_state": b"verified" if result["verified"] else b"mismatch",
        b"evidence_checked_at": datetime.utcnow().isoformat().encode()})


async def seal_backlog(redis, limit: int = 50, min_age_s: float = 120, archive=None) -> int:
    """Seal finished runs in Redis that have no seal for their latest finish -
    runs from before 0.5.5, runs that had not settled in time. Marked
    retrospective: unchanged since now, not since they ended. A run finished
    less than `min_age_s` ago is left to its own sealer. Returns how many."""
    from .archive import finished_index_key
    sealed, cutoff = 0, time.time() - min_age_s
    for shard in range(default_sharding.num_shards):
        for raw in await redis.zrangebyscore(finished_index_key(shard), "-inf", cutoff):
            if sealed >= limit:
                return sealed
            wf = raw.decode() if isinstance(raw, bytes) else raw
            done, generation, state, version = await redis.hmget(
                _state_key(wf), [b"sealed_generation", b"finish_generation", b"evidence_state", b"evidence_version"])
            if (done is not None and done == (generation or b"0")) or state == b"mismatch":
                continue
            # the archive has the seal this one would be: the run's seals were deleted - said, not replaced
            following = int(version or 0) + 1
            if archive is not None and await archive.get_seal(wf, following) is not None:
                await _mismatch(redis, wf, f"seal {following} is in the archive, not with the run - deleted?")
                logger.error(f"Evidence of {wf}: seal {following} is in the archive but not in Redis - "
                             f"not sealed again")
                continue
            try:                    # one run that cannot be sealed must not hold up the others
                result = await seal(redis, wf, retrospective=True, archive=archive)
            except Exception as e:
                logger.error(f"Sealing {wf} retrospectively failed (tried again later): {e}", exc_info=True)
                continue
            if result["outcome"] == "sealed":
                sealed += 1
    return sealed
