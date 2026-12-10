"""
The files of runs (core/files.py): what the tasks wrote into their output
folders, stored by hash.

    GET /files                  the files of the newest runs (paged; exclude_label=test)
    GET /workflows/{id}/files   the run's files - task, name, hash, size, type
    GET /files/{sha256}         a file's bytes (?name= for its type and download name,
                                ?download=true to save it rather than show it)
"""

from typing import Any, Dict, List, Optional

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, Query, Response

from ...core import files as run_files
from ...core import run_graph
from ...core.archive import archived_run
from ...core.run_index import list_files
from ...core.sharding import default_sharding
from ..dependencies import get_redis

router = APIRouter()


async def run_files_of(redis, workflow_id: str) -> List[Dict[str, Any]]:
    """Every file of a run, in task order - live from Redis, else from the
    archive - each with `read_by`: the tasks that read it (files:)."""
    graph = await run_graph.load(redis, workflow_id)
    out: List[Dict[str, Any]] = []
    readers: Dict[tuple, List[str]] = {}

    def add(key, task_id, state):
        for record in run_files.records_of(state):
            out.append({"task": key, "task_id": task_id, **record})
        for read in run_files.records_of({"files": state.get("input_files")}):
            readers.setdefault((read.get("task"), read.get("name")), []).append(key)

    if graph:
        pipe = redis.pipeline(transaction=False)
        for t in graph.tasks:
            pipe.hmget(default_sharding.get_task_key(t["id"], workflow_id).encode(), b"files", b"input_files")
        for t, (raw, inputs) in zip(graph.tasks, await pipe.execute()):
            add(t.get("key", t["id"]), t["id"], {"files": raw, "input_files": inputs})
    else:
        manifest = await archived_run(workflow_id)
        if manifest is None:
            raise HTTPException(status_code=404, detail="Workflow not found")
        for entry in manifest.get("tasks", []):
            add(entry["key"], entry["task_id"], entry.get("state") or {})
    for f in out:
        f["read_by"] = readers.get((f["task"], f["name"]), [])
    return out


@router.get("/workflows/{workflow_id}/files")
async def workflow_files(workflow_id: str, redis: aioredis.Redis = Depends(get_redis)):
    """The files a run's tasks produced."""
    files = await run_files_of(redis, workflow_id)
    return {"workflow_id": workflow_id, "files": files, "count": len(files),
            "bytes": sum(f.get("size") or 0 for f in files)}


@router.get("/files")
async def files_list(limit: int = 100, offset: int = 0, exclude_label: Optional[List[str]] = Query(None),
                     redis: aioredis.Redis = Depends(get_redis)):
    """The files of the newest runs, newest first - live and archived."""
    limit = max(1, min(limit, 1000))
    files, more = await list_files(redis, limit, max(0, offset), exclude_label)
    return {"files": files, "more": more, "limit": limit, "offset": offset}


# A run's file is content from outside (a fetched page, a model's report.html or
# .svg, an archive member): opened in the browser it must not run as the UI. A
# sandbox gives it an opaque origin - no scripts, no cookies, no requests to the
# UI or the API; it may show its own styles and images.
FILE_CSP = "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'; media-src data:"


@router.get("/files/{sha256}")
async def file_content(sha256: str, name: str = Query("", max_length=500), download: bool = False):
    """A file's bytes, by its hash. `name` gives its type and the name to save it under."""
    try:
        data = await run_files.read(sha256)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if data is None:
        raise HTTPException(status_code=404, detail="File not found")
    filename = (name.rsplit("/", 1)[-1] or sha256.split(":")[-1][:16]).replace('"', "")
    mime = run_files.mime_of(name) if name else "application/octet-stream"
    if mime.startswith("text/") or mime in ("application/json", "application/xml"):
        mime += "; charset=utf-8"
    disposition = "attachment" if download else "inline"
    headers = {
        "Content-Disposition": f'{disposition}; filename="{filename}"',
        "X-Content-Type-Options": "nosniff",
        # a stored file never changes - its address is its content
        "Cache-Control": "private, max-age=31536000, immutable"}
    if not mime.startswith("application/pdf"):          # the browser's PDF viewer does not run sandboxed
        headers["Content-Security-Policy"] = FILE_CSP
    return Response(data, media_type=mime, headers=headers)
