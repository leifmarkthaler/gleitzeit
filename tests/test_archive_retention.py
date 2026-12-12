"""Retention in 0.5.9 RC2: logical retirement only, nothing of the archive's
content deleted (owner requirements S1, S12; amended criterion G1).

A retired run: hidden from lists, refused by the API and by replay, its id
never used again, its content preserved, inspectable by an administrator
(`gleitzeit retired show`, local archive access). The retired marker decides,
also when an interrupted retention left the pointer; without the marker's key
the check fails closed. An object a retired run shares with a retained run
keeps the retained run whole."""

import asyncio
import time

import pytest
import redis.asyncio as aioredis
from fastapi import HTTPException

from conftest import TEST_REDIS_URL
from gleitzeit.core import archive as A
from gleitzeit.core import archive_protocol as P
from gleitzeit.core import evidence
from gleitzeit.core import retired_ids as RI
from gleitzeit.core.run_ids import DuplicateWorkflowId, claim
from test_archive import make_run

pytestmark = pytest.mark.redis


@pytest.fixture
async def r():
    client = aioredis.from_url(TEST_REDIS_URL)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setenv("GLEITZEIT_RETIRED_ID_KEYS", str(tmp_path / "keys.json"))
    settings = A.archive_settings({"archive": {"path": str(tmp_path / "archive"), "lease_seconds": 3,
                                               "max_archive_seconds": 30, "keep_in_archive_days": 1}})
    archive = A.Archive(A.FileSystemStore(str(tmp_path / "archive")), settings)
    monkeypatch.setattr(A, "_archive", archive)                  # the routes' archive
    return archive


async def archived(r, archive, wf):
    await make_run(r, wf)
    assert (await P.archive_one(r, archive, wf, archive.settings))["outcome"] == "archived"
    return (await archive.get_pointer(wf))["manifest"]


async def retire_all(r, archive):
    return await A.collect_garbage(archive, time.time() + 2 * 86400, r)


def tree(archive):
    root = archive.store.root
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


async def test_a_retired_run_row_by_row(r, archive):
    """S12: each row of the table."""
    from gleitzeit.api.routes import workflows as routes
    wf = "retired-row-by-row"
    digest = await archived(r, archive, wf)
    content = {k: v for k, v in tree(archive).items() if k.startswith(("manifests/", "blobs/", "objects/", "seals/"))}
    assert (await retire_all(r, archive))["runs"] == 1
    # listing: hidden
    assert wf not in await archive.archived_ids()
    # normal API retrieval: refused
    with pytest.raises(HTTPException) as e:
        await routes.get_workflow(wf, redis=r)
    assert e.value.status_code == 404
    # replay: refused
    with pytest.raises(HTTPException) as e:
        await routes.replay_workflow(wf, routes.ReplayRequest(), redis=r)
    assert e.value.status_code == 404
    # run-id reuse: refused
    with pytest.raises(DuplicateWorkflowId):
        await claim(r, wf, True, archive)
    # physical content: preserved, byte for byte
    after = tree(archive)
    assert all(after.get(k) == v for k, v in content.items())
    # administrative inspection: permitted (the CLI's path)
    assert (await RI.marker(archive, wf))["manifest"] == digest
    assert (await archive.get_run(wf, retired_too=True))["workflow_id"] == wf
    from click.testing import CliRunner
    from gleitzeit.cli.main import cli
    out = await asyncio.to_thread(CliRunner().invoke, cli, ["retired", "show", wf])
    assert out.exit_code == 0 and digest in out.output
    # physical erasure: not implemented - no deletion of content anywhere (tests/test_archive_deletion_guard.py)


async def test_an_interrupted_retention_is_still_a_retirement(r, archive):
    """The marker decides: made, the pointer still there (retention died) - the
    run is retired for lists, the API and claims; the next pass completes it."""
    wf = "retired-interrupted"
    await archived(r, archive, wf)
    pointer = await archive.get_pointer(wf)
    await RI.retire(archive, wf, pointer["archived_at"], manifest=pointer["manifest"])   # the marker - then it died
    assert await archive.get_pointer(wf) is not None
    assert wf not in await archive.archived_ids()
    assert await archive.get_run(wf) is None
    with pytest.raises(DuplicateWorkflowId):
        await claim(r, wf, True, archive)
    await retire_all(r, archive)                                       # the next pass completes it
    assert await archive.get_pointer(wf) is None
    assert not await archive.store.exists(A.ref_object(wf))


async def test_without_the_retirement_keys_archived_runs_are_refused(r, archive, tmp_path):
    """Fail closed: markers exist, their key is missing here - listing, reading
    and claiming chosen ids refuse; the API answers 503."""
    await archived(r, archive, "retired-a")
    other = "kept-b"
    await archived(r, archive, other)
    pointer = await archive.get_pointer("retired-a")
    await RI.retire(archive, "retired-a", manifest=pointer["manifest"])
    (tmp_path / "keys.json").rename(tmp_path / "keys.gone")
    with pytest.raises(RI.RetiredKeysUnavailable):
        await archive.get_run(other)
    with pytest.raises(RI.RetiredKeysUnavailable):
        await archive.archived_ids()
    with pytest.raises(RI.RetiredKeysUnavailable):
        await claim(r, "chosen-x", True, archive)
    from fastapi.testclient import TestClient
    from gleitzeit.api import main
    from gleitzeit.api.token_auth import require_token
    from gleitzeit.api.dependencies import get_redis
    import redis.asyncio as aioredis_
    main.app.dependency_overrides[require_token] = lambda: None
    main.app.dependency_overrides[get_redis] = lambda: aioredis_.from_url(TEST_REDIS_URL)   # the test client's loop
    try:
        response = TestClient(main.app).get(f"/workflows/{other}")
        assert response.status_code == 503
    finally:
        main.app.dependency_overrides.clear()


async def test_a_blob_shared_with_a_retired_run_keeps_the_retained_run_whole(r, archive):
    """Amended G1: retention of one run, a second run with the same large value
    (one blob, content-addressed). After retention and many passes the second
    run deep-verifies with an empty Redis."""
    first, second = "shares-retired", "shares-kept"
    await archived(r, archive, first)
    await retire_all(r, archive)                                       # first retired
    await make_run(r, second)                                          # the same big value: the same blob
    assert (await P.archive_one(r, archive, second, archive.settings))["outcome"] == "archived"
    for i in range(4):                                                 # passes before the second's time is up
        await A.collect_garbage(archive, time.time() + i * 3600, r)
    await r.flushdb()
    manifest = await archive.get_run(second)
    assert manifest is not None
    check = await evidence.verify(manifest, live=None, archive=archive, deep=True)
    assert check["verified"] is True, check


async def test_concurrent_reuse_of_existing_objects(r, archive):
    """Several runs with identical content archived at once while GC passes run:
    every published run reads and verifies whole."""
    runs = [f"reuse-{i}" for i in range(4)]
    for wf in runs:
        await make_run(r, wf)

    async def gc_loop():
        for i in range(6):
            await A.collect_garbage(archive, time.time() + i * 3600, r)
            await asyncio.sleep(0)
    outs = await asyncio.gather(gc_loop(), *[P.archive_one(r, archive, wf, archive.settings) for wf in runs])
    assert all(o["outcome"] == "archived" for o in outs[1:]), outs
    await r.flushdb()
    for wf in runs:
        check = await evidence.verify(await archive.get_run(wf), live=None, archive=archive, deep=True)
        assert check["verified"] is True, (wf, check)


async def test_retention_suspended_mid_way_across_another_runs_archiving(r, archive):
    """The remaining allow-listed deletions (a retired run's own records),
    suspended between the decision and the delete while another run - sharing
    its blob - is archived and purged: the other run stays whole."""
    first, second = "suspended-retired", "suspended-other"
    await archived(r, archive, first)
    done = {}

    async def meanwhile(wf):                                   # after the marker, before its deletions
        await make_run(r, second)
        done.update(await P.archive_one(r, archive, second, archive.settings))
    await A.collect_garbage(archive, time.time() + 2 * 86400, r, hooks={"retired": meanwhile})
    assert done["outcome"] == "archived"
    await r.flushdb()
    check = await evidence.verify(await archive.get_run(second), live=None, archive=archive, deep=True)
    assert check["verified"] is True, check


async def test_retention_and_recovery(r, archive):
    """A run committed and not purged (its archiver died) while retention runs:
    recovery completes it afterwards, whole."""
    await archived(r, archive, "old-one")
    wf = "committed-not-purged"
    await make_run(r, wf)

    async def die(_):
        raise P.Crash("committed")
    with pytest.raises(P.Crash):
        await P.archive_one(r, archive, wf, archive.settings, hooks={"committed": die})
    await retire_all(r, archive)
    assert (await P.recover(r, archive))["completed"] == [wf]
    await r.flushdb()
    check = await evidence.verify(await archive.get_run(wf), live=None, archive=archive, deep=True)
    assert check["verified"] is True, check
