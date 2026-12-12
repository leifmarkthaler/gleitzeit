"""Before a run leaves Redis, everything it needs in the archive is verified
(owner requirements S2, S3, S11; criterion P5): the manifest, every blob
(re-hashed), every graph object, every seal. What is missing or wrong is
restored from the live Redis copy (blobs) or the committed manifest (graph
objects) - only to exactly the committed content - and read back; otherwise
the run stays in Redis and the problem is recorded."""

import json

import pytest
import redis.asyncio as aioredis

from conftest import TEST_REDIS_URL
from gleitzeit.core import archive as A
from gleitzeit.core import archive_protocol as P
from gleitzeit.core import evidence
from gleitzeit.core.sharding import default_sharding as sh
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
def archive(tmp_path):
    settings = A.archive_settings({"archive": {"path": str(tmp_path / "archive"), "lease_seconds": 3,
                                               "max_archive_seconds": 30}})
    return A.Archive(A.FileSystemStore(str(tmp_path / "archive")), settings)


async def published(r, archive, wf):
    """Archived up to the read-back pointer, not purged (the archiver died there) -
    with a history (v0), so its manifest names graph objects."""
    from gleitzeit.core import commits
    await make_run(r, wf)
    data = json.loads(await r.hget(sh.get_workflow_key("data", wf), "workflow"))
    await commits.commit_definition(r, wf, {"name": data["name"], "tasks": data["tasks"]}, data["tasks"])

    async def die(_):
        raise P.Crash("read_back")
    with pytest.raises(P.Crash):
        await P.archive_one(r, archive, wf, archive.settings, hooks={"read_back": die})
    return await archive.get_manifest((await archive.get_pointer(wf))["manifest"])


async def whole(r, archive, wf):
    assert await P.purge(r, archive, wf) == "purged"
    await r.flushdb()
    check = await evidence.verify(await archive.get_run(wf), live=None, archive=archive, deep=True)
    assert check["verified"] is True, check


async def kept(r, wf, why):
    assert await r.exists(sh.get_workflow_key("state", wf))
    problem = (await r.hget(sh.get_workflow_key("state", wf), "archive_problem") or b"").decode()
    assert why in problem, problem


@pytest.mark.parametrize("damage", ["missing", "wrong"])
async def test_a_blob_missing_or_wrong_is_restored_from_redis(r, archive, damage):
    wf = f"deps-blob-{damage}"
    manifest = await published(r, archive, wf)
    key = A.blob_object(manifest["blobs"][0])
    if damage == "missing":
        await archive.store.delete(key)
    else:
        await archive.store.put(key, b'{"text": "not this"}')
    await whole(r, archive, wf)


@pytest.mark.parametrize("damage", ["missing", "wrong"])
async def test_a_graph_object_missing_or_wrong_is_restored_from_the_manifest(r, archive, damage):
    wf = f"deps-object-{damage}"
    manifest = await published(r, archive, wf)
    address = next(iter(manifest["graph"]["objects"]))
    key = A.graph_object(address)
    if damage == "missing":
        await archive.store.delete(key)
    else:
        await archive.store.put(key, b"{}")
    await whole(r, archive, wf)


async def test_a_missing_seal_is_written_again_from_the_commit(r, archive):
    wf = "deps-seal-missing"
    await published(r, archive, wf)
    await archive.store.delete(A.seal_object(wf, 1))
    await whole(r, archive, wf)


async def test_a_seal_that_differs_keeps_the_run_in_redis(r, archive):
    wf = "deps-seal-wrong"
    await published(r, archive, wf)
    await archive.store.put(A.seal_object(wf, 1), b'{"forged": true}')
    assert await P.purge(r, archive, wf) == "dependencies incomplete"
    await kept(r, wf, "seal 1 in the archive differs")


async def test_a_missing_manifest_keeps_the_run_in_redis(r, archive):
    wf = "deps-manifest"
    await published(r, archive, wf)
    await archive.store.delete(A.manifest_object((await archive.get_pointer(wf))["manifest"]))
    with pytest.raises(A.ArchiveIntegrityError):
        await P.purge(r, archive, wf)
    assert await r.exists(sh.get_workflow_key("state", wf))


async def test_a_blob_redis_cannot_restore_keeps_the_run_in_redis(r, archive):
    """S11: the live copy no longer gives the committed bytes - no repair, no
    re-commit; Redis is kept and the problem recorded."""
    from gleitzeit.core.blobs import blob_key
    wf = "deps-unrestorable"
    manifest = await published(r, archive, wf)
    blob = manifest["blobs"][0]
    await archive.store.delete(A.blob_object(blob))
    await r.set(blob_key(wf, blob), b"changed in Redis")
    assert await P.purge(r, archive, wf) == "dependencies incomplete"
    await kept(r, wf, "not restorable")
    assert (await archive.get_pointer(wf))["manifest"] == A.digest_of_bytes(A.canonical_bytes(manifest))


async def test_a_dependency_removed_between_staging_and_purge(r, archive):
    """The A2 shape: a blob written by staging is gone (or was never really
    there - an old copy reused) by the time the run would leave Redis - the
    verification finds it and restores it, before anything is purged."""
    wf = "deps-a2-shape"
    manifest = await published(r, archive, wf)
    await archive.store.delete(A.blob_object(manifest["blobs"][0]))
    out = await P.recover(r, archive)
    assert out["completed"] == [wf], out
    await r.flushdb()
    check = await evidence.verify(await archive.get_run(wf), live=None, archive=archive, deep=True)
    assert check["verified"] is True, check
