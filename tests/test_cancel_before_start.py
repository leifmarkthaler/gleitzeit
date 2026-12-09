"""A run cancelled while it is being validated (found 2026-12-09 by
test_entry_points.py): validation fails and marks it failed, the cancel makes
it cancelled - the dependency worker then got a submission without a
definition and stored `null` as one, which broke sealing and archiving.
A run that has ended before it started is never started."""

import asyncio

import pytest
import redis.asyncio as aioredis

from conftest import API_URL, REDIS_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core import evidence
from gleitzeit.core.archive import build_manifest
from gleitzeit.core.sharding import default_sharding as sh
from test_e2e import finish, sig

pytestmark = pytest.mark.api


def test_invalid_runs_cancelled_at_once_end_without_a_null_definition():
    async def go():
        async with GleitzeitClient(API_URL) as c:
            invalid = {"name": "cancel-before-start", "tasks": [
                sig("wait", "signal/wait", signal="wrong-parameter-name")]}
            ids = [r.workflow_id for r in await asyncio.gather(*[c.submit_workflow(invalid) for _ in range(16)])]
            await c.cancel_workflows_batch(ids, max_concurrent=8)
            finals = [(await finish(c, wf, timeout=30))[0] for wf in ids]
        r = aioredis.from_url(REDIS_URL)
        try:
            await asyncio.sleep(2)                       # the dependency worker has seen them all
            stored = [await r.hget(sh.get_workflow_key("data", wf).encode(), b"workflow") for wf in ids]
            manifests = [await build_manifest(r, wf, events=False) for wf in ids]
            sealed = [await evidence.seal(r, wf, retrospective=True) for wf in ids]
            return finals, stored, manifests, sealed
        finally:
            await r.aclose()
    finals, stored, manifests, sealed = asyncio.run(go())
    assert set(finals) <= {"cancelled", "failed"}, finals
    assert b"null" not in stored, "a definition stored as null"
    assert all(isinstance(m.get("definition"), dict) for m in manifests)
    assert all(s["outcome"] in ("sealed", "already") for s in sealed), sealed


def test_a_submission_without_a_definition_for_an_ended_run_is_not_started():
    """The race above, made exact: the run is cancelled, its submission message
    carries no definition (as after a failed validation)."""
    import uuid
    from datetime import datetime

    async def go():
        r = aioredis.from_url(REDIS_URL)
        wf = f"workflow-{uuid.uuid4()}"
        state = sh.get_workflow_key("state", wf).encode()
        try:
            await r.hset(state, mapping={b"workflow_id": wf.encode(), b"status": b"cancelled",
                                         b"name": b"cancel-before-start", b"labels": b'["test"]'})
            await r.xadd(sh.get_stream_key("workflow:submitted", wf).encode(),
                         {b"workflow_id": wf.encode(), b"timestamp": datetime.utcnow().isoformat().encode()})
            await asyncio.sleep(3)                        # the dependency worker has read it
            return (await r.exists(sh.get_workflow_key("data", wf).encode()),
                    await r.hget(state, b"status"))
        finally:
            for kind in ("state", "data"):
                await r.delete(sh.get_workflow_key(kind, wf).encode())
            await r.aclose()
    data, status = asyncio.run(go())
    assert not data, "a definition was stored for a run that ended before it started"
    assert status == b"cancelled"
