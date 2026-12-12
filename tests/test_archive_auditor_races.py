"""The independent auditor's reproduction tests of A1-A3 (validation of 0.5.9 RC1
at 909e753), adopted unchanged in substance as regression tests (owner
requirement S8). Source: claude-auditor-1 evidence/gleitzeit-0.5.9-909e753/
test_zz_auditor_races.py. All three failed at 909e753.

Since RC2 garbage collection deletes nothing: the hooks `marked` and
`before_delete` still run at the same points (after the mark; for each object
the report names, where RC1 deleted it), so the tests drive the same
interleavings and assert the same safe properties.

Each test asserts the SAFE property from the frozen acceptance criteria and drives a
deterministic interleaving through the hooks the implementation already offers. A
failing test is a reproduced defect.

- test_manifest_deleted_after_its_run_was_published: G1 (e); owner's static review F1.
- test_blob_deleted_after_its_run_was_published: G1 (e) / P5 / P6; the same race for blobs
  (content-addressed write-once lets a new run reuse a blob GC is about to delete).
- test_commit_after_the_hard_deadline: C6; owner's static review F3.
"""
import asyncio
import json
import time

import pytest
import redis.asyncio as aioredis

from conftest import TEST_REDIS_URL
from gleitzeit.core import archive as A
from gleitzeit.core import archive_protocol as P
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
def settings(tmp_path):
    return A.archive_settings({"archive": {"path": str(tmp_path / "archive"), "lease_seconds": 3,
                                           "max_archive_seconds": 30, "gc_grace_seconds": 60}})


@pytest.fixture
def archive(tmp_path, settings):
    return A.Archive(A.FileSystemStore(str(tmp_path / "archive")), settings)


async def expire(r, wf):
    await r.pexpire(P.lock_key(wf), 1)
    await asyncio.sleep(0.01)


async def test_manifest_deleted_after_its_run_was_published(r, archive, settings):
    """An archiver stages manifest M and dies before its commit. GC marks M (pass 1).
    In pass 2 GC re-reads the roots for M (none), and is then paused before its delete
    (before_delete hook). Meanwhile a later round commits M, publishes the pointer and
    purges the run from Redis. GC resumes and deletes M.
    SAFE: a published run's manifest is never deleted."""
    wf, _, _ = await make_run(r, "workflow-audit-gc-manifest")

    async def die(_):
        raise P.Crash("manifest")
    with pytest.raises(P.Crash):
        await P.archive_one(r, archive, wf, settings, hooks={"manifest": die})
    staged = (await archive.store.list("manifests/"))[0]
    digest = "sha256:" + staged.rsplit("/", 1)[1][:-5]
    now = time.time()
    await A.collect_garbage(archive, now, r)                       # pass 1: M marked unreferenced
    await expire(r, wf)
    events = []

    async def paused_before_delete(key):                           # GC has re-read the roots: none
        if key != staged:
            return
        lease = await P.acquire(r, wf, settings)
        await lease.stop(release=False)
        generation = (await r.hget(sh.get_workflow_key("state", wf), "finish_generation")).decode()
        events.append(("commit", await P.commit(r, lease, generation, digest)))
        events.append(("publish", (await P.publish(r, archive, wf))["manifest"] == digest))
        events.append(("purge", await P.purge(r, archive, wf)))
    await A.collect_garbage(archive, now + 2 * settings["gc_grace_seconds"], r,
                            hooks={"before_delete": paused_before_delete})
    print("events:", events)
    assert events == [("commit", 1), ("publish", True), ("purge", "purged")], events
    pointer = await archive.get_pointer(wf)
    assert pointer and pointer["manifest"] == digest
    assert not await r.exists(sh.get_workflow_key("state", wf))    # the live copy is gone
    assert await archive.has_manifest(digest), "published run's manifest was deleted by GC"


async def test_blob_deleted_after_its_run_was_published(r, archive, settings):
    """A blob B is in the archive, unreferenced (its earlier run's manifest is gone) and
    pending since GC pass 1. In pass 2 GC marks (lists manifests), then a new run whose
    result has the same content is archived completely: put_blob skips B because it
    exists, the manifest names B, the run is committed, published and purged. GC then
    sweeps B as unreferenced.
    SAFE: every blob a published manifest names is present."""
    wf, ref, big = await make_run(r, "workflow-audit-gc-blob")
    blob_digest = ref["$blob"] if isinstance(ref, dict) and "$blob" in ref else None
    assert blob_digest, ref
    from gleitzeit.core import blobs
    data = await blobs.read_blob(r, blob_digest) if hasattr(blobs, "read_blob") else None
    if data is None:
        raw = await r.get(blobs.blob_key(wf, blob_digest)) if hasattr(blobs, "blob_key") else None
        data = raw
    assert data is not None, "could not read the blob bytes from Redis"
    await archive.put_blob(blob_digest, data)                     # left by an earlier, removed run
    now = time.time()
    await A.collect_garbage(archive, now, r)                       # pass 1: B unreferenced, pending
    outcome = {}

    async def archive_the_new_run(unreferenced):                   # pass 2, after the mark
        outcome.update(await P.archive_one(r, archive, wf, settings))
    await A.collect_garbage(archive, now + 2 * settings["gc_grace_seconds"], r,
                            hooks={"marked": archive_the_new_run})
    print("archive_one:", outcome)
    assert outcome.get("outcome") == "archived", outcome
    pointer = await archive.get_pointer(wf)
    manifest = json.loads(await archive.store.get(A.manifest_object(pointer["manifest"])))
    assert blob_digest in manifest.get("blobs", [])
    assert not await r.exists(sh.get_workflow_key("state", wf))
    assert await archive.get_blob(blob_digest) is not None, "a blob named by a published manifest was deleted"


@pytest.mark.xfail(strict=True, reason="A3: the hard deadline at the commit comes in the next commit")
async def test_commit_after_the_hard_deadline(r, archive, tmp_path):
    """max_archive_seconds = lease_seconds = 3. The archiver works past its deadline
    while its Redis lease is still valid (last renewal just before the deadline), with
    the event loop blocked so the renewal task cannot observe the deadline first.
    SAFE: no commit after max_archive_seconds."""
    settings = A.archive_settings({"archive": {"path": str(tmp_path / "archive2"), "lease_seconds": 3,
                                               "max_archive_seconds": 3, "gc_grace_seconds": 60}})
    archive = A.Archive(A.FileSystemStore(str(tmp_path / "archive2")), settings)
    wf, _, _ = await make_run(r, "workflow-audit-deadline")
    started = {}

    async def note(_):
        started["t"] = time.monotonic()

    async def past_deadline(_):
        await asyncio.sleep(2.5)            # renewals at ~1 s and ~2 s extend the lease to ~5 s
        time.sleep(0.8)                     # event loop blocked: the deadline (3 s) passes unobserved
    out = await P.archive_one(r, archive, wf, settings, hooks={"checked": note, "manifest": past_deadline})
    print("archive_one:", out)
    committed = await P.tombstone(r, wf) is not None or out.get("outcome") == "archived"
    assert not committed, f"committed after the hard deadline: {out}"
