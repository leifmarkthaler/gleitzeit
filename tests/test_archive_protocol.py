"""The 0.5.9 archive protocol (core/archive_protocol.py) against the test Redis
and a temporary directory: fenced commit, create-only pointer, recoverable
purge - and an archiver that lost its ownership deleting nothing, wherever it
stops or resumes (independent review 2026-12-12-archive-lease-fencing.md,
acceptance criteria C1-C6, P1-P6, T1, T3, T4)."""

import asyncio
import json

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


async def run_left(r, wf):
    """Redis keys that still name the run (the archive's summaries are fields, not keys)."""
    return sorted(k.decode() for k in await r.keys(f"*{wf}*"))


async def archived_once(r, archive, wf):
    pointer = await archive.get_pointer(wf)
    assert pointer and pointer["run_id"] == wf
    assert await archive.has_manifest(pointer["manifest"])
    manifest = await archive.get_run(wf)
    assert manifest["workflow_id"] == wf and manifest["archived_at"] == pointer["archived_at"]
    assert await run_left(r, wf) == []
    for shard in range(sh.num_shards):
        assert not await r.smembers(P.purge_key(shard))
    # one authoritative manifest; a stale archiver may have left an unused one
    # (its run state was older: e.g. verified at another time) - never named
    assert A.manifest_object(pointer["manifest"]) in await archive.store.list("manifests/")
    return pointer


async def sealed(r, wf):
    """make_run finishes the run; its seal is written in the background."""
    for _ in range(100):
        if await r.llen(sh.get_workflow_key("seals", wf)):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("not sealed")


async def expire(r, wf):
    """The lease runs out (as if the archiver was paused past it)."""
    await r.pexpire(P.lock_key(wf), 1)
    await asyncio.sleep(0.01)


# ------------------------------------------------------------------ the whole protocol

async def test_a_run_is_committed_published_and_purged(r, archive, settings):
    wf, _, _ = await make_run(r, "workflow-proto-1")
    out = await P.archive_one(r, archive, wf, settings)
    assert out["outcome"] == "archived", out
    pointer = await archived_once(r, archive, wf)
    assert pointer["manifest"] == out["manifest"] and pointer["fence"] == 1
    assert set(pointer) == {"format", "run_id", "manifest", "finish_generation", "fence", "archived_at"}


async def test_the_manifest_is_content_addressed_and_deterministic(r, archive):
    """P1: the same run state gives the same bytes; nothing per attempt in it."""
    wf, _, _ = await make_run(r, "workflow-proto-det")
    await sealed(r, wf)
    a = A.canonical_bytes(await A.build_manifest(r, wf))
    b = A.canonical_bytes(await A.build_manifest(r, wf))
    assert a == b and b"archived_at" not in a
    digest = await archive.put_manifest(a)
    assert A.manifest_object(digest) == f"manifests/sha256/{digest[7:]}.json"
    assert await archive.put_manifest(a) == digest                     # again: nothing changes
    await r.hset(sh.get_workflow_key("state", wf), mapping={"archived_fence": "9", "archived_at": "1.0"})
    assert A.canonical_bytes(await A.build_manifest(r, wf)) == a       # the tombstone is not content


# ------------------------------------------------------------------ T1: a crash after every phase

@pytest.mark.parametrize("phase", P.PHASES[:-1])
async def test_a_crash_after_any_phase_is_completed_by_a_later_round(r, archive, settings, phase):
    wf, _, _ = await make_run(r, f"workflow-proto-crash-{phase}")

    async def die(_):
        raise P.Crash(phase)
    with pytest.raises(P.Crash):
        await P.archive_one(r, archive, wf, settings, hooks={phase: die})
    await expire(r, wf)                                                 # the dead archiver's lease runs out
    out = await P.archive_one(r, archive, wf, settings)                 # the next round
    if out["outcome"] != "archived":
        out = {"outcome": "archived" if not (await P.recover(r, archive))["failed"] else "failed"}
    assert out["outcome"] == "archived", out
    await archived_once(r, archive, wf)


async def test_recover_completes_every_committed_run(r, archive, settings):
    runs = [(await make_run(r, f"workflow-proto-rec-{i}"))[0] for i in range(3)]

    async def die(_):
        raise P.Crash("committed")
    for wf in runs:
        with pytest.raises(P.Crash):
            await P.archive_one(r, archive, wf, settings, hooks={"committed": die})
    assert sorted(await P.committed_runs(r)) == sorted(runs)
    assert (await P.recover(r, archive)) == {"completed": sorted(runs), "failed": {}}
    for wf in runs:
        assert await run_left(r, wf) == []


# ------------------------------------------------------------------ T3, T4, C5: ownership

async def test_several_archivers_on_one_run_commit_once(r, archive, settings):
    wf, _, _ = await make_run(r, "workflow-proto-many")
    outs = await asyncio.gather(*[P.archive_one(r, archive, wf, settings, owner=f"w{i}") for i in range(6)])
    assert [o["outcome"] for o in outs].count("archived") == 1, outs
    await archived_once(r, archive, wf)


async def test_an_archiver_whose_lease_ran_out_deletes_nothing(r, archive, settings):
    """T4 / review test 1: the first archiver pauses past its lease before the
    commit; a second archives the run; the first resumes - its commit is
    refused and it deletes nothing; the run is archived exactly once."""
    wf, _, _ = await make_run(r, "workflow-proto-slow")
    second = {}

    async def paused(_):
        await expire(r, wf)
        second.update(await P.archive_one(r, archive, wf, settings, owner="second"))
    first = await P.archive_one(r, archive, wf, settings, owner="first", hooks={"manifest": paused})
    assert second["outcome"] == "archived"
    # refused: its lease ran out - or, the second having purged the run already, it is gone
    assert first["outcome"] == "skipped" and ("lease" in first["why"] or "gone" in first["why"]), first
    await archived_once(r, archive, wf)


async def test_a_run_resumed_while_its_archiver_was_paused_keeps_its_live_data(r, archive, settings):
    """T4 / review test 2: a pause just before the commit, the lease runs out, the
    run is resumed meanwhile - the archiver's commit is refused."""
    from gleitzeit.core.workflow_state import request_resume
    wf, _, _ = await make_run(r, "workflow-proto-resumed", status="failed")
    await r.sadd(sh.get_workflow_key("tasks:failed", wf), f"{wf}-t1")

    async def paused(_):
        await expire(r, wf)
        await request_resume(r, wf)
    out = await P.archive_one(r, archive, wf, settings, hooks={"manifest": paused})
    assert out["outcome"] == "skipped", out
    assert await r.exists(sh.get_workflow_key("state", wf))
    assert await r.hget(sh.get_workflow_key("state", wf), "archived_fence") is None
    assert await archive.get_pointer(wf) is None


async def test_fences_only_increase_and_a_stale_one_is_refused(r, settings):
    """C5 / review test 5."""
    wf, _, _ = await make_run(r, "workflow-proto-fence")
    first = await P.acquire(r, wf, settings, owner="same")
    await first.stop(release=False)
    await expire(r, wf)
    second = await P.acquire(r, wf, settings, owner="same")
    await second.stop(release=False)
    assert second.fence > first.fence
    generation = (await r.hget(sh.get_workflow_key("state", wf), "finish_generation")).decode()
    digest = "sha256:" + "a" * 64
    assert await P.commit(r, first, generation, digest) == -1                  # not the holder
    await r.set(P.lock_key(wf), first.value)                                   # its value back, its fence not
    assert await P.commit(r, first, generation, digest) == -2                  # fenced out
    assert await r.hget(sh.get_workflow_key("state", wf), "archived_fence") is None


# ------------------------------------------------------------------ C2, C4: scripts that do not roll back

async def test_a_wrongly_typed_key_is_refused_before_any_write(r, settings):
    wf, _, _ = await make_run(r, "workflow-proto-type")
    lease = await P.acquire(r, wf, settings)
    await lease.stop(release=False)
    await r.set(P.purge_key(sh.get_shard(wf)), "not a set")
    generation = (await r.hget(sh.get_workflow_key("state", wf), "finish_generation")).decode()
    assert await P.commit(r, lease, generation, "sha256:" + "b" * 64) == -10
    assert await r.hget(sh.get_workflow_key("state", wf), "archived_fence") is None
    assert await r.get(P.lock_key(wf)) == lease.value.encode()


@pytest.mark.parametrize("fail_after", [1, 2])
async def test_a_commit_that_fails_midway_is_completed_by_recovery(r, archive, settings, fail_after):
    """C3, C4: the first write is the transition to archived; a failure after it
    leaves "archived, bookkeeping missing" - recover() completes it."""
    from fault_injection import inject
    wf, _, _ = await make_run(r, f"workflow-proto-partial-{fail_after}")
    with pytest.raises(Exception, match="gz-injected"):
        async with inject(r, P._COMMIT, fail_after):
            await P.archive_one(r, archive, wf, settings)
    assert await r.hget(sh.get_workflow_key("state", wf), "archived_fence") is not None
    await expire(r, wf)
    assert (await P.recover(r, archive))["completed"] == [wf]
    await archived_once(r, archive, wf)


async def test_a_purge_that_fails_midway_is_repeated(r, archive, settings):
    wf, _, _ = await make_run(r, "workflow-proto-purge")

    async def die(_):
        raise P.Crash("published")
    with pytest.raises(P.Crash):
        await P.archive_one(r, archive, wf, settings, hooks={"read_back": die})
    from fault_injection import inject
    with pytest.raises(Exception, match="gz-injected"):
        async with inject(r, P._PURGE_FINAL, 1):                     # after the first index left
            await P.purge(r, archive, wf)
    assert await P.purge(r, archive, wf) == "purged"
    assert await P.purge(r, archive, wf) == "purged"                    # and again: nothing left to do
    await archived_once(r, archive, wf)


# ------------------------------------------------------------------ P3, P4: the archive's records

async def test_a_conflicting_pointer_stops_everything_destructive(r, archive, settings):
    wf, _, _ = await make_run(r, "workflow-proto-conflict")
    await archive.store.create(A.pointer_object(wf), A.canonical_bytes(
        {"format": 1, "run_id": wf, "manifest": "sha256:" + "c" * 64}))
    out = await P.archive_one(r, archive, wf, settings)
    assert out["outcome"] == "failed" and "another manifest" in out["why"], out
    assert await r.exists(sh.get_workflow_key("state", wf))             # nothing deleted
    assert json.loads(await archive.store.get(A.pointer_object(wf)))["manifest"] == "sha256:" + "c" * 64
    with pytest.raises(A.ArchiveIntegrityError):
        await P.purge(r, archive, wf)


class _Overwriting(A.FileSystemStore):
    """A store that ignores create-only (as an S3 implementation ignoring If-None-Match)."""
    async def create(self, key, data):
        await self.put(key, data)
        return True


async def test_a_store_without_create_only_writes_is_refused(r, tmp_path, settings):
    wf, _, _ = await make_run(r, "workflow-proto-overwrite")
    archive = A.Archive(_Overwriting(str(tmp_path / "ow")), settings)
    assert await archive.verify_create_only() is False
    out = await P.archive_one(r, archive, wf, settings)
    assert out["outcome"] == "failed" and "create-only" in out["why"]
    assert await r.exists(sh.get_workflow_key("state", wf))
    assert await A.Archive(A.FileSystemStore(str(tmp_path / "fs")), settings).verify_create_only() is True


# ------------------------------------------------------------------ P6: the archive without Redis

async def test_every_archived_run_is_read_and_verified_from_an_empty_redis(r, archive, settings):
    from gleitzeit.core import evidence
    runs = [(await make_run(r, f"workflow-proto-empty-{i}"))[0] for i in range(3)]
    for wf in runs:
        assert (await P.archive_one(r, archive, wf, settings))["outcome"] == "archived"
    await r.flushdb()
    assert await archive.archived_ids() == sorted(runs)
    for wf in runs:
        manifest = await archive.get_run(wf)
        assert manifest["workflow_id"] == wf
        check = await evidence.verify(manifest, live=None, archive=archive, deep=True)
        assert check.get("verified") is not False, check


# ------------------------------------------------------------------ C6: the lease

async def test_renewal_keeps_a_long_archiving_alive(r, archive, settings):
    """Review test 3: archiving takes longer than the lease; renewed, nobody else gets the run."""
    wf, _, _ = await make_run(r, "workflow-proto-long")
    tries = []

    async def slow(_):
        for _ in range(4):
            await asyncio.sleep(1.5)
            tries.append((await P.archive_one(r, archive, wf, settings, owner="other"))["why"])
    out = await P.archive_one(r, archive, wf, settings, hooks={"staged": slow})
    assert out["outcome"] == "archived", out
    assert set(tries) == {"being archived by another worker"}


async def test_a_failed_renewal_stops_the_archiver_before_its_commit(r, archive, settings, monkeypatch):
    """Review test 4."""
    wf, _, _ = await make_run(r, "workflow-proto-renewal")
    monkeypatch.setattr(P, "_RENEW", "return 0")

    async def slow(_):
        await asyncio.sleep(1.5)
    out = await P.archive_one(r, archive, wf, settings, hooks={"staged": slow})
    assert out["outcome"] == "skipped" and "lease" in out["why"], out
    assert await r.hget(sh.get_workflow_key("state", wf), "archived_fence") is None


async def test_the_deadline_stops_renewal(r, archive, settings):
    wf, _, _ = await make_run(r, "workflow-proto-deadline")
    short = {**settings, "max_archive_seconds": 3}

    async def slow(_):
        await asyncio.sleep(4)
    out = await P.archive_one(r, archive, wf, short, hooks={"staged": slow})
    assert out["outcome"] == "skipped" and "lease" in out["why"], out


def test_timing_that_breaks_the_protocol_is_refused():
    """G2: the longest archiving must allow a lease. (gc_grace_seconds is
    accepted and unused since 0.5.9 RC2: garbage collection deletes nothing.)"""
    A.archive_settings({"archive": {"max_archive_seconds": 3600, "gc_grace_seconds": 3600}})   # accepted
    with pytest.raises(ValueError, match="max_archive_seconds"):
        A.archive_settings({"archive": {"lease_seconds": 600, "max_archive_seconds": 300}})


# ------------------------------------------------------------------ R4: resume and archiving

async def test_resume_is_refused_while_archiving_and_after_the_commit(r, archive, settings):
    from gleitzeit.core.workflow_state import ResumeError, request_resume
    wf, _, _ = await make_run(r, "workflow-proto-resume", status="failed")
    await r.sadd(sh.get_workflow_key("tasks:failed", wf), f"{wf}-t1")
    lease = await P.acquire(r, wf, settings)
    with pytest.raises(ResumeError, match="being archived"):
        await request_resume(r, wf)
    await lease.stop()
    before = int(await r.hget(sh.get_workflow_key("state", wf), "finish_generation"))
    await request_resume(r, wf)                                       # free: claimed atomically
    after = await r.hmget(sh.get_workflow_key("state", wf), ["finish_generation", "resume_requested"])
    assert int(after[0]) == before + 1 and after[1]                   # a new generation, a pending request
    with pytest.raises(ResumeError, match="already"):
        await request_resume(r, wf)
    out = await P.archive_one(r, archive, wf, settings)               # not while the resume is on its way
    assert out["outcome"] == "skipped", out
    await r.hdel(sh.get_workflow_key("state", wf), "resume_requested")  # (the worker took it up, it failed again)

    async def die(_):
        raise P.Crash("committed")
    with pytest.raises(P.Crash):
        await P.archive_one(r, archive, wf, settings, hooks={"committed": die})
    with pytest.raises(ResumeError, match="archived"):
        await request_resume(r, wf)


# ------------------------------------------------------------------ R3: no reuse window

from gleitzeit.core import retired_ids as RI                       # noqa: E402
from gleitzeit.core.run_ids import DuplicateWorkflowId, claim       # noqa: E402


@pytest.fixture
def keyfile(tmp_path, monkeypatch):
    path = tmp_path / "keys" / "retired-id-keys.json"
    monkeypatch.setenv("GLEITZEIT_RETIRED_ID_KEYS", str(path))
    return path


async def test_concurrent_claims_of_one_id_one_wins(r, archive):
    outs = await asyncio.gather(*[claim(r, "chosen-1", True, archive) for _ in range(10)], return_exceptions=True)
    assert sum(o is None for o in outs) == 1
    assert all(isinstance(o, DuplicateWorkflowId) for o in outs if o is not None)


async def test_an_archived_id_is_never_claimed_again(r, archive, settings, keyfile):
    wf, _, _ = await make_run(r, "chosen-archived")
    assert (await P.archive_one(r, archive, wf, settings))["outcome"] == "archived"
    with pytest.raises(DuplicateWorkflowId):
        await claim(r, wf, True, archive)                             # Redis empty: the pointer has it
    with pytest.raises(DuplicateWorkflowId):
        await claim(r, wf, True, None) if False else await claim(r, wf, True, archive)


async def test_a_claim_reading_while_a_record_is_replaced_is_refused(r, archive, settings, keyfile):
    """R3 (b, e): records are read in lifecycle order - Redis, pointer, retired
    marker - and each successor exists before its predecessor goes. Every
    position: committed and published, not purged (the state is read);
    purged (the pointer is read); retention after the Redis read and after the
    pointer read (the marker, created first, is read)."""
    import time
    retention = A.Archive(archive.store, {**settings, "keep_in_archive_days": 1})

    async def published(wf):
        await make_run(r, wf)

        async def die(_):
            raise P.Crash("read_back")
        with pytest.raises(P.Crash):
            await P.archive_one(r, archive, wf, settings, hooks={"read_back": die})

    wf = "chosen-published"
    await published(wf)
    with pytest.raises(DuplicateWorkflowId):
        await claim(r, wf, True, retention)                           # the state (tombstone)
    assert await P.purge(r, archive, wf) == "purged"
    with pytest.raises(DuplicateWorkflowId):
        await claim(r, wf, True, retention)                           # the pointer

    for when in ("redis", "pointer"):
        wf = f"chosen-retained-after-{when}"
        await published(wf)
        assert await P.purge(r, archive, wf) == "purged"
        retained = []

        async def step(name, when=when):
            if name == when and not retained:
                retained.append(await A.collect_garbage(retention, time.time() + 2 * 86400, r))
        with pytest.raises(DuplicateWorkflowId):
            await claim(r, wf, True, retention, step=step)
        if when == "redis":
            assert retained and retained[0]["runs"] >= 1             # the pointer went between the reads
        assert await retention.get_pointer(wf) is None or when == "pointer"
        assert not await r.exists(sh.get_workflow_key("state", wf))   # the claim created nothing


async def test_a_claim_across_a_whole_run_life_is_given_back(r, archive, settings):
    """A run created, archived and purged between the claim's reads and its
    create: the read after the create finds it; the claim is given back."""
    wf = "chosen-whole-life"

    async def a_whole_life():
        await make_run(r, wf)
        assert (await P.archive_one(r, archive, wf, settings))["outcome"] == "archived"
    with pytest.raises(DuplicateWorkflowId):
        await claim(r, wf, True, archive, between=a_whole_life)
    assert not await r.exists(sh.get_workflow_key("state", wf))


async def test_retention_retires_the_id_before_dropping_the_pointer(r, archive, settings, keyfile):
    """R3 (a, e), G3: a claim reading between the marker's creation and the
    pointer's removal - and after - is refused."""
    import time
    retention = A.Archive(archive.store, {**settings, "keep_in_archive_days": 1})
    wf, _, _ = await make_run(r, "chosen-retained")
    assert (await P.archive_one(r, archive, wf, settings))["outcome"] == "archived"
    refused = []

    async def claim_now(_):
        try:
            await claim(r, wf, True, retention)
        except DuplicateWorkflowId:
            refused.append("between")
    out = await A.collect_garbage(retention, time.time() + 2 * 86400, r, hooks={"retired": claim_now})
    assert out["runs"] == 1 and refused == ["between"]
    assert await retention.get_pointer(wf) is None
    with pytest.raises(DuplicateWorkflowId):
        await claim(r, wf, True, retention)                           # the marker has it
    markers = [k for k in await archive.store.list("retired/") if not k.startswith(RI.KEYS_PREFIX)]
    assert len(markers) == 1 and wf not in markers[0]                 # keyed, not the plain id
    assert oct(keyfile.stat().st_mode & 0o777) == "0o600"


async def test_retired_keys_rotate_fail_closed_and_removal_is_recorded(r, archive, keyfile):
    """G4."""
    await RI.retire(archive, "old-id")                                # made with key 1
    new = RI.rotate_key(archive.settings)
    await RI.retire(archive, "new-id")
    assert await RI.is_retired(archive, "old-id") and await RI.is_retired(archive, "new-id")   # old key kept
    assert RI.load_keys(archive.settings)["current"] == new
    keyfile.rename(keyfile.with_suffix(".gone"))                      # the keys are not here
    with pytest.raises(RI.RetiredKeysUnavailable):
        await RI.is_retired(archive, "any-id")
    with pytest.raises(RI.RetiredKeysUnavailable):
        await claim(r, "any-id", True, archive)                       # a chosen id: refused
    await claim(r, "generated-uuid", False, archive)                  # a generated one needs no check
    keyfile.with_suffix(".gone").rename(keyfile)
    assert await RI.remove(archive, "old-id", reason="test") == 1
    assert not await RI.is_retired(archive, "old-id")
    log = await archive.store.list("audit/retired-removed/")
    assert len(log) == 1 and json.loads(await archive.store.get(log[0]))["reason"] == "test"


# ------------------------------------------------------------------ G1, T2: garbage collection

async def _gc_passes(r, archive, start, settings, n=3):
    for i in range(n):
        await A.collect_garbage(archive, start + i * 2 * settings["gc_grace_seconds"], r)


@pytest.mark.parametrize("phase", ["committed", "published", "read_back"])
async def test_gc_during_publication_loses_no_committed_manifest(r, archive, settings, phase):
    """G1 (e): GC passes - far past the grace period - between each publication phase."""
    import time
    wf, _, _ = await make_run(r, f"workflow-proto-gc-{phase}")

    async def collect(_):
        await _gc_passes(r, archive, time.time(), settings)
    out = await P.archive_one(r, archive, wf, settings, hooks={phase: collect})
    assert out["outcome"] == "archived", out
    await archived_once(r, archive, wf)


@pytest.mark.parametrize("phase", P.PHASES[:-1])
async def test_an_outage_longer_than_the_grace_period(r, archive, settings, phase):
    """T2: the archiver dies after a phase; GC runs for many grace periods; a
    later round completes - nothing committed was collected."""
    import time
    wf, _, _ = await make_run(r, f"workflow-proto-outage-{phase}")

    async def die(_):
        raise P.Crash(phase)
    with pytest.raises(P.Crash):
        await P.archive_one(r, archive, wf, settings, hooks={phase: die})
    await _gc_passes(r, archive, time.time(), settings, n=4)
    await expire(r, wf)
    out = await P.archive_one(r, archive, wf, settings)
    if out["outcome"] != "archived":
        assert (await P.recover(r, archive))["failed"] == {}
    await archived_once(r, archive, wf)


async def test_gc_rereads_the_roots_before_deleting_a_manifest(r, archive, settings):
    """G1 (b) - and since 0.5.9 RC2 nothing is deleted at all: a manifest
    reported unreferenced, committed afterwards, is there."""
    import time
    wf, _, _ = await make_run(r, "workflow-proto-gc-reread")

    async def die(_):
        raise P.Crash("manifest")
    with pytest.raises(P.Crash):
        await P.archive_one(r, archive, wf, settings, hooks={"manifest": die})
    staged = (await archive.store.list("manifests/"))[0]
    digest = "sha256:" + staged.rsplit("/", 1)[1][:-5]
    now = time.time()
    await A.collect_garbage(archive, now, r)                           # marked unreferenced
    await expire(r, wf)
    lease = await P.acquire(r, wf, settings)                           # committed in between
    await lease.stop(release=False)
    generation = (await r.hget(sh.get_workflow_key("state", wf), "finish_generation")).decode()
    assert await P.commit(r, lease, generation, digest) == 1
    await A.collect_garbage(archive, now + 2 * settings["gc_grace_seconds"], r)
    assert await archive.has_manifest(digest)
    assert (await P.recover(r, archive))["completed"] == [wf]


async def test_gc_without_redis_sweeps_nothing(r, archive, settings):
    """G1 (a): what Redis committed cannot be known - nothing is swept."""
    import time
    wf, _, _ = await make_run(r, "workflow-proto-gc-noredis")

    async def die(_):
        raise P.Crash("committed")
    with pytest.raises(P.Crash):
        await P.archive_one(r, archive, wf, settings, hooks={"committed": die})
    before = sorted(await archive.store.list(""))
    for i in range(3):
        out = await A.collect_garbage(archive, time.time() + i * 10 * settings["gc_grace_seconds"], None)
        assert out["deleted"] == 0 and not any(out["unreferenced"].values())
    assert [k for k in sorted(await archive.store.list("")) if not k.startswith("gc/")] == \
        [k for k in before if not k.startswith("gc/")]


def test_the_retired_commands(tmp_path, monkeypatch, keyfile):
    """gleitzeit retired remove / rotate-key."""
    from click.testing import CliRunner
    from gleitzeit.cli.main import cli
    monkeypatch.setenv("GLEITZEIT_ARCHIVE_PATH", str(tmp_path / "cli-archive"))
    monkeypatch.setattr(A, "_archive", None)
    archive = A.get_archive()
    asyncio.run(RI.retire(archive, "cli-run"))
    out = CliRunner().invoke(cli, ["retired", "rotate-key"])
    assert out.exit_code == 0 and "earlier keys kept" in out.output
    out = CliRunner().invoke(cli, ["retired", "remove", "cli-run", "--reason", "a test"])
    assert out.exit_code == 0 and "Removed cli-run" in out.output
    assert not asyncio.run(RI.is_retired(archive, "cli-run"))


# ------------------------------------------------------------------ the hard deadline (C6, validation A3)

async def test_renewal_never_extends_past_the_deadline(r, settings):
    wf, _, _ = await make_run(r, "workflow-proto-cap")
    short = {**settings, "lease_seconds": 3, "max_archive_seconds": 4}
    lease = await P.acquire(r, wf, short)
    await lease.stop(release=False)
    deadline = int(await r.get(P.deadline_key(wf)))
    await asyncio.sleep(2)
    assert await r.eval(P._RENEW, 2, P.lock_key(wf), P.deadline_key(wf), lease.value, 3000) == 1
    t = await r.time()
    now_ms = t[0] * 1000 + t[1] // 1000
    assert now_ms + await r.pttl(P.lock_key(wf)) <= deadline + 5          # capped at the deadline
    await asyncio.sleep(2.2)
    assert await r.eval(P._RENEW, 2, P.lock_key(wf), P.deadline_key(wf), lease.value, 3000) == 0


async def test_a_commit_at_the_deadline_is_refused(r, settings):
    wf, _, _ = await make_run(r, "workflow-proto-at-deadline")
    lease = await P.acquire(r, wf, settings)
    await lease.stop(release=False)
    t = await r.time()
    await r.set(P.deadline_key(wf), str(t[0] * 1000 + t[1] // 1000))      # exactly now
    await r.pexpire(P.lock_key(wf), 60000)
    generation = (await r.hget(sh.get_workflow_key("state", wf), "finish_generation")).decode()
    assert await P.commit(r, lease, generation, "sha256:" + "d" * 64) == -6
    assert await r.hget(sh.get_workflow_key("state", wf), "archived_fence") is None


async def test_a_blocked_event_loop_across_the_deadline_does_not_commit(r, tmp_path):
    """The renewal task cannot run while the loop is blocked; the deadline in
    Redis still holds at the commit."""
    import time as _time
    settings = A.archive_settings({"archive": {"path": str(tmp_path / "a3"), "lease_seconds": 3,
                                               "max_archive_seconds": 3}})
    archive = A.Archive(A.FileSystemStore(str(tmp_path / "a3")), settings)
    wf, _, _ = await make_run(r, "workflow-proto-blocked")

    async def blocked(_):
        _time.sleep(3.2)                       # the whole deadline, loop blocked
    out = await P.archive_one(r, archive, wf, settings, hooks={"manifest": blocked})
    assert out["outcome"] == "skipped" and "deadline" in out["why"], out
    assert await r.hget(sh.get_workflow_key("state", wf), "archived_fence") is None
