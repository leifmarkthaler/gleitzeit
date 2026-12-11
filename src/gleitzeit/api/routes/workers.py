"""
Worker registry API: list workers and look one up.

Stopping / restarting a worker: POST /system/workers/{worker_id}/stop|restart
(exact worker id; the worker shuts itself down cleanly).
"""

import logging
from typing import List, Optional

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ...core.worker_commands import find_worker
from ..dependencies import get_redis
from ...core.worker_registry import list_workers as list_registered, frozen_workers

logger = logging.getLogger(__name__)

router = APIRouter()


class WorkerInfo(BaseModel):
    """Information about a worker"""
    worker_id: str = Field(..., description="Worker ID")
    worker_type: str = Field(..., description="Worker type (e.g., 'timer', 'task_execution')")
    pid: Optional[str] = Field(None, description="Process ID")
    host: Optional[str] = Field(None, description="Host the worker runs on")
    state: Optional[str] = Field(None, description="running, stopping, or frozen (its process is stopped by a signal - "
                                                    "seen on the API's own machine)")
    frozen_task_processes: Optional[str] = Field(None, description="PIDs of its task processes stopped by a signal")
    shards: Optional[str] = Field(None, description="Assigned shards")
    started_at: Optional[str] = Field(None, description="Start timestamp")
    mode: Optional[str] = Field(None, description="Deployment mode (docker/native)")


class WorkerListResponse(BaseModel):
    """Response for worker list endpoint"""
    workers: List[WorkerInfo] = Field(..., description="List of registered workers")
    total: int = Field(..., description="Total number of workers")


def _info(data: dict) -> WorkerInfo:
    return WorkerInfo(
        worker_id=data.get('worker_id', 'unknown'),
        worker_type=data.get('worker_type', 'unknown'),
        pid=data.get('pid'),
        host=data.get('host'),
        # the registry writes `status` - `state` was always "unknown"
        state=data.get('state') or data.get('status') or 'unknown',
        frozen_task_processes=data.get('frozen_task_processes') or None,
        shards=data.get('shards', '[]'),
        started_at=data.get('started_at'),
        mode=data.get('mode', 'unknown'),
    )


@router.get("/", response_model=WorkerListResponse)
async def list_workers(redis: aioredis.Redis = Depends(get_redis)):
    """List all registered workers."""
    live = await list_registered(redis)
    frozen = {w.get("worker_id"): w for w in await frozen_workers(redis, live)}
    entries = [frozen.get(w.get("worker_id"), w) for w in live]
    entries += [w for w in frozen.values() if w.get("registered") == "no"]
    workers = [_info(w) for w in entries]
    return WorkerListResponse(workers=workers, total=len(workers))


@router.get("/{worker_id}", response_model=WorkerInfo)
async def get_worker(worker_id: str, redis: aioredis.Redis = Depends(get_redis)):
    """Get one worker by its exact id."""
    data = await find_worker(redis, worker_id)
    if not data:
        raise HTTPException(status_code=404, detail=f"Worker not found: {worker_id}")
    return _info(data)
