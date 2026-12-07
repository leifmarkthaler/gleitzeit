"""
The files of a run - what its tasks produced, kept and shown.

A Python, shell or HTTP task gets an empty output folder for each attempt
(`GLEITZEIT_OUTPUT_DIR`; in Python code also `output_dir`; an HTTP task's
`save_as`). Whatever is in it when the task completed becomes a file of the
run: stored content-addressed - by its SHA-256, once however many runs have
it - in the archive's storage (a folder or S3; one place, also when archiving
runs is off), and recorded with the task as {name, sha256, size, mime}. The run
graph and the report refer to it by hash; the UI shows it (docs/features/files.md).

Only what a task writes into its output folder is kept - nothing else on the
disk: a file of the run is one a task meant to produce.
"""

import hashlib
import mimetypes
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from .archive import FileSystemStore, ObjectStore, archive_settings, archive_store

PROTOCOLS = ("python/v1", "shell/v1", "http/v1")      # the tasks that get an output folder
OUTPUT_PARAM = "_output_dir"                            # how the worker hands it to the handler
ENV = "GLEITZEIT_OUTPUT_DIR"
MAX_FILE_BYTES = 200 * 1024 * 1024                      # larger files are recorded, not stored
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", ""}

_store: Optional[ObjectStore] = None


def store() -> ObjectStore:
    """Where file contents go: the archive's storage (archive.path or S3) -
    one place, whether archiving runs is on or not."""
    global _store
    if _store is None:
        _store = archive_store(archive_settings())
    return _store


def not_shared_warning(redis_hosts: List[str], file_store: Optional[ObjectStore] = None) -> Optional[str]:
    """A worker whose Redis is on another machine but whose files go into a
    local folder stores them where the API cannot read them - say so."""
    remote = sorted(h for h in redis_hosts if (h or "") not in LOCAL_HOSTS and not str(h).startswith("/"))
    if not remote or not isinstance(file_store or store(), FileSystemStore):
        return None
    return (f"Redis is on {', '.join(remote)}, but this worker stores the files of runs in a local folder "
            f"({(file_store or store()).root}) - the API and other machines cannot read them there. "
            f"Use an S3 archive (archive.backend: s3, e.g. RustFS) shared by all machines (docs/features/files.md).")


def object_key(sha256: str) -> str:
    """files/sha256/ab/cdef... - by content, like the archive's blobs."""
    algo, _, hexdigest = sha256.partition(":")
    if algo != "sha256" or len(hexdigest) != 64 or any(c not in "0123456789abcdef" for c in hexdigest):
        raise ValueError(f"not a file address: {sha256!r}")
    return f"files/{algo}/{hexdigest[:2]}/{hexdigest[2:]}"


def mime_of(name: str) -> str:
    kind, _ = mimetypes.guess_type(name)
    if kind:
        return kind
    if name.endswith((".md", ".log", ".csv", ".tsv", ".yaml", ".yml", ".jsonl")):
        return "text/plain"
    return "application/octet-stream"


async def collect(directory: str) -> List[Dict[str, Any]]:
    """Store every file under `directory` and return their records, by name.
    A file above MAX_FILE_BYTES is recorded with `stored: false`."""
    root = Path(directory)
    if not root.is_dir():
        return []
    records = []
    for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
        name = path.relative_to(root).as_posix()
        size = path.stat().st_size
        record = {"name": name, "size": size, "mime": mime_of(name)}
        if size > MAX_FILE_BYTES:
            records.append({**record, "sha256": None, "stored": False,
                            "reason": f"larger than {MAX_FILE_BYTES // (1024 * 1024)} MB"})
            continue
        data = path.read_bytes()
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        key = object_key(digest)
        if not await store().exists(key):                      # content-addressed: written once
            await store().put(key, data)
        records.append({**record, "sha256": digest, "stored": True})
    return records


async def read(sha256: str) -> Optional[bytes]:
    return await store().get(object_key(sha256))


def remove(directory: Optional[str]) -> None:
    if directory:
        shutil.rmtree(directory, ignore_errors=True)


def records_of(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A task's file records from its state (stored as JSON)."""
    import json
    raw = state.get("files")
    if not raw:
        return []
    try:
        value = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def output_dir_of(params: Dict[str, Any]) -> Optional[str]:
    """The output folder the worker gave a task (None if none) - for its handler."""
    value = params.get(OUTPUT_PARAM)
    return value if isinstance(value, str) and os.path.isdir(value) else None
