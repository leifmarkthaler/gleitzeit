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

Files as inputs: a Python or shell task lists the files it reads -
`files: ["fetch/*.pdf", "render"]` (a task upstream, a map: all its items'
files, a map body's task; inside a map item: that item's). The worker loads
them by hash into an input folder (`input_dir` / `GLEITZEIT_INPUT_DIR`,
<task>/<name>) - from S3 on any machine - and records which it read
(`input_files`: task, name, sha256). A pattern without a file fails the task.

HTTP uploads: `body_file: "render/report.pdf"` sends one file as the request
body, `files: [...]` on an HTTP task sends them as multipart/form-data.

Images for models: an Ollama or OpenAI-compatible task lists the images it
looks at - `images: ["scan/*.png"]`, the same sources - and gets them with
its prompt (Ollama: `images`, OpenAI: `image_url` parts). Recorded like files.
"""

import hashlib
import mimetypes
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from .archive import FileSystemStore, ObjectStore, archive_settings, archive_store

PROTOCOLS = ("python/v1", "shell/v1", "http/v1", "pubmed/v1", "arxiv/v1", "academic/v1")  # tasks with an output folder
OUTPUT_PARAM = "_output_dir"                            # how the worker hands it to the handler
ENV = "GLEITZEIT_OUTPUT_DIR"
INPUT_PROTOCOLS = ("python/v1", "shell/v1", "http/v1")  # the tasks that can read files of the run
FILES_PARAM = "files"                                   # what a task reads: ["fetch/*.pdf", ...]
INPUT_PARAM = "_input_dir"
INPUT_ENV = "GLEITZEIT_INPUT_DIR"
IMAGE_PROTOCOLS = ("ollama/v1", "openai/v1")            # model tasks that can look at images
IMAGES_PARAM = "images"                                 # what a model looks at: ["scan/*.png", ...]
IMAGES_INTERNAL = "_images"                             # how the worker hands them over: [{name, mime, base64}]
MAX_IMAGE_BYTES = 20 * 1024 * 1024
BODY_FILE_PARAM = "body_file"                           # HTTP: one file as the request body
INPUT_RECORDS = "_input_files"                          # the files read, with their paths (for HTTP)
# set only by the worker: a task's own value is dropped before it runs (audit 0.5.6,
# S7 - container mode would mount a given _input_dir, HTTP upload a given path)
RESERVED_PARAMS = (OUTPUT_PARAM, INPUT_PARAM, IMAGES_INTERNAL, INPUT_RECORDS)
READ_PARAMS = (FILES_PARAM, IMAGES_PARAM, BODY_FILE_PARAM)   # params that name files of the run


def http_problems(params: Dict[str, Any]) -> List[str]:
    """What cannot go together in an HTTP task's body (the loader refuses it)."""
    problems = []
    if params.get(BODY_FILE_PARAM) is not None:
        if isinstance(params[BODY_FILE_PARAM], list):
            problems.append("body_file: one file ('task/name') - for several use files: (multipart)")
        clash = [k for k in ("json", "data", FILES_PARAM) if params.get(k) is not None]
        if clash:
            problems.append(f"body_file is the whole body - not together with {', '.join(clash)}")
    elif params.get(FILES_PARAM) is not None and params.get("json") is not None:
        problems.append("files: are sent as multipart/form-data - not together with json "
                        "(form fields: data)")
    if params.get("file_field") is not None and params.get(FILES_PARAM) is None:
        problems.append("file_field names the parts of files: - there are no files:")
    return problems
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


def input_dir_of(params: Dict[str, Any]) -> Optional[str]:
    """The input folder with the files the task reads (`files:`), None if none."""
    value = params.get(INPUT_PARAM)
    return value if isinstance(value, str) and os.path.isdir(value) else None


def output_dir_of(params: Dict[str, Any]) -> Optional[str]:
    """The output folder the worker gave a task (None if none) - for its handler."""
    value = params.get(OUTPUT_PARAM)
    return value if isinstance(value, str) and os.path.isdir(value) else None


# ---------------------------------------------------------------- files as inputs

def specs_of(value: Any) -> List[str]:
    """`files:` as a list of strings (one string is a list of one)."""
    if value is None:
        return []
    return [value] if isinstance(value, str) else list(value) if isinstance(value, list) else [value]


def parse_spec(spec: str):
    """"fetch" -> ("fetch", "*"); "fetch/*.pdf" -> ("fetch", "*.pdf");
    "fetch/papers/*.xml" -> ("fetch", "papers/*.xml")."""
    source, _, pattern = str(spec).strip().partition("/")
    return source.strip(), (pattern.strip() or "*")


def spec_problems(value: Any, param: str = FILES_PARAM) -> List[str]:
    """What is wrong with a task's `files:` / `images:` (the loader refuses it)."""
    if value is None:
        return []
    example = "scan/*.png" if param == IMAGES_PARAM else "fetch/*.pdf"
    if not isinstance(value, (str, list)):
        return [f"{param}: a list of 'task' or 'task/pattern' (e.g. {example})"]
    problems = []
    for spec in specs_of(value):
        if not isinstance(spec, str) or not spec.strip():
            problems.append(f"{param}: {spec!r} - write 'task' or 'task/pattern' (e.g. {example})")
            continue
        source, pattern = parse_spec(spec)
        if not source:
            problems.append(f"{param}: {spec!r} - which task's files? e.g. {example}")
        elif ".." in pattern.split("/") or pattern.startswith("/"):
            problems.append(f"{param}: {spec!r} - a pattern inside the task's files, not a path")
    return problems


def _upstream(graph, task_id: str):
    by_id = {t["id"]: t for t in graph.tasks}
    up, stack = set(), list((by_id.get(task_id) or {}).get("dependencies") or [])
    while stack:
        tid = stack.pop()
        if tid not in up and tid in by_id:
            up.add(tid)
            stack.extend(by_id[tid].get("dependencies") or [])
    return by_id, up


def _sources(graph, task_id: str, source: str) -> List[Dict[str, Any]]:
    """The tasks `source` names for `task_id`: by its name among the tasks
    upstream - a map's items (its instances), a map body's task (in the same
    item, inside an item)."""
    by_id, up = _upstream(graph, task_id)
    maps = {tid for tid in up if "map" in by_id[tid] or by_id[tid].get("type") == "map"}
    pool = [by_id[t] for t in up] + [t for t in graph.tasks if t.get("template") in maps and t["id"] not in up]
    found = []
    for t in pool:
        template = by_id.get(t.get("template") or "") or {}
        if t.get("key") == source or t.get("body_key") == source or (template.get("key") == source and template["id"] in maps):
            found.append(t)
    return sorted(found, key=lambda t: (t.get("item_index") is None, t.get("item_index") or 0, t.get("key") or ""))


async def _in_original(redis, graph, workflow_id: str, task_id: str, source: str):
    """A replay that reused a whole map has no items of it: their files are
    those of the original's items (the same, by hash). [(key, files), ...] of
    the original's tasks `source` names - live, else from its archive."""
    import json
    from . import run_graph
    from .sharding import default_sharding
    by_id, up = _upstream(graph, task_id)
    for tid in up:
        t = by_id[tid]
        if not ("map" in t or t.get("type") == "map"):
            continue
        reused = await redis.hget(default_sharding.get_task_key(tid, workflow_id).encode(), b"reused_from")
        if not reused:
            continue
        original, original_id = (reused.decode() if isinstance(reused, bytes) else reused).split("/", 1)
        prefix = (f"{source}[",)
        original_graph = await run_graph.load(redis, original)
        for _ in range(20):     # a replay of a replay: the map may be reused there too - to where it ran
            if original_graph is None or any(x.get("template") == original_id for x in original_graph.tasks):
                break
            earlier = await redis.hget(default_sharding.get_task_key(original_id, original).encode(), b"reused_from")
            if not earlier:
                break
            original, original_id = (earlier.decode() if isinstance(earlier, bytes) else earlier).split("/", 1)
            original_graph = await run_graph.load(redis, original)
        if original_graph is not None:
            items = [x for x in original_graph.tasks if x.get("template") == original_id
                     and (x.get("body_key") == source or t.get("key") == source or (x.get("key") or "").startswith(prefix))]
            if items:
                pipe = redis.pipeline(transaction=False)
                for x in items:
                    pipe.hget(default_sharding.get_task_key(x["id"], original).encode(), b"files")
                return [(x["key"], raw) for x, raw in zip(items, await pipe.execute())]
            continue
        from .archive import archived_run
        manifest = await archived_run(original)
        if manifest:
            body = {(b.get("name") or b.get("key")) for b in (t.get("tasks") or []) if isinstance(b, dict)}
            items = [e for e in manifest.get("tasks", [])
                     if (e.get("key") or "").startswith(prefix)
                     or (t.get("key") == source and (e.get("key") or "").split("[")[0] in (body or {t.get("key")}))]
            if items:
                return [(e["key"], (e.get("state") or {}).get("files")) for e in items]
    return []


async def resolve_inputs(redis, workflow_id: str, task_id: str, value: Any) -> List[Dict[str, Any]]:
    """The files a task's `files:` names - [{task, name, sha256, size, mime}],
    each once. A spec naming no task upstream, or no file, is an error."""
    import fnmatch
    import json
    from . import run_graph
    from .sharding import default_sharding
    graph = await run_graph.load(redis, workflow_id)
    if graph is None:
        raise ValueError("the run's graph is not there")
    out, seen = [], set()
    for spec in specs_of(value):
        source, pattern = parse_spec(spec)
        tasks = _sources(graph, task_id, source)
        if tasks:
            pipe = redis.pipeline(transaction=False)
            for t in tasks:
                pipe.hget(default_sharding.get_task_key(t["id"], workflow_id).encode(), b"files")
            candidates = [(t["key"], raw) for t, raw in zip(tasks, await pipe.execute())]
        else:
            candidates = []
        if not any(records_of({"files": raw}) for _, raw in candidates):
            # a map reused whole in a replay (the source may be the map itself): its items' files
            candidates = await _in_original(redis, graph, workflow_id, task_id, source) or candidates
        if not candidates:
            raise ValueError(f"{spec!r} - no task '{source}' before this one")
        # a map that ran with no items has no files - nothing to read, not a mistake
        empty_maps = {t["id"] for t in tasks if ("map" in t or t.get("type") == "map")
                      and not any(x.get("template") == t["id"] for x in graph.tasks)}
        if tasks and all(t["id"] in empty_maps for t in tasks) and \
                not any(records_of({"files": raw}) for _, raw in candidates):
            continue
        matched, available = 0, []
        for key, raw in candidates:
            for record in records_of({"files": raw}):
                available.append(record["name"])
                if not record.get("stored") or not fnmatch.fnmatchcase(record["name"], pattern):
                    continue
                matched += 1
                seen_key = (key, record["name"])
                if seen_key not in seen:
                    seen.add(seen_key)
                    out.append({"task": key, "name": record["name"], "sha256": record["sha256"],
                                "size": record.get("size"), "mime": record.get("mime")})
        if not matched:
            names = sorted(set(available))
            has = (f" - it has: {', '.join(names[:8])}{' ...' if len(names) > 8 else ''}" if names
                   else " - it has no files")
            raise ValueError(f"{spec!r} - '{source}' has no stored file matching '{pattern}'{has}")
    return out


async def materialize(directory: str, inputs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Write the inputs into `directory`/<task>/<name>; each record gets its `path`."""
    import asyncio
    out = []
    for record in inputs:
        data = await read(record["sha256"])
        if data is None:                       # the storage, not the definition: retried
            raise OSError(f"file {record['task']}/{record['name']} ({record['sha256'][:19]}...) "
                          f"is not in the storage")
        if "sha256:" + hashlib.sha256(data).hexdigest() != record["sha256"]:
            raise ValueError(f"file {record['task']}/{record['name']}: its content does not match its hash")
        path = Path(directory) / record["task"] / record["name"]
        if Path(directory).resolve() not in path.resolve().parents:
            raise ValueError(f"file name {record['name']!r} is outside the input folder")

        def write(p=path, d=data):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(d)
        await asyncio.to_thread(write)
        out.append({**record, "path": str(path.relative_to(directory))})
    return out


def input_signature(inputs: List[Dict[str, Any]]) -> List[List[str]]:
    """What a task read, for comparing two runs (a replay reuses a map item
    only if it would read the same files)."""
    return sorted([r["task"], r["name"], r["sha256"]] for r in inputs)


async def load_images(inputs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The images a model task looks at, as base64 - each checked against its
    hash; anything but an image, or one too large, is an error."""
    import base64
    out = []
    for record in inputs:
        mime = record.get("mime") or mime_of(record["name"])
        if not mime.startswith("image/"):
            raise ValueError(f"images: {record['task']}/{record['name']} is {mime}, not an image")
        if (record.get("size") or 0) > MAX_IMAGE_BYTES:
            raise ValueError(f"images: {record['task']}/{record['name']} is larger than "
                             f"{MAX_IMAGE_BYTES // (1024 * 1024)} MB")
        data = await read(record["sha256"])
        if data is None:
            raise OSError(f"image {record['task']}/{record['name']} is not in the storage")
        if "sha256:" + hashlib.sha256(data).hexdigest() != record["sha256"]:
            raise ValueError(f"image {record['task']}/{record['name']}: its content does not match its hash")
        out.append({"name": f"{record['task']}/{record['name']}", "mime": mime,
                    "base64": base64.b64encode(data).decode()})
    return out

