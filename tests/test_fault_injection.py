"""Every write position of every multi-write archival script, with a failure
injected right after it (tests/fault_injection.py), and the next round or
recover() reaching a consistent state with no live data lost (criterion C4;
independent validation A4)."""

import pytest
import redis.asyncio as aioredis

from conftest import TEST_REDIS_URL
from fault_injection import positions
from gleitzeit.core import archive as A
from gleitzeit.core import archive_protocol as P
from gleitzeit.core.sharding import default_sharding as sh
from test_archive import make_run
from test_archive_protocol import archived_once, expire

pytestmark = pytest.mark.redis


@pytest.fixture
async def r():
    client = aioredis.from_url(TEST_REDIS_URL)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


def new_archive(tmp_path, k):
    settings = A.archive_settings({"archive": {"path": str(tmp_path / f"archive-{k}"), "lease_seconds": 3,
                                               "max_archive_seconds": 30}})
    return A.Archive(A.FileSystemStore(str(tmp_path / f"archive-{k}")), settings)


async def finish(r, archive, wf):
    """The next round: the lease of the failed archiver runs out; recover() and
    another archiving complete the run."""
    await expire(r, wf)
    await P.recover(r, archive)
    if await r.exists(sh.get_workflow_key("state", wf)):
        out = await P.archive_one(r, archive, wf, archive.settings)
        assert out["outcome"] == "archived", out
    await archived_once(r, archive, wf)


@pytest.mark.parametrize("script", ["_ACQUIRE", "_COMMIT"])
async def test_a_failure_after_each_write_of_acquire_and_commit(r, tmp_path, script):
    text = getattr(P, script)

    async def scenario(k, injected):
        await r.flushdb()
        archive = new_archive(tmp_path, f"{script}-{k}")
        wf, _, _ = await make_run(r, f"fi-{script.strip('_').lower()}-{k}")
        async with injected() as inj:
            try:
                await P.archive_one(r, archive, wf, archive.settings)
            except Exception as e:
                assert "gz-injected" in str(e), e
        if inj.fired:
            assert await r.exists(sh.get_workflow_key("state", wf))       # nothing of the run lost
        await finish(r, archive, wf)
        return inj.fired
    covered = await positions(r, text, scenario)
    assert covered == {"_ACQUIRE": 3, "_COMMIT": 3}[script]


@pytest.mark.parametrize("script", ["_PURGE_KEYS", "_PURGE_FINAL"])
async def test_a_failure_after_each_write_of_the_purge(r, tmp_path, script):
    text = getattr(P, script)

    async def scenario(k, injected):
        await r.flushdb()
        archive = new_archive(tmp_path, f"{script}-{k}")
        wf, _, _ = await make_run(r, f"fi-{script.strip('_').lower()}-{k}")

        async def die(_):
            raise P.Crash("read_back")
        with pytest.raises(P.Crash):
            await P.archive_one(r, archive, wf, archive.settings, hooks={"read_back": die})
        async with injected() as inj:
            try:
                await P.purge(r, archive, wf)
            except Exception as e:
                assert "gz-injected" in str(e), e
        assert await P.purge(r, archive, wf) == "purged"                    # repeated: completes
        await archived_once(r, archive, wf)
        return inj.fired
    covered = await positions(r, text, scenario)
    assert covered >= {"_PURGE_KEYS": 2, "_PURGE_FINAL": 5}[script]


async def test_a_failure_after_each_write_of_the_resume_request(r, tmp_path):
    """Each write position of _REQUEST_RESUME: a retry of the request ends with
    exactly one resume on its way, the run's finish generation moved on, and
    archiving held off until the worker takes it up."""
    from gleitzeit.core.workflow_state import ResumeError, _REQUEST_RESUME, request_resume

    async def scenario(k, injected):
        await r.flushdb()
        wf, _, _ = await make_run(r, f"fi-resume-{k}", status="failed")
        await r.sadd(sh.get_workflow_key("tasks:failed", wf), f"{wf}-t1")
        before = int(await r.hget(sh.get_workflow_key("state", wf), "finish_generation"))
        async with injected() as inj:
            try:
                await request_resume(r, wf)
            except Exception as e:
                assert "gz-injected" in str(e), e
        if inj.fired:
            try:
                await request_resume(r, wf)                                   # the user asks again
            except ResumeError as e:
                assert "already on its way" in str(e)
        stream = sh.get_stream_key("workflow:resume", wf)
        mine = [m for _, m in await r.xrange(stream) if m[b"workflow_id"] == wf.encode()]
        state = await r.hmget(sh.get_workflow_key("state", wf), ["resume_requested", "finish_generation"])
        assert len(mine) == 1, (k, mine)
        assert state[0] == mine[0][b"request"], (k, state, mine)            # the pending request has its message
        assert int(state[1]) > before
        return inj.fired
    assert await positions(r, _REQUEST_RESUME, scenario) == 3
