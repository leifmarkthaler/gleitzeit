"""The archive (core/archive.py, workers/archive_worker.py) against Redis
database 15 and a temporary directory as object store."""

import json
import time

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB
from gleitzeit.core import archive as A
from gleitzeit.core import blobs
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.task_record import finish_attempt, start_attempt
from gleitzeit.core.timers import due_index_key, schedule_timer

pytestmark = pytest.mark.redis


@pytest.fixture
async def r():
    client = aioredis.from_url(REDIS_URL, db=TEST_DB)   # a running `serve` uses database 0
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture(params=["filesystem", "s3"])
def archive(request, tmp_path):
    """Both backends. S3 needs a store: GLEITZEIT_TEST_S3_ENDPOINT (+ _ACCESS_KEY,
    _SECRET_KEY), e.g. a throwaway RustFS container."""
    settings = A.archive_settings({"archive": {"path": str(tmp_path / "archive")}})
    if request.param == "filesystem":
        return A.Archive(A.FileSystemStore(str(tmp_path / "archive")), settings)
    import os
    import uuid
    endpoint = os.environ.get("GLEITZEIT_TEST_S3_ENDPOINT")
    if not endpoint:
        pytest.skip("set GLEITZEIT_TEST_S3_ENDPOINT to test the S3 backend")
    store = A.S3Store(endpoint, f"gleitzeit-test-{uuid.uuid4().hex[:8]}",
                      access_key=os.environ.get("GLEITZEIT_TEST_S3_ACCESS_KEY"),
                      secret_key=os.environ.get("GLEITZEIT_TEST_S3_SECRET_KEY"))
    return A.Archive(store, settings)


async def make_run(r, wf="workflow-arch-1", status="completed", finished_at=None):
    """A finished run with every kind of per-run data."""
    big = {"text": "x" * (blobs.THRESHOLD + 1)}
    tasks = [{"id": f"{wf}-t1", "key": "load", "protocol": "python/v1", "dependencies": [], "params": {}},
             {"id": f"{wf}-t2", "key": "wait", "protocol": "signal/v1", "dependencies": [f"{wf}-t1"],
              "params": {"signal_name": "go"}}]
    await r.hset(sh.get_workflow_key("data", wf), "workflow", json.dumps({"id": wf, "name": "n", "tasks": tasks}))
    await r.hset(sh.get_workflow_key("state", wf), mapping={"status": status, "name": "n",
                                                           "completed_at": "2026-01-01T00:00:00"})
    ref = await blobs.store_value(r, wf, big)
    await r.hset(sh.get_task_key(f"{wf}-t1", wf), mapping={"status": "completed", "result": json.dumps(ref)})
    await r.hset(sh.get_task_key(f"{wf}-t2", wf), mapping={"status": "completed", "result": "1"})
    await start_attempt(r, wf, f"{wf}-t1", "w", "e1")
    await finish_attempt(r, wf, f"{wf}-t1", "completed")
    await r.sadd(sh.get_workflow_key("tasks:completed", wf), f"{wf}-t1", f"{wf}-t2")
    for guard in ("tasks:expanded", "tasks:loop_steps", "tasks:collected"):    # map / loop once-guards
        await r.sadd(sh.get_workflow_key(guard, wf), f"{wf}-t1")
    await r.hset(f"retry:budget:workflow:{wf}", "tokens", 1)                  # retry budget (no hash tag)
    await r.set(f"retry:budget:refill:workflow:{wf}", 1)
    await r.hset(sh.get_workflow_key("dependency:graph", wf), mapping={f"{wf}-t1": "[]"})
    await r.xadd(f"{{shard:{sh.get_shard(wf)}}}:events:{wf}", {"event_type": "workflow:completed"})
    await r.sadd(sh.get_signal_key("waiters", wf, "go"), f"{wf}-t2")
    await schedule_timer(r, wf, f"{wf}-t1", time.time() + 999, {b"wake_time": str(time.time() + 999).encode()})
    await r.hset(b"{shard:0}:index:task_workflow", mapping={f"{wf}-t1": wf, f"{wf}-t2": wf})
    await r.hset(b"{shard:0}:index:workflow_shards", wf, str(sh.get_shard(wf)))
    await r.zadd(f"{{shard:{sh.get_shard(wf)}}}:workflows:by_status:{status}", {wf: 1})
    await A.mark_finished(r, wf, finished_at or time.time())
    return wf, ref, big


async def test_archive_run_writes_manifest_and_blobs_then_clears_redis(r, archive):
    await r.set("unrelated", "stays")
    wf, ref, big = await make_run(r)

    manifest = await A.archive_run(r, archive, wf)

    stored = await archive.get_run(wf)
    assert stored["workflow_id"] == wf and stored["status"] == "completed"
    assert [t["key"] for t in stored["tasks"]] == ["load", "wait"]
    assert stored["tasks"][0]["state"]["result"] == ref                     # reference kept
    assert stored["tasks"][0]["attempts"][0]["status"] == "completed"
    assert stored["events"][0]["event_type"] == "workflow:completed"
    assert stored["blobs"] == [ref["$blob"]] == manifest["blobs"]
    assert json.loads(await archive.get_blob(ref["$blob"])) == big          # content-addressed copy
    assert await archive.store.exists(A.blob_object(ref["$blob"]))

    # nothing of the run is left in Redis: the unrelated key stays, and the
    # run is now listed as archived (shared index keys with its summary)
    # the shared backup queue (a seal of the run went through it - core/evidence.py) is not the run's
    keys = sorted(k.decode() for k in await r.keys("*") if not k.decode().endswith(":objects:outbox"))
    assert not [k for k in keys if wf in k]
    assert set(keys) == {"unrelated", "{shard:0}:archive:counts",
                         f"{{shard:{sh.get_shard(wf)}}}:archive:runs",
                         f"{{shard:{sh.get_shard(wf)}}}:archive:summaries",
                         f"{{shard:{sh.get_shard(wf)}}}:archive:listed",          # its lifetime in Redis
                         f"{{shard:{sh.get_shard(wf)}}}:archive:task_summaries"}


async def test_blob_falls_back_to_the_archive(r, archive, monkeypatch):
    wf, ref, big = await make_run(r)
    await A.archive_run(r, archive, wf)
    monkeypatch.setattr(A, "_archive", archive)
    assert await blobs.load(r, ref) == big


async def test_runs_due_respects_both_periods(r):
    day = 86400
    now = time.time()
    await make_run(r, "workflow-ok-old", "completed", now - 8 * day)
    await make_run(r, "workflow-ok-new", "completed", now - 1 * day)
    await make_run(r, "workflow-bad-mid", "failed", now - 8 * day)       # failed: kept 30 days
    await make_run(r, "workflow-bad-old", "failed", now - 31 * day)
    settings = A.archive_settings({"archive": {}})
    assert sorted(await A.runs_due(r, settings, now)) == ["workflow-bad-old", "workflow-ok-old"]


async def test_index_finished_runs_backfills(r):
    await r.hset(sh.get_workflow_key("state", "workflow-legacy"), mapping={
        "status": "completed", "completed_at": "2026-01-01T10:00:00"})
    await r.hset(sh.get_workflow_key("state", "workflow-busy"), mapping={"status": "running"})
    assert await A.index_finished_runs(r) == 1
    scores = await r.zrange(A.finished_index_key(sh.get_shard("workflow-legacy")), 0, -1, withscores=True)
    assert scores[0][0] == b"workflow-legacy"


async def test_trim_keeps_what_a_group_still_needs(r):
    from gleitzeit.workers.archive_worker import trim_stream
    key = b"{shard:3}:task:ready"
    ids = [await r.xadd(key, {"n": str(i)}) for i in range(6)]
    await r.xgroup_create(key, "g1", id="0")
    await r.xgroup_create(key, "g2", id="0")
    await r.xreadgroup("g1", "c", {key: ">"}, count=6)
    await r.xack(key, "g1", *ids[:4])               # g1: 4 done, 2 pending
    await r.xreadgroup("g2", "c", {key: ">"}, count=3)
    await r.xack(key, "g2", *ids[:3])               # g2: 3 done, 3 not yet delivered

    removed = await trim_stream(r, key, cutoff_ms=int(time.time() * 1000) + 60_000)

    assert removed == 3                              # only what both groups are done with
    assert [e[0] for e in await r.xrange(key)] == ids[3:]


async def test_garbage_collection(r, archive, tmp_path, monkeypatch):
    """Retention: the run's id is retired, its pointer goes; its manifest is
    unreferenced and swept by a later pass; its blob after that (each sweep
    two-pass, gc_grace_seconds apart)."""
    monkeypatch.setenv("GLEITZEIT_RETIRED_ID_KEYS", str(tmp_path / "keys.json"))
    wf, ref, _ = await make_run(r)
    await A.archive_run(r, archive, wf)
    archive.settings["keep_in_archive_days"] = 1
    grace = archive.settings["gc_grace_seconds"]
    now = time.time()
    assert await A.collect_garbage(archive, now, r) == {"runs": 0, "blobs": 0, "manifests": 0}
    later = now + 2 * 86400
    assert (await A.collect_garbage(archive, later, r))["runs"] == 1
    assert await archive.get_run(wf) is None and await archive.get_blob(ref["$blob"]) is not None
    assert (await A.collect_garbage(archive, later + grace, r))["manifests"] == 1   # marked, then swept
    await A.collect_garbage(archive, later + 2 * grace, r)                           # its blob: marked
    assert (await A.collect_garbage(archive, later + 3 * grace, r))["blobs"] == 1
    assert await archive.get_blob(ref["$blob"]) is None


async def test_gc_never_deletes_the_data_of_a_run_being_archived(r, archive):
    """The archiver writes the blobs first and the manifest later. A GC pass that
    marked in between saw the blobs unreferenced and deleted them - the run was
    archived without its data. Now a pass only records them; the next deletes
    what is still unreferenced, and by then the manifest is there."""
    wf, ref, _ = await make_run(r, wf="workflow-gc-race")
    archive.settings["keep_in_archive_days"] = 1
    manifest = await A.build_manifest(r, wf)
    for digest in manifest["blobs"]:                           # halfway: blobs written...
        await archive.put_blob(digest, await r.get(blobs.blob_key(wf, digest)))
    now = time.time()
    await A.collect_garbage(archive, now, r)                   # ...a GC pass marks now
    await archive.put_manifest(A.canonical_bytes(manifest))    # ...then the manifest
    out = await A.collect_garbage(archive, now + archive.settings["gc_grace_seconds"], r)
    assert out["blobs"] == 0 and await archive.get_blob(ref["$blob"]) is not None


async def test_gc_keeps_a_blob_a_new_run_refers_to(r, archive):
    """Blobs are written once: a run archived after a pass finds its blob already
    there (recorded as unreferenced) and does not write it again. A recorded
    candidate is checked again before it is deleted: the next pass sees the new
    manifest - the blob stays. (Guards the two-pass sweep itself.)"""
    wf, ref, _ = await make_run(r, wf="workflow-gc-shared")
    archive.settings["keep_in_archive_days"] = 1
    manifest = await A.build_manifest(r, wf)
    digest = manifest["blobs"][0]
    await archive.put_blob(digest, await r.get(blobs.blob_key(wf, digest)))   # an orphan, say
    now = time.time()
    await A.collect_garbage(archive, now, r)                   # recorded as unreferenced
    await A.archive_run(r, archive, wf)                        # a new run refers to it (not rewritten)
    out = await A.collect_garbage(archive, now + archive.settings["gc_grace_seconds"], r)
    assert out["blobs"] == 0 and await archive.get_blob(ref["$blob"]) is not None


async def test_gc_waits_the_grace_period(r, archive):
    archive.settings["keep_in_archive_days"] = 1
    await archive.store.put("objects/sha256/00/orphan", b"{}")
    now = time.time()
    await A.collect_garbage(archive, now, r)
    assert (await A.collect_garbage(archive, now + 60, r))["blobs"] == 0         # too soon
    assert await archive.store.exists("objects/sha256/00/orphan")
    assert (await A.collect_garbage(archive, now + archive.settings["gc_grace_seconds"], r))["blobs"] == 1
    assert not await archive.store.exists("objects/sha256/00/orphan")


def test_environment_overrides_the_file(monkeypatch, tmp_path):
    """GLEITZEIT_ARCHIVE_* win over gleitzeit.yaml, like the other GLEITZEIT_*
    variables (the path used to apply only when the file set none - and the
    shipped file sets one)."""
    config = {"archive": {"path": "~/from-file", "backend": "filesystem",
                          "s3": {"endpoint": "http://file:9000", "bucket": "file"}}}
    assert A.archive_settings(config)["path"] == "~/from-file"
    monkeypatch.setenv("GLEITZEIT_ARCHIVE_PATH", str(tmp_path))
    assert A.archive_settings(config)["path"] == str(tmp_path)
    assert A.get_archive(config).store.root == tmp_path
    monkeypatch.setenv("GLEITZEIT_ARCHIVE_BACKEND", "s3")
    assert A.archive_settings(config)["backend"] == "s3"
    # empty means "not set" for all of them (compose files pass ${VAR:-})
    monkeypatch.setenv("GLEITZEIT_ARCHIVE_PATH", "")
    monkeypatch.setenv("GLEITZEIT_S3_BUCKET", "")
    assert A.archive_settings(config)["path"] == "~/from-file"
    monkeypatch.setenv("GLEITZEIT_S3_ENDPOINT", "http://env:9000")
    monkeypatch.setattr(A, "S3Store", lambda **kw: kw)          # what the store is made with
    store = A.get_archive(config).store
    assert (store["bucket"], store["endpoint"]) == ("file", "http://env:9000")


class _SlowReads(A.FileSystemStore):
    """Reads take a while - so two backups of one run both read the ref before
    either writes (the interleaving that moved the ref back)."""

    async def get(self, key):
        import asyncio
        data = await super().get(key)              # what the store held when the read started
        await asyncio.sleep(0.2)
        return data


async def test_concurrent_ref_updates_never_move_the_ref_back(r, tmp_path):
    """put_ref reads, checks, writes. Two at once - two archive workers (one per
    machine), or a backup next to archive_run - both read version 3; the newer (5)
    wrote first, the older (4) after it: the ref moved back to 4. A lock per run
    (in Redis) makes the read-check-write one step."""
    import asyncio
    wf = "workflow-ref-race"
    archive = A.Archive(_SlowReads(str(tmp_path / "archive")), A.archive_settings({"archive": {}}))
    await archive.put_ref(wf, "c3", 3, redis=r)

    async def later(coro):
        await asyncio.sleep(0.05)
        return await coro

    await asyncio.gather(archive.put_ref(wf, "c5", 5, redis=r), later(archive.put_ref(wf, "c4", 4, redis=r)))
    assert (await archive.get_ref(wf))["version"] == 5
    await asyncio.gather(archive.put_ref(wf, "c7", 7, redis=r), archive.put_ref(wf, "c6", 6, redis=r))
    assert (await archive.get_ref(wf))["head"] == "c7"


async def test_the_report_of_an_archived_run_is_the_same_as_before(r, archive):
    """The report is computed from the manifest - live (built from Redis) and
    archived (the stored one) go through the same code: the same report,
    also for a result that was a blob (read from the archive afterwards)."""
    from gleitzeit.core.report import build_report
    wf, ref, big = await make_run(r, wf="workflow-report-archived")
    data_key = sh.get_workflow_key("data", wf)
    definition = json.loads(await r.hget(data_key, "workflow"))
    await r.hset(data_key, "workflow", json.dumps({**definition, "result": "${load}"}))   # the blob is the result
    before = await build_report(await A.build_manifest(r, wf, events=False), reader=r, archive=archive)
    await A.archive_run(r, archive, wf)
    assert await r.exists(sh.get_workflow_key("state", wf).encode()) == 0          # gone from Redis
    after = await build_report(await archive.get_run(wf), archive=archive)
    for part in ("run", "result", "outcome", "tasks", "describes", "definition"):
        assert after[part] == before[part], part
    # the blob, resolved (read back from the archive afterwards) - large, so a preview with its size
    assert before["result"]["from"] == "result" and before["result"]["available"]
    assert before["result"]["size"] > blobs.THRESHOLD and before["result"]["preview"].startswith('{"text": "xxx')


async def test_store_stats_count_and_size(tmp_path):
    """stats(prefix): how many objects and how many bytes - the System page's
    Storage tab; `capped` once more than `cap` objects were seen."""
    store = A.FileSystemStore(str(tmp_path))
    await store.put("blobs/sha256/ab/one", b"x" * 10)
    await store.put("blobs/sha256/cd/two", b"y" * 5)
    await store.put("runs/w.json", b"{}")
    assert await store.stats("blobs/") == {"count": 2, "bytes": 15, "capped": False}
    assert await store.stats("nothing/") == {"count": 0, "bytes": 0, "capped": False}
    assert (await store.stats("blobs/", cap=1))["capped"] is True


async def test_finished_runs_by_time_and_status(r):
    now = time.time()
    await make_run(r, "workflow-old", finished_at=now - 3600)
    await make_run(r, "workflow-new", finished_at=now - 60)
    await make_run(r, "workflow-bad", status="cancelled", finished_at=now - 30)
    assert await A.finished_runs(r) == ["workflow-old", "workflow-new", "workflow-bad"]     # oldest first
    assert await A.finished_runs(r, after=now - 120) == ["workflow-new", "workflow-bad"]
    assert await A.finished_runs(r, before=now - 120) == ["workflow-old"]
    assert await A.finished_runs(r, statuses=["failed"]) == ["workflow-bad"]               # cancelled with failed
    assert await A.finished_runs(r, limit=1) == ["workflow-old"]


async def test_archive_now_takes_finished_runs_only(r, archive):
    done, _, _ = await make_run(r, "workflow-done")
    await r.hset(sh.get_workflow_key("state", "workflow-live"), "status", "running")
    taken, _, _ = await make_run(r, "workflow-taken")
    await r.set(f"{{shard:{sh.get_shard(taken)}}}:archive:lock:{taken}", "worker")        # another worker has it

    out = await A.archive_now(r, archive, [done, "workflow-live", "workflow-gone", taken])
    assert out["archived"] == [done] and out["failed"] == {}
    assert out["skipped"] == {"workflow-live": "not finished (running)", "workflow-gone": "not found",
                              taken: "being archived by another worker"}
    assert not await r.exists(sh.get_workflow_key("state", done))
    assert (await archive.get_run(done))["workflow_id"] == done
    assert await r.exists(sh.get_workflow_key("state", taken))                            # untouched
    assert (await A.archive_now(r, archive, [done]))["skipped"] == {done: "already archived"}


async def test_a_finished_run_leaves_the_indexes_of_active_runs(r):
    """It stayed in by_status:running - /metrics counted it as running and
    every reconciliation cycle checked it again (audit 0.5.6, C7)."""
    wf = "workflow-index-1"
    shard = sh.get_shard(wf)

    def index(status):
        return f"{{shard:{shard}}}:workflows:by_status:{status}".encode()
    await r.zadd(index("running"), {wf: 1})
    await r.hset(sh.get_workflow_key("state", wf).encode(), b"status", b"completed_with_failures")
    await A.mark_finished(r, wf)
    assert await r.zscore(index("running"), wf) is None
    assert await r.zscore(index("completed_with_failures"), wf) is not None

    await r.zadd(index("paused"), {wf: 1})                       # a paused run cancelled: status written after
    await r.hset(sh.get_workflow_key("state", wf).encode(), b"status", b"paused")
    await A.mark_finished(r, wf, status="cancelled")
    assert await r.zscore(index("paused"), wf) is None and await r.zscore(index("cancelled"), wf) is not None
    assert await r.zscore(index("running"), wf) is None


def test_a_run_id_cannot_reach_another_runs_archive_entry(tmp_path):
    """Adversarial audit A02: the archive's object keys were built from the run
    id as given - the store only checked that a path stays inside the archive,
    so `../runs/<victim>` replaced another run's archived manifest."""
    store = A.FileSystemStore(str(tmp_path))
    for bad in ("../runs/victim", "a/b", "..", "x\\\\y", ""):
        with pytest.raises(ValueError):
            A.run_object(bad)
        with pytest.raises(ValueError):
            A.seal_object(bad, 1)
    assert A.run_object("patient-4711-ct") == "runs/patient-4711-ct.json"
    assert store._path(A.run_object("workflow-1")).name == "workflow-1.json"


def test_a_submitted_run_id_is_checked():
    """A02: POST /workflows took any workflow_id - also `../runs/<victim>` or one
    with `}` / `:` that breaks the Redis key layout."""
    from gleitzeit.api.routes.workflows import RUN_ID
    for good in ("workflow-1b2c", "patient-4711-ct", "Run_7.v2"):
        assert RUN_ID.match(good)
    for bad in ("../runs/victim", "a/b", "{shard:0}x", "a:b", "-x", "", "x" * 129, "a b"):
        assert not RUN_ID.match(bad)


async def test_a_run_resumed_after_its_check_is_not_archived(r, archive):
    """V04 (adversarial audit): archive_now verified a failed run, it was
    resumed (retry_workflow) before archive_run - the old manifest was archived
    as verified and the resumed run's live data deleted from Redis. A resume
    while the run is being archived is refused, and archive_run refuses a run
    that is no longer the one it was given."""
    from gleitzeit.core.workflow_state import ResumeError, request_resume
    wf, _, _ = await make_run(r, wf="workflow-arch-resumed", status="failed")
    await r.hset(sh.get_workflow_key("state", wf), b"status", b"failed")
    await r.sadd(sh.get_workflow_key("tasks:failed", wf), f"{wf}-t1")
    manifest = await A.build_manifest(r, wf)                       # what was verified
    await r.hset(sh.get_workflow_key("state", wf), b"status", b"running")   # resumed meanwhile
    with pytest.raises(A.RunChanged):
        await A.archive_run(r, archive, wf, manifest=manifest)
    assert await r.exists(sh.get_workflow_key("state", wf))        # its live data stays
    assert await archive.get_run(wf) is None

    await r.hset(sh.get_workflow_key("state", wf), b"status", b"failed")
    lock = f"{{shard:{sh.get_shard(wf)}}}:archive:lock:{wf}".encode()
    await r.set(lock, b"archive")                                  # an archiver is at it
    with pytest.raises(ResumeError, match="archived"):
        await request_resume(r, wf)


async def test_an_archiver_whose_lock_ran_out_frees_no_other_lock(r, archive, monkeypatch):
    """E12 (adversarial audit): the archive lock was released by deleting the
    key, whoever held it. An archiver slower than the lock (5 minutes) freed the
    lock of the next one - a resume (refused while the lock is held) or a third
    archiver could then go ahead. An archiver now releases its own lock only,
    and one that lost it does not go on to archive (delete the live data)."""
    wf, _, _ = await make_run(r, wf="workflow-arch-slow")
    lock = f"{{shard:{sh.get_shard(wf)}}}:archive:lock:{wf}".encode()
    check = A._evidence_before_archiving

    async def slow(redis, store, workflow_id):
        await redis.set(lock, b"the-next-archiver", ex=300)       # ours ran out, another took it
        return await check(redis, store, workflow_id)
    monkeypatch.setattr(A, "_evidence_before_archiving", slow)
    out = await A.archive_now(r, archive, [wf], owner="slow-worker")
    assert await r.get(lock) == b"the-next-archiver"              # not freed by the slow one
    assert out["archived"] == [] and "lease" in out["skipped"][wf]
    assert await r.exists(sh.get_workflow_key("state", wf))       # its live data stays


async def test_a_blob_changed_after_the_check_is_not_archived_under_its_digest(r, archive):
    """V02 (adversarial audit): archive_run read each blob from Redis again after
    the run had been verified and wrote it under the digest the manifest names,
    unchecked - a value changed in between went into the content-addressed
    archive as the original. The bytes are hashed when written now; a mismatch
    stops archiving and the run stays in Redis."""
    from gleitzeit.core.blobs import blob_key
    wf, ref, _ = await make_run(r, wf="workflow-arch-blob")
    manifest = await A.build_manifest(r, wf)                      # what was verified
    await r.set(blob_key(wf, ref["$blob"]), b'{"text": "changed"}')
    with pytest.raises(ValueError, match="does not match its digest"):
        await A.archive_run(r, archive, wf, manifest=manifest)
    assert await archive.get_blob(ref["$blob"]) is None
    assert await r.exists(sh.get_workflow_key("state", wf))       # its live data stays
