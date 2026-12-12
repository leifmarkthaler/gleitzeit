"""
Large values (LLM contexts and answers, documents, images) are stored once, as
blobs, and everything else carries a small reference.

A task result whose JSON is larger than the threshold is stored as
`{shard:N}:blob:<workflow>:<sha256>` (content-addressed: the same content in a
run is stored once) and replaced by a reference

    {"$blob": "sha256:<hex>", "size": <bytes>, "run": "<workflow id>"}

in the task's result, the task:completed message, the event timeline, and - via
parameter resolution - in the parameters of the tasks that use it (task:ready
messages, retry payloads). The execution worker materialises references right
before calling the handler, so handlers always see real values; the API returns
real values for results.

Blobs belong to their run (same shard; kept, archived and removed with it).
When a blob is no longer in Redis (the run was archived), it is read from the
archive (see core/archive.py).
"""

import hashlib
import re
import json
from typing import Any, Optional

from .sharding import default_sharding

DEFAULT_THRESHOLD = 64 * 1024          # bytes of JSON; smaller values stay inline
DEFAULT_MAX_VALUE = 50 * 1024 * 1024   # a single value above this is refused


class ValueTooLarge(ValueError):
    pass


class BlobMissing(LookupError):
    pass


def _limits():
    try:
        from .config_manager import load_config
        storage = (load_config() or {}).get("storage") or {}
    except Exception:
        storage = {}
    threshold = int(storage.get("blob_threshold_kb", DEFAULT_THRESHOLD // 1024)) * 1024
    maximum = int(storage.get("max_value_mb", DEFAULT_MAX_VALUE // (1024 * 1024))) * 1024 * 1024
    return threshold, maximum


THRESHOLD, MAX_VALUE = _limits()


def blob_key(workflow_id: str, digest: str) -> bytes:
    shard = default_sharding.get_shard(workflow_id)
    return f"{{shard:{shard}}}:blob:{workflow_id}:{digest}".encode()


def run_blobs_key(workflow_id: str) -> bytes:
    return default_sharding.get_workflow_key("blobs", workflow_id).encode()


# a blob's address: a SHA-256 digest, nothing else - a reference with another
# `$blob` (`sha256:../../runs/<other run>.json`) read any object of the archive
# (filesystem store) and handed it to the next task (audit 0.5.6, V5)
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def is_ref(value: Any) -> bool:
    return (isinstance(value, dict) and isinstance(value.get("$blob"), str) and "run" in value
            and DIGEST.fullmatch(value["$blob"]) is not None)


def digest_of(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


async def store_value(redis, workflow_id: str, value: Any) -> Any:
    """The value itself if it is small, else a reference to a blob holding it."""
    if is_ref(value):
        return value
    data = json.dumps(value, default=str).encode()
    if len(data) < THRESHOLD:
        return value
    if len(data) > MAX_VALUE:
        raise ValueTooLarge(f"value of {len(data) / 1048576:.1f} MB is above the limit of "
                            f"{MAX_VALUE / 1048576:.0f} MB (storage.max_value_mb)")
    digest = digest_of(data)
    # the blob and the run's blob set: only for a run that exists (core/run_guard.py)
    from . import run_guard
    await run_guard.write(redis, workflow_id, [("SET", blob_key(workflow_id, digest), data, "NX"),
                                               ("SADD", run_blobs_key(workflow_id), digest)], strict=True)
    return {"$blob": digest, "size": len(data), "run": workflow_id}


async def load(redis, ref: dict) -> Any:
    """The value a reference points to (Redis first, then the archive)."""
    if not DIGEST.fullmatch(str(ref.get("$blob"))):
        raise BlobMissing(f"not a blob address: {str(ref.get('$blob'))[:80]!r}")
    data = await redis.get(blob_key(ref["run"], ref["$blob"]))
    if data is None:
        from .archive import get_archive
        archive = get_archive()
        data = await archive.get_blob(ref["$blob"]) if archive else None
    if data is None:
        raise BlobMissing(f"blob {ref['$blob']} of run {ref['run']} is not available")
    return json.loads(data)


async def materialize(redis, obj: Any) -> Any:
    """`obj` with every blob reference replaced by its value (recursively)."""
    if is_ref(obj):
        return await load(redis, obj)
    if isinstance(obj, dict):
        return {k: await materialize(redis, v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [await materialize(redis, v) for v in obj]
    return obj


def contains_ref(obj: Any) -> bool:
    if is_ref(obj):
        return True
    if isinstance(obj, dict):
        return any(contains_ref(v) for v in obj.values())
    if isinstance(obj, list):
        return any(contains_ref(v) for v in obj)
    return False


async def copy_blobs(redis, obj: Any, to_workflow: str) -> Any:
    """`obj` with every reference re-pointed to a copy in `to_workflow` (a replay
    keeps reused results even after the original run is gone from Redis)."""
    if is_ref(obj):
        if obj["run"] == to_workflow:
            return obj
        data = await redis.get(blob_key(obj["run"], obj["$blob"]))
        if data is None:
            return obj          # only in the archive: keep pointing there
        from . import run_guard
        await run_guard.write(redis, to_workflow, [("SET", blob_key(to_workflow, obj["$blob"]), data, "NX"),
                                                   ("SADD", run_blobs_key(to_workflow), obj["$blob"])], strict=True)
        return {**obj, "run": to_workflow}
    if isinstance(obj, dict):
        return {k: await copy_blobs(redis, v, to_workflow) for k, v in obj.items()}
    if isinstance(obj, list):
        return [await copy_blobs(redis, v, to_workflow) for v in obj]
    return obj


def size_hint(value: Any) -> Optional[int]:
    return value.get("size") if is_ref(value) else None
