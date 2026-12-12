"""
The archive: finished runs move from Redis into an object store, immutably.

Redis holds what is running and what finished recently. After
`archive.keep_in_redis_days` (separately for completed and failed runs) the
ArchiveWorker writes a run to the archive and then removes it from Redis:

    manifests/sha256/<hex>.json      the run manifest, by its digest (written once):
                                     state, definition, every task (status, result
                                     or blob reference, attempts, reused_from),
                                     events, lineage (replay_of, plan, replays)
    archived/<workflow id>.json      the run's pointer to its manifest (created once)
    runs/<workflow id>.json          a manifest written before 0.5.9 (read as before)
    blobs/sha256/<ab>/<rest>         large values, content-addressed - stored once
                                     across all runs (like git objects)
    lineage/<workflow id>/<replay>   replays started after the original was archived
    tasks/<task id>                  the run a task belongs to (lookups by task id)

Nothing in Redis points into the archive by key - readers fall back to it when a
run or blob is not in Redis (API, blob loading, replay). Archived runs older
than `archive.keep_in_archive_days` (0 = never) are retired - hidden and
refused, their content kept. Nothing is deleted from the archive in 0.5.9:
garbage collection reports unreferenced content (gc/report.json).

Backends: a directory (default, no setup) or any S3-compatible store (RustFS,
MinIO, AWS S3, ...) that supports create-only writes (If-None-Match) - checked
at startup; Garage up to v2.1.0 does not and is refused. The 0.5.9 archive
protocol (manifests by digest, create-only pointers, fenced commit):
core/archive_protocol.py.
"""

import uuid
import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .run_index import index_archived, unindex_archived, unindex_live, utc_timestamp
from .sharding import default_sharding
from . import run_graph

logger = logging.getLogger(__name__)

FORMAT = 1
GC_GRACE_SECONDS = 3600          # default; longer than the longest archiving (archive.max_archive_seconds)

# Fields the archive protocol writes into a run's state (the commit's tombstone) -
# not part of the run's manifest, so a manifest rebuilt after the commit has the
# same bytes as the one committed
ARCHIVE_STATE_FIELDS = ("archived_fence", "archived_manifest", "archived_generation", "archived_at")
from .statuses import WORKFLOW_ALL as ALL_STATUSES, WORKFLOW_FINAL_ORDERED as TERMINAL  # noqa: E402


# --------------------------------------------------------------------------- object stores

class ObjectStore:
    """Minimal object store: bytes by key ("runs/x.json", "blobs/sha256/ab/...")."""

    async def put(self, key: str, data: bytes) -> None: ...
    async def get(self, key: str) -> Optional[bytes]: ...
    async def exists(self, key: str) -> bool: ...
    async def delete(self, key: str) -> None: ...
    async def list(self, prefix: str) -> List[str]: ...
    # Create `key` only if it does not exist: True if this call created it,
    # False if it existed (its content untouched). The archive's authority
    # (archive pointers, retired run ids) relies on it - a store that cannot
    # do it is refused for archiving (verify_create_only), never overwritten.
    async def create(self, key: str, data: bytes) -> bool: ...
    # stats: {"count", "bytes", "capped"} of the objects under a prefix - at most
    # `cap` objects looked at (the System page's Storage tab)
    async def stats(self, prefix: str, cap: int = 100000) -> Dict[str, Any]: ...


class FileSystemStore(ObjectStore):
    def __init__(self, root: str):
        self.root = Path(os.path.expanduser(root))

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents:
            raise ValueError(f"invalid object key {key!r}")
        return path

    async def put(self, key: str, data: bytes) -> None:
        def write():
            path = self._path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            # unique per write: two writes of one key in one process (two archivers
            # storing the same blob) shared ".tmp<pid>" - one replace found it gone
            tmp = path.with_name(path.name + f".tmp{os.getpid()}-{uuid.uuid4().hex[:8]}")
            tmp.write_bytes(data)
            os.replace(tmp, path)            # atomic: readers never see half a file
        await asyncio.to_thread(write)

    async def create(self, key: str, data: bytes) -> bool:
        def write():
            path = self._path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".tmp{os.getpid()}-{uuid.uuid4().hex[:8]}")
            tmp.write_bytes(data)
            try:
                os.link(tmp, path)           # fails if `path` exists - exclusive, and complete when visible
                return True
            except FileExistsError:
                return False
            finally:
                tmp.unlink(missing_ok=True)
        return await asyncio.to_thread(write)

    async def get(self, key: str) -> Optional[bytes]:
        def read():
            try:
                return self._path(key).read_bytes()
            except FileNotFoundError:
                return None
        return await asyncio.to_thread(read)

    async def exists(self, key: str) -> bool:
        return await asyncio.to_thread(self._path(key).exists)

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(lambda: self._path(key).unlink(missing_ok=True))

    async def list(self, prefix: str) -> List[str]:
        def walk():
            base = self._path(prefix) if prefix else self.root
            if not base.exists():
                return []
            return sorted(str(p.relative_to(self.root)) for p in base.rglob("*")
                          if p.is_file() and ".tmp" not in p.name)
        return await asyncio.to_thread(walk)

    async def stats(self, prefix: str, cap: int = 100000) -> Dict[str, Any]:
        def walk():
            base = self._path(prefix) if prefix else self.root
            count = size = 0
            if base.exists():
                for p in base.rglob("*"):
                    if p.is_file() and ".tmp" not in p.name:
                        count += 1
                        size += p.stat().st_size
                        if count >= cap:
                            return {"count": count, "bytes": size, "capped": True}
            return {"count": count, "bytes": size, "capped": False}
        return await asyncio.to_thread(walk)


class S3Store(ObjectStore):
    """An S3-compatible store with conditional writes (RustFS, AWS S3, MinIO; not
    Garage up to v2.1.0 - refused by Archive.verify_create_only). Needs boto3."""

    def __init__(self, endpoint: Optional[str], bucket: str, region: str = "us-east-1",
                 access_key: Optional[str] = None, secret_key: Optional[str] = None):
        try:
            import boto3
            from botocore.config import Config
        except ImportError as e:
            raise RuntimeError("archive.backend s3 needs boto3: pip install 'gleitzeit[s3]'") from e
        self.bucket = bucket
        self.client = boto3.client(
            "s3", endpoint_url=endpoint or None, region_name=region,
            aws_access_key_id=access_key, aws_secret_access_key=secret_key,
            config=Config(signature_version="s3v4", retries={"max_attempts": 5, "mode": "standard"},
                          s3={"addressing_style": "path"}))
        self._bucket_checked = False

    async def _ensure_bucket(self):
        if self._bucket_checked:
            return
        def ensure():
            try:
                self.client.head_bucket(Bucket=self.bucket)
            except Exception:
                self.client.create_bucket(Bucket=self.bucket)
        await asyncio.to_thread(ensure)
        self._bucket_checked = True

    async def put(self, key: str, data: bytes) -> None:
        await self._ensure_bucket()
        await asyncio.to_thread(self.client.put_object, Bucket=self.bucket, Key=key, Body=data)

    async def create(self, key: str, data: bytes) -> bool:
        """A conditional PUT (If-None-Match: *): 412 when the key exists. A store
        that ignores the header overwrites - verify_create_only finds that and
        the archive refuses such a store."""
        await self._ensure_bucket()
        from botocore.exceptions import ClientError

        def put():
            try:
                self.client.put_object(Bucket=self.bucket, Key=key, Body=data, IfNoneMatch="*")
                return True
            except ClientError as e:
                code = str(e.response.get("Error", {}).get("Code", ""))
                status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if status == 412 or code in ("PreconditionFailed", "412"):
                    return False
                if status == 409 or code == "ConditionalRequestConflict":   # a concurrent create won
                    return False
                raise
        return await asyncio.to_thread(put)

    async def get(self, key: str) -> Optional[bytes]:
        await self._ensure_bucket()
        def read():
            try:
                return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
            except self.client.exceptions.NoSuchKey:
                return None
        return await asyncio.to_thread(read)

    async def exists(self, key: str) -> bool:
        await self._ensure_bucket()
        def head():
            try:
                self.client.head_object(Bucket=self.bucket, Key=key)
                return True
            except Exception:
                return False
        return await asyncio.to_thread(head)

    async def delete(self, key: str) -> None:
        await self._ensure_bucket()
        await asyncio.to_thread(self.client.delete_object, Bucket=self.bucket, Key=key)

    async def list(self, prefix: str) -> List[str]:
        await self._ensure_bucket()
        def page():
            keys, token = [], None
            while True:
                kwargs = {"Bucket": self.bucket, "Prefix": prefix}
                if token:
                    kwargs["ContinuationToken"] = token
                resp = self.client.list_objects_v2(**kwargs)
                keys += [o["Key"] for o in resp.get("Contents", [])]
                if not resp.get("IsTruncated"):
                    return sorted(keys)
                token = resp["NextContinuationToken"]
        return await asyncio.to_thread(page)

    async def stats(self, prefix: str, cap: int = 100000) -> Dict[str, Any]:
        await self._ensure_bucket()
        def walk():
            count = size = 0
            token = None
            while True:
                kwargs = {"Bucket": self.bucket, "Prefix": prefix}
                if token:
                    kwargs["ContinuationToken"] = token
                resp = self.client.list_objects_v2(**kwargs)
                for o in resp.get("Contents", []):
                    count += 1
                    size += o.get("Size", 0)
                if count >= cap:
                    return {"count": count, "bytes": size, "capped": bool(resp.get("IsTruncated"))}
                if not resp.get("IsTruncated"):
                    return {"count": count, "bytes": size, "capped": False}
                token = resp["NextContinuationToken"]
        return await asyncio.to_thread(walk)


# --------------------------------------------------------------------------- archive

def _id(workflow_id: str) -> str:
    """A run id as part of an object key: one path segment, nothing that walks -
    the store only checked that a path stays inside the archive, so
    `../runs/<victim>` replaced another run's entry (adversarial audit A02)."""
    # nor control characters (U+0000-U+001F, U+007F): defence in depth behind the
    # submission check, for ids that arrive another way (identifier review G6)
    if not workflow_id or "/" in workflow_id or "\\" in workflow_id or workflow_id in (".", "..") \
            or ".." in workflow_id.split("/") or any(ord(c) < 0x20 or ord(c) == 0x7F for c in workflow_id):
        raise ValueError(f"invalid run id for the archive: {workflow_id!r}")
    return workflow_id


def run_object(workflow_id: str) -> str:
    return f"runs/{_id(workflow_id)}.json"


def _digest_parts(digest: str) -> Tuple[str, str]:
    """`sha256:<64 hex>` split - anything else is refused: a key built from
    `sha256:../../runs/x.json` left the blob folder (audit 0.5.6, V5)."""
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(f"not a sha256 digest: {str(digest)[:80]!r}")
    algo, hexdigest = digest.split(":", 1)
    return algo, hexdigest


def blob_object(digest: str) -> str:
    algo, hexdigest = _digest_parts(digest)
    return f"blobs/{algo}/{hexdigest[:2]}/{hexdigest[2:]}"


def graph_object(address: str) -> str:
    """A run-graph object (definition, node, commit - core/commits.py)."""
    algo, hexdigest = _digest_parts(address)
    return f"objects/{algo}/{hexdigest[:2]}/{hexdigest[2:]}"


def seal_object(workflow_id: str, version: int) -> str:
    return f"seals/{_id(workflow_id)}/{version}.json"


def snapshot_object(workflow_id: str, version: int) -> str:
    return f"seals/{_id(workflow_id)}/{version}/manifest.json"


def manifest_object(digest: str) -> str:
    """A run manifest by its content (0.5.9): written once, never replaced - a
    stale archiver can leave an unused one, never change the one a run's
    pointer names."""
    _, hexdigest = _digest_parts(digest)
    return f"manifests/sha256/{hexdigest}.json"


def pointer_object(workflow_id: str) -> str:
    """A run's archive pointer (0.5.9): created once, naming its authoritative
    manifest - the archive's own record that the run was archived, readable
    without Redis."""
    return f"archived/{_id(workflow_id)}.json"


def canonical_bytes(value: Any) -> bytes:
    """Deterministic JSON: the same content gives the same bytes (and digest)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def digest_of_bytes(data: bytes) -> str:
    import hashlib
    return "sha256:" + hashlib.sha256(data).hexdigest()


class ArchiveIntegrityError(RuntimeError):
    """The archive contradicts what Redis committed (a pointer naming another
    manifest, a manifest that does not match its digest) - destructive steps
    stop; an administrator has to look (split brain, e.g. after a failover)."""


class CreateOnlyUnsupported(RuntimeError):
    """The storage did not keep an existing object when asked to create it -
    the archive's create-only records cannot be relied on there."""


def ref_object(workflow_id: str) -> str:
    """A run's ref: its HEAD commit - an external copy of the chain head."""
    return f"refs/runs/{workflow_id}.json"


class SealConflict(ValueError):
    """Another seal is in the archive under this run and version - the run's
    seals in Redis were changed or lost (core/evidence.anchor)."""


class Archive:
    def __init__(self, store: ObjectStore, settings: Optional[Dict[str, Any]] = None):
        self.store = store
        self.settings = settings or {}
        self._create_only: Optional[bool] = None

    async def get_run(self, workflow_id: str, retired_too: bool = False) -> Optional[Dict[str, Any]]:
        """A run's manifest: through its pointer (0.5.9 archives), else the
        manifest an earlier version wrote under runs/<id>.json. `archived_at`
        comes from the pointer (the manifest itself holds no time of archiving:
        two archivers of one run state write the same bytes).

        A **retired** run (archive retention) is not returned - its retired
        marker decides, also when an interrupted retention left its pointer;
        its content stays in the archive. `retired_too`: administrative
        inspection only (`gleitzeit retired show`, local access to the archive).
        Without the key of a retired marker in this archive the check cannot be
        made: RetiredKeysUnavailable (fail closed)."""
        if not retired_too and await self.is_retired(workflow_id):
            return None
        pointer = await self.get_pointer(workflow_id)
        if pointer is None and retired_too:            # retired: its marker names the manifest
            from . import retired_ids
            marker = await retired_ids.marker(self, workflow_id)
            if marker and marker.get("manifest"):
                pointer = {"manifest": marker["manifest"], "archived_at": marker.get("archived_at")}
        if pointer:
            manifest = await self.get_manifest(pointer["manifest"])
            if manifest is None:
                raise ArchiveIntegrityError(f"{workflow_id}: its pointer names manifest {pointer['manifest'][:23]}..., "
                                            f"which is missing or does not match its digest")
            return {**manifest, "archived_at": pointer.get("archived_at")}
        data = await self.store.get(run_object(workflow_id))
        return json.loads(data) if data else None

    async def is_retired(self, workflow_id: str) -> bool:
        """Retired by archive retention (core/retired_ids.py) - authoritative for
        visibility. Raises RetiredKeysUnavailable when it cannot be told."""
        from . import retired_ids
        return await retired_ids.is_retired(self, workflow_id)

    # ---- create-only records (0.5.9 archive protocol)

    async def verify_create_only(self) -> bool:
        """Probe the storage once: a second create of one key must be refused
        and leave the first content. Cached; False means the archive protocol
        refuses this storage (no fallback to overwriting)."""
        if self._create_only is None:
            key = f"probe/create-only-{uuid.uuid4().hex}"
            try:
                first = await self.store.create(key, b"first")
                second = await self.store.create(key, b"second")
                kept = await self.store.get(key)
                self._create_only = bool(first) and second is False and kept == b"first"
            except Exception as e:
                logger.error(f"Archive storage: create-only writes could not be checked: {e}")
                self._create_only = False
            finally:
                try:
                    await self.store.delete(key)
                except Exception:
                    pass
            if not self._create_only:
                logger.error("Archive storage does not keep an existing object on a create-only write - "
                             "archiving runs is refused on it (see docs/features/archive.md)")
        return self._create_only

    async def put_manifest(self, data: bytes) -> str:
        """Store manifest bytes under their digest (written once; the same bytes
        again change nothing) and read them back. Returns the digest."""
        digest = digest_of_bytes(data)
        key = manifest_object(digest)
        await self.store.create(key, data)
        if await self.store.get(key) != data:
            raise ArchiveIntegrityError(f"manifest {digest[:23]}... does not read back as written")
        return digest

    async def get_manifest(self, digest: str) -> Optional[Dict[str, Any]]:
        """A manifest by digest - None if missing or not matching its digest."""
        data = await self.store.get(manifest_object(digest))
        if data is None or digest_of_bytes(data) != digest:
            return None
        return json.loads(data)

    async def has_manifest(self, digest: str) -> bool:
        data = await self.store.get(manifest_object(digest))
        return data is not None and digest_of_bytes(data) == digest

    async def get_pointer(self, workflow_id: str) -> Optional[Dict[str, Any]]:
        data = await self.store.get(pointer_object(workflow_id))
        return json.loads(data) if data else None

    async def create_pointer(self, workflow_id: str, record: Dict[str, Any]) -> Dict[str, Any]:
        """Create the run's pointer, or find the one there. Returns the pointer
        as read back: the caller compares its manifest with the committed one
        (the same: done or recovered; another: ArchiveIntegrityError)."""
        if not await self.verify_create_only():
            raise CreateOnlyUnsupported("the archive storage does not support create-only writes")
        await self.store.create(pointer_object(workflow_id), canonical_bytes(record))
        pointer = await self.get_pointer(workflow_id)
        if not pointer:
            raise ArchiveIntegrityError(f"{workflow_id}: its pointer does not read back")
        return pointer

    async def archived_ids(self) -> List[str]:
        """Every archived run not retired: 0.5.9 pointers, earlier runs/<id>.json
        manifests. Retired runs (their marker decides, also with a pointer left
        by an interrupted retention) are excluded - their files stay."""
        ids = {k[len("archived/"):-len(".json")] for k in await self.store.list("archived/") if k.endswith(".json")}
        ids |= {k[len("runs/"):-len(".json")] for k in await self.store.list("runs/") if k.endswith(".json")}
        return sorted([wf for wf in ids if not await self.is_retired(wf)])

    async def is_archived(self, workflow_id: str) -> bool:
        """The run id is in the archive - a pointer or an earlier manifest."""
        try:
            return (await self.store.exists(pointer_object(workflow_id))
                    or await self.store.exists(run_object(workflow_id)))
        except ValueError:
            return False                       # not a valid archive id: never archived under it

    async def get_blob(self, digest: str) -> Optional[bytes]:
        return await self.store.get(blob_object(digest))

    async def put_blob(self, digest: str, data: bytes) -> None:
        # content-addressed: the bytes are the digest's - read again after the
        # run was verified, a value changed in between went into the archive
        # as the original (adversarial audit V02)
        from .blobs import digest_of
        if digest_of(data) != digest:
            raise ValueError(f"blob {digest[:23]}...: its content does not match its digest - not archived")
        key = blob_object(digest)
        if not await self.store.exists(key):        # content-addressed: write once
            await self.store.put(key, data)

    async def put_run(self, manifest: Dict[str, Any]) -> None:
        """A manifest in the format before 0.5.9 (runs/<id>.json, mutable) -
        archiving no longer writes it; kept for tests of reading earlier archives."""
        await self.store.put(run_object(manifest["workflow_id"]),
                             json.dumps(manifest, default=str).encode())

    async def put_object(self, address: str, data: bytes) -> None:
        key = graph_object(address)
        if not await self.store.exists(key):        # content-addressed: write once
            await self.store.put(key, data)

    async def get_object(self, address: str) -> Optional[bytes]:
        return await self.store.get(graph_object(address))

    async def put_seal(self, workflow_id: str, version: int, data: bytes) -> None:
        """A run's evidence seal (core/evidence.py), written once: the same seal
        again is a no-op, another one under its address is refused."""
        key = seal_object(workflow_id, version)
        existing = await self.store.get(key)
        if existing is None:
            await self.store.put(key, data)
        elif existing != data:
            raise SealConflict(f"seal {version} of {workflow_id} is in the archive already - with other content")

    async def get_seal(self, workflow_id: str, version: int) -> Optional[bytes]:
        return await self.store.get(seal_object(workflow_id, version))

    async def put_snapshot(self, workflow_id: str, version: int, manifest: Dict[str, Any]) -> None:
        """The run as seal `version` sealed it, kept before it is reopened -
        earlier evidence stays checkable. Written once, read back."""
        key = snapshot_object(workflow_id, version)
        if await self.store.exists(key):
            return
        data = json.dumps(manifest, default=str).encode()
        await self.store.put(key, data)
        if await self.store.get(key) != data:
            raise RuntimeError(f"snapshot {version} of {workflow_id} does not read back")

    async def get_snapshot(self, workflow_id: str, version: int) -> Optional[Dict[str, Any]]:
        data = await self.store.get(snapshot_object(workflow_id, version))
        return json.loads(data) if data else None

    async def get_ref(self, workflow_id: str) -> Optional[Dict[str, Any]]:
        data = await self.store.get(ref_object(workflow_id))
        return json.loads(data) if data else None

    async def put_ref(self, workflow_id: str, head: str, version: int, redis=None) -> None:
        """Move the ref forward (never back: backups may arrive out of order).

        Read, check, write - with `redis`, under a lock per run, so two updates
        at once (an archive worker per machine, a backup next to archive_run)
        cannot both read the old version and the older write land last: that
        moved the ref back."""
        if redis is None:
            return await self._put_ref(workflow_id, head, version)
        from .sharding import default_sharding
        lock = redis.lock(f"{{shard:{default_sharding.get_shard(workflow_id)}}}:archive:ref_lock:{workflow_id}",
                          timeout=60, blocking_timeout=60)
        async with lock:
            await self._put_ref(workflow_id, head, version)

    async def _put_ref(self, workflow_id: str, head: str, version: int) -> None:
        current = await self.get_ref(workflow_id)
        if current and int(current.get("version", -1)) >= version:
            return
        await self.store.put(ref_object(workflow_id), json.dumps(
            {"workflow_id": workflow_id, "head": head, "version": version,
             "updated_at": datetime.utcnow().isoformat()}).encode())

    async def put_task_index(self, task_id: str, workflow_id: str) -> None:
        await self.store.put(f"tasks/{task_id}", workflow_id.encode())

    async def workflow_of_task(self, task_id: str) -> Optional[str]:
        data = await self.store.get(f"tasks/{task_id}")
        return data.decode() if data else None

    async def add_replay(self, original: str, replay: str) -> None:
        await self.store.put(f"lineage/{original}/{replay}", b"")

    async def replays_of(self, workflow_id: str) -> List[str]:
        return [k.rsplit("/", 1)[-1] for k in await self.store.list(f"lineage/{workflow_id}/")]


_archive: Optional[Archive] = None
_archive_config: Optional[Dict[str, Any]] = None


def _env(name: str, default: Any = None) -> Any:
    """An environment variable overrides the file - when it is set and not empty."""
    return os.environ.get(name) or default


def archive_settings(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if config is None:
        try:
            from .config_manager import load_config
            config = load_config() or {}
        except Exception:
            config = {}
    settings = dict(config.get("archive") or {})
    settings.setdefault("enabled", True)
    settings.setdefault("backend", "filesystem")
    # GLEITZEIT_ARCHIVE_* win over the file (the path used to apply only when
    # the file set none - and the shipped file sets one)
    settings["backend"] = _env("GLEITZEIT_ARCHIVE_BACKEND", settings["backend"])
    settings["path"] = _env("GLEITZEIT_ARCHIVE_PATH", settings.get("path") or "~/.gleitzeit/archive")
    keep = settings.get("keep_in_redis_days") or {}
    settings["keep_in_redis_days"] = {"completed": float(keep.get("completed", 7)),
                                      "failed": float(keep.get("failed", 30))}
    settings["keep_in_archive_days"] = float(settings.get("keep_in_archive_days", 0) or 0)
    settings["interval_seconds"] = float(settings.get("interval_seconds", 60))
    # what archived runs keep in Redis for lists (core/run_index.trim_summaries); 0 = forever
    settings["keep_task_summaries_days"] = float(settings.get("keep_task_summaries_days", 30) or 0)
    settings["keep_run_summaries_days"] = float(settings.get("keep_run_summaries_days", 365) or 0)
    # the archive protocol's timing (0.5.9): an archiver's lease (renewed every
    # third of it while it works), the longest it may work on one run, and the
    # grace period before garbage collection removes an unreferenced object -
    # longer than the longest archiving, or a run still being archived could
    # lose objects it wrote first (refused at startup otherwise)
    settings["lease_seconds"] = float(settings.get("lease_seconds", 300))
    settings["max_archive_seconds"] = float(settings.get("max_archive_seconds", 1800))
    settings["gc_grace_seconds"] = float(settings.get("gc_grace_seconds", GC_GRACE_SECONDS))
    check_timing(settings)
    return settings


def check_timing(settings: Dict[str, Any]) -> None:
    """Refuse timing that breaks the archive protocol's assumptions."""
    lease, longest = settings["lease_seconds"], settings["max_archive_seconds"]
    if lease < 3:
        raise ValueError(f"archive.lease_seconds must be at least 3 (is {lease:g})")
    if longest < lease:
        raise ValueError(f"archive.max_archive_seconds ({longest:g}) must be at least archive.lease_seconds ({lease:g})")
    # gc_grace_seconds: accepted, not used in 0.5.9 - garbage collection deletes
    # no archive content (it reports), so no grace period protects anything;
    # a later compaction will define its own coordination


def get_archive(config: Optional[Dict[str, Any]] = None) -> Optional[Archive]:
    """The configured archive (cached), or None if disabled."""
    global _archive, _archive_config
    if _archive is not None and config is None:
        return _archive
    settings = archive_settings(config)
    if not settings.get("enabled"):
        return None
    archive = Archive(archive_store(settings), settings)
    if config is None:
        _archive, _archive_config = archive, settings
    return archive


def archive_store(settings: Dict[str, Any]) -> ObjectStore:
    """The archive's storage - a folder or S3 - also when archiving runs is off
    (the files of runs are kept there either way, core/files.py)."""
    if settings["backend"] == "s3":
        s3 = settings.get("s3") or {}
        store = S3Store(
            endpoint=_env("GLEITZEIT_S3_ENDPOINT", s3.get("endpoint")),
            bucket=_env("GLEITZEIT_S3_BUCKET", s3.get("bucket", "gleitzeit")),
            region=s3.get("region", "us-east-1"),
            access_key=_env("GLEITZEIT_S3_ACCESS_KEY", s3.get("access_key")),
            secret_key=_env("GLEITZEIT_S3_SECRET_KEY", s3.get("secret_key")))
    else:
        store = FileSystemStore(settings["path"])
    return store


# --------------------------------------------------------------------------- finished index

def finished_index_key(shard: int) -> bytes:
    return f"{{shard:{shard}}}:workflows:finished".encode()


# the status indexes of runs that have not finished
ACTIVE_INDEXES = ("submitted", "running", "waiting", "scheduled", "paused")


async def mark_finished(redis, workflow_id: str, when: Optional[float] = None,
                        status: Optional[str] = None) -> None:
    """Record that a run reached a final status (for the archiver) - and compute
    its checks once, in the background (core/run_checks.record: the lists show
    them; nothing in finishing the run waits for it)."""
    from . import run_guard
    shard = default_sharding.get_shard(workflow_id)
    score = repr(float(when or time.time()))
    # (`status`: given by a caller that writes it after this call)
    if status is None:
        status = _text(await redis.hget(default_sharding.get_workflow_key("state", workflow_id).encode(), b"status"))
    state = default_sharding.get_workflow_key("state", workflow_id)
    # out of the indexes of active runs, into its final status's: a finished run
    # stayed in by_status:running - counted as running by /metrics and checked
    # by every reconciliation cycle (audit 0.5.6, C7). A new finish generation -
    # a sealer of an earlier one (the run was resumed meanwhile) cannot commit;
    # the seal: once it has settled (core/evidence.py). One guarded write: none
    # of it for a run that is gone or committed to the archive (criterion R1)
    ops = [("ZADD", finished_index_key(shard), score, workflow_id)]
    ops += [("ZREM", f"{{shard:{shard}}}:workflows:by_status:{active}", workflow_id) for active in ACTIVE_INDEXES]
    if status and status not in ACTIVE_INDEXES:
        ops.append(("ZADD", f"{{shard:{shard}}}:workflows:by_status:{status}", score, workflow_id))
    ops += [("HINCRBY", state, b"finish_generation", 1), ("HSET", state, b"evidence_state", b"pending")]
    if await run_guard.write(redis, workflow_id, ops):
        return
    for job in (_record_checks(redis, workflow_id), _seal(redis, workflow_id)):
        task = asyncio.ensure_future(job)
        _BACKGROUND.add(task)
        task.add_done_callback(_BACKGROUND.discard)


_BACKGROUND: set = set()          # running check computations (a reference keeps them alive)


async def _seal(redis, workflow_id: str) -> None:
    from .evidence import seal_when_settled
    await seal_when_settled(redis, workflow_id)


async def _record_checks(redis, workflow_id: str) -> None:
    from .run_checks import record
    try:
        await asyncio.sleep(0.5)            # let the last task's state settle
        await record(redis, workflow_id)
    except Exception as e:                  # the checks are a convenience - never the run's problem
        logger.warning(f"Could not compute the checks of {workflow_id}: {e}")


async def unmark_finished(redis, workflow_id: str) -> None:
    """A finished run became active again (resume)."""
    from . import run_guard
    shard = default_sharding.get_shard(workflow_id)
    state = default_sharding.get_workflow_key("state", workflow_id)
    await run_guard.write(redis, workflow_id, [
        ("ZREM", finished_index_key(shard), workflow_id), ("HDEL", state, b"checks"),
        ("HINCRBY", state, b"finish_generation", 1)])          # a sealer still at work cannot commit


async def index_finished_runs(redis) -> int:
    """Add finished runs that are missing from the index (runs from before it
    existed). One SCAN, at archiver start."""
    added = 0
    async for key in redis.scan_iter(match=b"{shard:*}:workflow:state:*", count=1000):
        status, completed_at, submitted = await redis.hmget(key, [b"status", b"completed_at", b"submitted_at"])
        if status is None or status.decode() not in TERMINAL:
            continue
        workflow_id = key.decode().split(":workflow:state:", 1)[1]
        when = _timestamp(completed_at) or _timestamp(submitted) or time.time()
        shard = default_sharding.get_shard(workflow_id)
        added += await redis.zadd(finished_index_key(shard), {workflow_id.encode(): when}, nx=True)
    return added


def _timestamp(raw) -> Optional[float]:
    return utc_timestamp(raw)     # server timestamps are naive UTC


# --------------------------------------------------------------------------- a run's keys

def _text(v) -> str:
    return v.decode() if isinstance(v, bytes) else ("" if v is None else str(v))


async def _definition(redis, workflow_id: str) -> Dict[str, Any]:
    raw = await redis.hget(default_sharding.get_workflow_key("data", workflow_id).encode(), b"workflow")
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}       # `null`: a run cancelled before it was stored


async def _graph_tasks(redis, workflow_id: str) -> List[Dict[str, Any]]:
    """The run's tasks at HEAD (definition + added) - not the definition alone."""
    graph = await run_graph.load(redis, workflow_id)
    return list(graph.tasks) if graph else []


WORKFLOW_KEY_KINDS = ("state", "data", "status", "dependency:graph", "tasks", "signals", "replay", "replays",
                      "graph:objects", "graph:commits", "graph:nodes",
                      "blobs", "tasks:completed", "tasks:failed", "tasks:failure_counted", "tasks:absorbed", "tasks:running", "tasks:blocked",
                      "tasks:skipped", "tasks:cancelled", "tasks:pending", "tasks:waiting",
                      # map / loop once-guards (dependency_worker._once)
                      "tasks:expanded", "tasks:loop_steps", "tasks:collected",
                      "tasks:expanded:holders", "tasks:loop_steps:holders", "tasks:collected:holders",
                      "tasks:limited", "seals", "retry_seen", "signals:delivering")


async def run_keys(redis, workflow_id: str, definition: Optional[Dict[str, Any]] = None) -> List[str]:
    """Every per-run key in Redis (no SCAN): derived from the definition and the
    run's own sets. Global indexes are handled in delete_run."""
    from .task_record import attempts_key
    shard = default_sharding.get_shard(workflow_id)
    definition = definition if definition is not None else await _definition(redis, workflow_id)
    tasks = list(definition.get("tasks", [])) + await _graph_tasks(redis, workflow_id)
    task_ids = {t["id"] for t in tasks if t.get("id")}
    task_ids |= set(await run_graph.task_ids(redis, workflow_id))     # the per-run task index

    keys = [default_sharding.get_workflow_key(kind, workflow_id) for kind in WORKFLOW_KEY_KINDS]
    keys += [f"{{shard:{shard}}}:events:{workflow_id}"]
    keys += [f"{{shard:{shard}}}:log:workflow:{workflow_id}:{lvl}" for lvl in ("errors", "info", "debug", "warning")]
    keys += [f"{{shard:{shard}}}:logs:run:{workflow_id}"]         # its log lines (since 0.5.3)
    for tid in task_ids:
        keys += [default_sharding.get_task_key(tid, workflow_id), attempts_key(tid, workflow_id),
                 default_sharding.get_signal_key("metadata", workflow_id, tid),
                 default_sharding.get_timer_key("metadata", workflow_id, tid)]
    # signal waiter sets are per signal name
    for t in tasks:
        params = t.get("params") or {}
        names = list(params.get("signal_names") or []) + ([params["signal_name"]] if params.get("signal_name") else [])
        keys += [default_sharding.get_signal_key("waiters", workflow_id, n) for n in names]
    keys.append(default_sharding.get_timer_key("pending", workflow_id))
    # blobs of this run
    from .blobs import blob_key
    for digest in await redis.smembers(default_sharding.get_workflow_key("blobs", workflow_id).encode()):
        keys.append(blob_key(workflow_id, _text(digest)).decode())
    return sorted(set(keys))


async def delete_run(redis, workflow_id: str) -> int:
    """Remove a run from Redis completely - its keys and its entries in global
    indexes. Returns the number of keys deleted."""
    from .timers import due_index_key
    from ..workers.signal_worker import SIGNALS_ANNOUNCED
    shard = default_sharding.get_shard(workflow_id)
    definition = await _definition(redis, workflow_id)
    graph_tasks = await _graph_tasks(redis, workflow_id) or list(definition.get("tasks", []))
    keys = await run_keys(redis, workflow_id, definition)
    task_ids = [t["id"] for t in graph_tasks if t.get("id")]

    deleted = 0
    # the state first: a writer arriving meanwhile finds no run and writes
    # nothing (core/run_guard.py) - deleted last, it could recreate keys
    state = default_sharding.get_workflow_key("state", workflow_id)
    deleted += await redis.delete(state.encode())
    keys = [k for k in keys if k != state]
    for i in range(0, len(keys), 200):
        deleted += await redis.delete(*[k.encode() for k in keys[i:i + 200]])
    # entries in shared indexes
    wf = workflow_id.encode()
    for status in ALL_STATUSES:
        await redis.zrem(f"{{shard:{shard}}}:workflows:by_status:{status}".encode(), wf)
    await redis.zrem(finished_index_key(shard), wf)
    await redis.srem(f"{{shard:{shard}}}:index:workflows".encode(), wf)
    await unindex_live(redis, workflow_id)
    await redis.hdel(b"{shard:0}:index:workflow_shards", wf)
    if task_ids:
        await redis.hdel(run_graph.TASK_WORKFLOW_INDEX, *[t.encode() for t in task_ids])
        await redis.zrem(due_index_key(shard).encode(),
                         *[default_sharding.get_timer_key("metadata", workflow_id, t).encode() for t in task_ids])
    # announced signals and retry bookkeeping (no hash tag: deleted one by one)
    for t in graph_tasks:
        params = t.get("params") or {}
        for name in list(params.get("signal_names") or []) + ([params["signal_name"]] if params.get("signal_name") else []):
            registry = f"signal:registry:{workflow_id}:{name}"
            deleted += await redis.delete(registry.encode())
            await redis.srem(SIGNALS_ANNOUNCED, registry.encode())
    retry_keys = [f"retry:config:workflow:{workflow_id}", f"retry:budget:workflow:{workflow_id}",
                  f"retry:budget:refill:workflow:{workflow_id}",
                  f"retry:metrics:{workflow_id}", f"retry:metrics:window:{workflow_id}"]
    retry_keys += [f"retry:{kind}:task:{workflow_id}:{t}" for t in task_ids for kind in ("config", "metrics")]
    for k in retry_keys:
        deleted += await redis.delete(k.encode())
    return deleted


# --------------------------------------------------------------------------- manifest

def _decode_hash(h: Dict) -> Dict[str, Any]:
    out = {}
    for k, v in h.items():
        key, text = _text(k), _text(v)
        if key in ("result",):
            try:
                out[key] = json.loads(text)
                continue
            except ValueError:
                pass
        out[key] = text
    return out


async def build_manifest(redis, workflow_id: str, events: bool = True) -> Dict[str, Any]:
    """Everything about a run, for the archive (and for its report - core/report.py -
    which needs no events)."""
    from .task_record import get_attempts
    shard = default_sharding.get_shard(workflow_id)
    state = _decode_hash(await redis.hgetall(default_sharding.get_workflow_key("state", workflow_id).encode()))
    for field in ARCHIVE_STATE_FIELDS:
        state.pop(field, None)
    from . import commits
    definition = await _definition(redis, workflow_id)
    tasks = []
    for t in await _graph_tasks(redis, workflow_id) or definition.get("tasks", []):
        h = _decode_hash(await redis.hgetall(default_sharding.get_task_key(t["id"], workflow_id).encode()))
        tasks.append({"task_id": t["id"], "key": t.get("key", t["id"]), "state": h,
                      "attempts": await get_attempts(redis, workflow_id, t["id"])})
    event_list = []
    for msg_id, fields in (await redis.xrange(f"{{shard:{shard}}}:events:{workflow_id}".encode()) if events else []):
        event_list.append({"id": _text(msg_id), **{_text(k): _text(v) for k, v in fields.items()}})
    plan = {_text(k): _text(v) for k, v in
            (await redis.hgetall(default_sharding.get_workflow_key("replay", workflow_id).encode())).items()}
    replays = [_text(m) for m in await redis.zrange(default_sharding.get_workflow_key("replays", workflow_id).encode(), 0, -1)]
    digests = sorted(_text(d) for d in await redis.smembers(default_sharding.get_workflow_key("blobs", workflow_id).encode()))
    return {
        "format": FORMAT,
        "workflow_id": workflow_id,
        "name": state.get("name"),
        "status": state.get("status"),
        "submitted_at": state.get("submitted_at"),
        "completed_at": state.get("completed_at") or state.get("failed_at") or state.get("cancelled_at"),
        # no "archived_at": the time of archiving is the pointer's - the manifest
        # is content-addressed, the same run state gives the same bytes (0.5.9)
        "state": state,
        "definition": definition,
        "tasks": tasks,
        # the run's history (core/commits.py): commit addresses in order, every
        # object, and the tasks added after v0 - verifiable by re-hashing
        "graph": {
            "commits": [_text(a) for a in await redis.lrange(commits.commits_key(workflow_id), 0, -1)],
            "objects": {_text(k): json.loads(v) for k, v in
                        (await redis.hgetall(commits.objects_key(workflow_id))).items()},
            "added": await commits.added_entries(redis, workflow_id),
        },
        "events": event_list,
        "lineage": {"replay_of": state.get("replay_of"), "plan": plan or None, "replays": replays},
        "blobs": digests,
        "seals": [json.loads(x) for x in await redis.lrange(default_sharding.get_workflow_key("seals", workflow_id).encode(), 0, -1)],
    }


class RunChanged(RuntimeError):
    """The run is not the one that was checked any more (resumed, or finished
    again) - it is not archived; the next round checks it anew."""


async def archive_run(redis, archive: Archive, workflow_id: str,
                      manifest: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Archive one run through the archive protocol (core/archive_protocol.py):
    stage, fenced commit, pointer, purge. `manifest`: the one whose evidence was
    verified - committed as it is (audit 0.5.6, V8). Raises RunChanged if the
    run is not the one that was checked any more, RuntimeError if it was not
    archived for another reason; returns the manifest."""
    from . import archive_protocol

    async def checked(redis_, archive_, wf):
        return None, manifest if manifest is not None else await build_manifest(redis_, wf)
    out = await archive_protocol.archive_one(redis, archive, workflow_id, protocol_settings(archive), verify=checked)
    if out["outcome"] != "archived":
        if "changed" in out.get("why", ""):
            raise RunChanged(f"{workflow_id} changed since it was checked - not archived")
        raise RuntimeError(f"{workflow_id} not archived: {out.get('why')}")
    return await archive.get_run(workflow_id)


def protocol_settings(archive: "Archive") -> Dict[str, Any]:
    """The archive's settings with the protocol's timing filled in."""
    base = archive_settings({"archive": {}})
    return {**base, **{k: v for k, v in (archive.settings or {}).items() if v is not None}}


async def runs_due(redis, settings: Dict[str, Any], now: Optional[float] = None, limit: int = 100) -> List[str]:
    """Finished runs whose time in Redis is over (oldest first)."""
    now = now or time.time()
    keep = settings["keep_in_redis_days"]
    oldest_kept = now - min(keep["completed"], keep["failed"]) * 86400
    due = []
    for shard in range(default_sharding.num_shards):
        for raw, score in await redis.zrangebyscore(finished_index_key(shard), "-inf", oldest_kept,
                                                    start=0, num=limit, withscores=True):
            wf = _text(raw)
            status = _text(await redis.hget(default_sharding.get_workflow_key("state", wf).encode(), b"status"))
            days = keep["failed"] if status in ("failed", "cancelled") else keep["completed"]
            if score <= now - days * 86400:
                due.append(wf)
    return due[:limit]


async def finished_runs(redis, after: Optional[float] = None, before: Optional[float] = None,
                        statuses: Optional[List[str]] = None, limit: Optional[int] = None) -> List[str]:
    """Finished runs still in Redis, oldest finish first - by finish time
    (epoch seconds; `after` <= finished <= `before`) and status. From the
    index {shard:N}:workflows:finished, no keyspace scan."""
    found = []
    for shard in range(default_sharding.num_shards):
        for raw, score in await redis.zrangebyscore(finished_index_key(shard), after if after is not None else "-inf",
                                                    before if before is not None else "+inf", withscores=True):
            found.append((score, _text(raw)))
    found.sort()
    ids = [wf for _, wf in found]
    if statuses:
        wanted = set(statuses) | ({"cancelled"} if "failed" in statuses else set())
        kept = []
        for wf in ids:
            status = _text(await redis.hget(default_sharding.get_workflow_key("state", wf).encode(), b"status"))
            if status in wanted:
                kept.append(wf)
        ids = kept
    return ids[:limit] if limit else ids


async def _evidence_before_archiving(redis, archive: "Archive", workflow_id: str):
    """A run leaves Redis only sealed and verified (deep) - never evidence lost
    to a failed check (docs/design/evidence.md, failure policy). (None, the
    verified manifest): go on - archive that one; else (why it stays, None)."""
    from . import evidence
    state = default_sharding.get_workflow_key("state", workflow_id).encode()
    sealed, generation, version = await redis.hmget(state, [b"sealed_generation", b"finish_generation",
                                                            b"evidence_version"])
    seals = await redis.llen(default_sharding.get_workflow_key("seals", workflow_id).encode())
    # not sealed for this finish - or a seal recorded and not appended (a seal
    # script that failed part way; seal() completes it)
    if sealed is None or sealed != (generation or b"0") or seals < int(version or 0):
        result = await evidence.seal(redis, workflow_id, retrospective=True, archive=archive)   # a late seal
        if result["outcome"] not in ("sealed", "already"):
            return f"not sealed ({result['outcome']})", None
    manifest = await build_manifest(redis, workflow_id)
    check = await evidence.verify(manifest, live=redis, archive=archive, deep=True)
    await evidence.record_outcome(redis, workflow_id, check)
    if check.get("verified") is False:
        logger.error(f"{workflow_id} is not archived: its evidence does not match its seal "
                     f"(changed: {', '.join(check.get('changed') or [])}; {'; '.join(check.get('problems') or [])})")
        return "evidence does not match its seal - kept in Redis", None
    return None, manifest


async def archive_now(redis, archive: Archive, workflow_ids: List[str], owner: str = "archive") -> Dict[str, Any]:
    """Archive these runs now, whatever keep_in_redis_days says - as the
    ArchiveWorker does when their time is over: through the archive protocol
    (core/archive_protocol.py), only finished runs. Returns {"archived": [ids],
    "skipped": {id: why}, "failed": {id: error}}; a run that fails stays in Redis."""
    from . import archive_protocol
    from .statuses import workflow_finished
    settings = protocol_settings(archive)
    out: Dict[str, Any] = {"archived": [], "skipped": {}, "failed": {}}
    for wf in workflow_ids:
        status = _text(await redis.hget(default_sharding.get_workflow_key("state", wf).encode(), b"status"))
        if not status:
            try:
                archived = await archive.is_archived(wf)
            except Exception:
                archived = False
            out["skipped"][wf] = "already archived" if archived else "not found"
            continue
        if not workflow_finished(status):
            out["skipped"][wf] = f"not finished ({status})"
            continue
        try:
            result = await archive_protocol.archive_one(redis, archive, wf, settings, owner=owner)
        except Exception as e:
            logger.error(f"Archiving {wf} failed (it stays in Redis): {e}", exc_info=True)
            out["failed"][wf] = str(e)
            continue
        if result["outcome"] == "archived":
            out["archived"].append(wf)
        elif result["outcome"] == "skipped":
            out["skipped"][wf] = result["why"]
        else:
            out["failed"][wf] = result["why"]
    return out


GC_REPORT = "gc/report.json"           # the last report of unreferenced content (nothing is deleted)


# Retention removes these records of a retired run - its own, never content a
# run needs for reconstruction or deep verification (amended criterion G1;
# tests/test_archive_deletion_guard.py allow-lists exactly these deletions).
RETIRED_RUN_RECORDS = ("the pointer archived/<id>.json", "the task lookups tasks/<task id> of its tasks",
                       "its lineage markers lineage/<id>/<replay>", "its history ref refs/runs/<id>.json")


async def collect_garbage(archive: Archive, now: Optional[float] = None, redis=None, hooks=None) -> Dict[str, Any]:
    """Retention, then a read-only report of unreferenced archive content (0.5.9).

    **Nothing of the archive's content is deleted** - manifests (also runs/<id>.json
    of earlier versions), blobs, graph objects, seals, snapshots stay. An online
    delete cannot be made safe against a run published meanwhile (independent
    validation of 0.5.9 RC1, A1/A2); compaction is deferred to a later release.

    1. Retention (keep_in_archive_days): a run archived longer ago is **retired
       logically**: its retired marker (core/retired_ids.py; with its manifest
       digest) is created and read back BEFORE its pointer is removed - its id is
       never free (R3, G3). Then the run's own records go (RETIRED_RUN_RECORDS);
       its content stays and is no longer listed or found by its id.
    2. Report: manifests, blobs and graph objects nothing refers to (no pointer,
       no Redis commit, no manifest present, no live run's history) - counted, not
       deleted; written to gc/report.json. Without Redis nothing is reported as
       unreferenced (what Redis committed is unknown).

    `hooks` (tests): "retired" after a marker, "marked" after the mark, and
    "before_delete" for each object the report names - where 0.5.8 and RC1
    deleted it."""
    from . import retired_ids
    from .archive_protocol import committed_runs, tombstone
    hooks = hooks or {}
    now = now or time.time()
    days = archive.settings.get("keep_in_archive_days", 0)
    retired = 0

    # 1. retention - logical
    if days:
        cutoff = now - days * 86400
        every = {k[len("archived/"):-len(".json")] for k in await archive.store.list("archived/") if k.endswith(".json")}
        every |= {k[len("runs/"):-len(".json")] for k in await archive.store.list("runs/") if k.endswith(".json")}
        for wf in sorted(every):
            pointer = await archive.get_pointer(wf)
            manifest = await archive.get_run(wf, retired_too=True) or {}
            if await archive.is_retired(wf):
                if not pointer and not await archive.store.exists(ref_object(wf)):
                    continue                    # retired before: its own records are gone
                # an interrupted retention (marker made, records left): completed below
            else:
                archived = _timestamp((pointer or {}).get("archived_at") or manifest.get("archived_at")) or 0
                if not archived or archived >= cutoff:
                    continue
                await retired_ids.retire(archive, wf, (pointer or {}).get("archived_at") or manifest.get("archived_at"),
                                         manifest=(pointer or {}).get("manifest"))
                if "retired" in hooks:
                    await hooks["retired"](wf)
            # the retired run's own records (never content: G1 as amended)
            for task in manifest.get("tasks", []):
                lookup = f"tasks/{task['task_id']}"
                if (await archive.store.get(lookup) or b"").decode() == wf:   # this run's lookup only
                    await archive.store.delete(lookup)
            for marker in await archive.store.list(f"lineage/{wf}/"):
                await archive.store.delete(marker)
            await archive.store.delete(pointer_object(wf))
            await archive.store.delete(ref_object(wf))           # last: its absence says "done"
            if redis is not None:
                await unindex_archived(redis, wf)
            retired += 1
    if retired:
        logger.warning(f"Archive retention retired {retired} run(s) logically - their content stays in the "
                       f"archive (no data is erased; see docs/features/archive.md)")

    # 2. report - read only
    report: Dict[str, Any] = {"runs": retired, "unreferenced": {"manifests": 0, "blobs": 0, "objects": 0},
                              "deleted": 0, "at": now}
    if redis is None:
        report["note"] = "no Redis - committed runs unknown, nothing reported"
        return report
    try:
        committed = {(await tombstone(redis, wf) or {}).get("manifest") for wf in await committed_runs(redis)}
    except Exception as e:
        report["note"] = f"committed runs cannot be read from Redis ({e}) - nothing reported"
        return report
    named = {d for d in committed if d}
    for key in await archive.store.list("archived/"):
        pointer = json.loads(await archive.store.get(key) or b"{}")
        if pointer.get("manifest"):
            named.add(pointer["manifest"])
    referenced, manifests = set(), []
    for key in await archive.store.list("manifests/") + await archive.store.list("runs/"):
        data = await archive.store.get(key)
        if data is None:
            continue
        m = json.loads(data)
        referenced.update(m.get("blobs", []))
        referenced.update((m.get("graph") or {}).get("objects", {}).keys())
        if key.startswith("manifests/"):
            manifests.append(key)
    for key in await archive.store.list("refs/runs/"):
        ref = await archive.get_ref(key[len("refs/runs/"):-len(".json")]) or {}
        address = ref.get("head")
        while address and address not in referenced:
            referenced.add(address)
            data = await archive.get_object(address)
            if not data:
                break
            commit = json.loads(data)
            referenced.update(commit.get("nodes", []))
            if commit.get("definition"):
                referenced.add(commit["definition"])
            address = commit.get("parent")
    unreferenced = {k for k in manifests if k not in {manifest_object(d) for d in named}}
    for key in await archive.store.list("blobs/") + await archive.store.list("objects/"):
        _, algo, ab, rest = key.split("/", 3)
        if f"{algo}:{ab}{rest}" not in referenced:
            unreferenced.add(key)
    if "marked" in hooks:
        await hooks["marked"](unreferenced)
    for key in sorted(unreferenced):
        if "before_delete" in hooks:
            await hooks["before_delete"](key)
        kind = "manifests" if key.startswith("manifests/") else "blobs" if key.startswith("blobs/") else "objects"
        report["unreferenced"][kind] += 1
    await archive.store.put(GC_REPORT, json.dumps(report).encode())
    return report


# --------------------------------------------------------------------------- reading archived runs

async def archived_run(workflow_id: str) -> Optional[Dict[str, Any]]:
    archive = get_archive()
    return await archive.get_run(workflow_id) if archive else None


async def archived_task(task_id: str):
    """(manifest, task entry) of an archived task, or (None, None)."""
    archive = get_archive()
    workflow_id = await archive.workflow_of_task(task_id) if archive else None
    manifest = await archive.get_run(workflow_id) if workflow_id else None
    for task in (manifest or {}).get("tasks", []):
        if task["task_id"] == task_id:
            return manifest, task
    return None, None


class ManifestRedis:
    """Read-only view of an archived run with the Redis calls that parameter
    resolution, input reconstruction and blob loading use - so archived runs go
    through exactly the same code as live ones. Writes are ignored; blob reads
    miss here and fall back to the archive."""

    def __init__(self, manifest: Dict[str, Any], blobs=None):
        """`blobs`: where large values are read besides the archive - the live
        Redis for a run still there (read only; writes stay ignored)."""
        from . import commits, objects
        self._blobs = blobs
        wf = manifest["workflow_id"]
        graph = manifest.get("graph") or {}
        self._hashes: Dict[bytes, Dict[bytes, bytes]] = {
            default_sharding.get_workflow_key("data", wf).encode():
                {b"workflow": json.dumps(manifest.get("definition") or {}).encode()},
            default_sharding.get_workflow_key("state", wf).encode():
                {k.encode(): str(v).encode() for k, v in (manifest.get("state") or {}).items()},
            # the history, as in Redis (core/commits.py reads it unchanged)
            commits.objects_key(wf): {a.encode(): objects.canonical(o) for a, o in (graph.get("objects") or {}).items()},
            commits.nodes_key(wf): {e["task"]["id"].encode(): json.dumps(e).encode()
                                    for e in graph.get("added") or []},
        }
        self._lists: Dict[bytes, List[bytes]] = {
            commits.commits_key(wf): [a.encode() for a in graph.get("commits") or []],
            default_sharding.get_workflow_key("seals", wf).encode():
                [json.dumps(x).encode() for x in manifest.get("seals") or []]}
        for task in manifest.get("tasks", []):
            state = {}
            for k, v in (task.get("state") or {}).items():
                state[k.encode()] = (json.dumps(v) if k == "result" else str(v)).encode()
            self._hashes[default_sharding.get_task_key(task["task_id"], wf).encode()] = state

    @staticmethod
    def _b(key) -> bytes:
        return key if isinstance(key, bytes) else str(key).encode()

    async def hgetall(self, key):
        return dict(self._hashes.get(self._b(key), {}))

    async def hget(self, key, field):
        return self._hashes.get(self._b(key), {}).get(self._b(field))

    async def hmget(self, key, fields):
        h = self._hashes.get(self._b(key), {})
        return [h.get(self._b(f)) for f in fields]

    async def get(self, key):
        return await self._blobs.get(key) if self._blobs is not None else None

    async def lrange(self, key, start, end):
        items = self._lists.get(self._b(key), [])
        return items[start:] if end == -1 else items[start:end + 1]

    async def set(self, *args, **kwargs):
        return None

    async def sadd(self, *args, **kwargs):
        return 0


# --------------------------------------------------------------------------- history backup

async def backup_commit(redis, archive: Archive, workflow_id: str, address: str, version: int) -> bool:
    """Copy a commit and its objects to the archive store, then move the run's
    ref. False if the run is no longer in Redis (archive_run wrote it all)."""
    from . import commits
    data = await redis.hget(commits.objects_key(workflow_id), address.encode())
    if data is None:
        return False
    commit = json.loads(data)
    refs = list(commit.get("nodes", [])) + ([commit["definition"]] if commit.get("definition") else [])
    if refs:
        for ref, value in zip(refs, await redis.hmget(commits.objects_key(workflow_id), [r.encode() for r in refs])):
            if value is not None:
                await archive.put_object(ref, value)
    await archive.put_object(address, data)              # the commit last: what it names is there
    await archive.put_ref(workflow_id, address, version, redis=redis)
    return True


async def backup_status(reader, archive: Optional[Archive], workflow_id: str) -> Dict[str, Any]:
    """The run's HEAD compared with its backed-up ref (an external copy of the
    chain head): in_sync, behind (backup not done yet), or differs (the
    history in Redis does not contain the backed-up head - altered)."""
    from . import commits
    if archive is None:
        return {"state": "no archive"}
    ref = await archive.get_ref(workflow_id)
    history = await commits.history(reader, workflow_id)
    if not ref:
        return {"state": "not backed up yet" if history else "no history"}
    chain = [c["address"] for c in history]
    if ref.get("head") not in chain:
        return {"state": "differs", "backed_up_head": ref.get("head")}
    behind = len(chain) - 1 - chain.index(ref["head"])
    return {"state": "in_sync" if behind == 0 else "behind", "behind": behind, "backed_up_head": ref["head"]}
