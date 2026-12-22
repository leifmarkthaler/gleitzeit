"""How often a run's graph is read, and that reading it less never changes what is read.

A run's graph (core/run_graph.py) is its definition plus the tasks committed on top of it. It is
kept per reader while the run's head is unchanged: the first lookup reads and parses it, the next
ones on the same reader use that copy, a new head reads it again, and a forced read
(`cached=False`) always reads what is stored. Readers never share a copy - a snapshot of a run and
the live store, or two snapshots of the same run and head, each read their own.

Evidence records (core/evidence.py) resolve every finished task's input, and each resolution looks
the graph up. Without a working copy every lookup read the whole graph again: the work grew with
the square of the run's size. These tests count the reads of the added tasks and the entries
decoded, at growing sizes, and check that the records are the same as with a fresh read on every
lookup. No services: the runs are synthetic manifests read through the archive's manifest reader.
"""

import asyncio
import copy

import pytest

from gleitzeit.core import archive, commits, evidence, run_graph
from gleitzeit.core.sharding import default_sharding as sh

RUN = "run-graph-reads"
HEAD = "head-synthetic-1"


def _node(key, deps=(), params=None, **extra):
    return {"id": f"id-{key}", "key": key, "dependencies": [f"id-{d}" for d in deps],
            "params": params if params is not None else {"value": key},
            "protocol": "python/v1", "method": "python/execute", **extra}


def snapshot(items, run=RUN, head=HEAD):
    """A finished run: two roots, a map collector and a three-step body per item."""
    roots = [_node("source"), _node("settings"),
             _node("each", deps=["source", "settings"], params={"text": "${source.v}"})]
    added = []
    for i in range(items):
        body = [_node(f"read{i}", params={"item": i}),
                _node(f"score{i}", deps=[f"read{i}"], params={"from": f"${{read{i}.v}}"}),
                _node(f"note{i}", deps=[f"score{i}", "settings"],
                      params={"score": f"${{score{i}.v}}", "with": "${settings.v}"})]
        for j, task in enumerate(body):
            task.update(template="id-each", item_index=i, item_final=j == 2)
            added.append({"task": task, "v": 1, "pos": len(added)})
    tasks = [{"task_id": t["id"], "key": t["key"], "attempts": [],
              "state": {"status": "completed", "result": {"v": n}}}
             for n, t in enumerate(roots + [e["task"] for e in added])]
    return {"workflow_id": run, "definition": {"name": "reads", "tasks": roots},
            "state": {"status": "completed", "graph_head": head},
            "graph": {"added": added, "commits": [], "objects": {}}, "tasks": tasks}


class CountingReader(archive.ManifestRedis):
    """The manifest reader, counting the full reads of the added tasks and the entries decoded."""

    reads = 0
    decoded = 0

    async def hgetall(self, key):
        data = await super().hgetall(key)
        if self._b(key) == commits.nodes_key(self._run):
            CountingReader.reads += 1
            CountingReader.decoded += len(data)
        return data

    def __init__(self, manifest, blobs=None):
        super().__init__(manifest, blobs=blobs)
        self._run = manifest["workflow_id"]


@pytest.fixture
def counted(monkeypatch):
    """Every manifest reader the code makes counts its reads."""
    monkeypatch.setattr(archive, "ManifestRedis", CountingReader)
    CountingReader.reads = CountingReader.decoded = 0
    return CountingReader


def _reset():
    CountingReader.reads = CountingReader.decoded = 0


def _uncached(monkeypatch):
    """Every graph lookup reads what is stored - the reference the records are compared with."""
    original = run_graph.load

    async def fresh(redis, workflow_id, cached=True):
        return await original(redis, workflow_id, cached=False)
    monkeypatch.setattr(run_graph, "load", fresh)
    return lambda: monkeypatch.setattr(run_graph, "load", original)


def _set_head(reader, run, head):
    reader._hashes[sh.get_workflow_key("state", run).encode()][b"graph_head"] = head.encode()


def _add_node(reader, run, key):
    import json
    nodes = reader._hashes[commits.nodes_key(run)]
    task = _node(key)
    nodes[task["id"].encode()] = json.dumps({"task": task, "v": 2, "pos": len(nodes)}).encode()


# ------------------------------------------------------------------------- the copy per reader

def test_a_cold_lookup_fills_and_the_next_one_on_the_same_reader_is_a_hit(counted):
    reader = CountingReader(snapshot(4))
    first = asyncio.run(run_graph.load(reader, RUN))
    second = asyncio.run(run_graph.load(reader, RUN))
    assert len(first.tasks) == 3 + 4 * 3
    assert second is first, "an unchanged graph was read and parsed again"
    assert (counted.reads, counted.decoded) == (1, 12)


def test_a_new_head_reads_the_graph_again(counted):
    reader = CountingReader(snapshot(4))
    before = asyncio.run(run_graph.load(reader, RUN))
    _add_node(reader, RUN, "late")
    _set_head(reader, RUN, "head-synthetic-2")
    after = asyncio.run(run_graph.load(reader, RUN))
    assert counted.reads == 2
    assert after.task("id-late") and not before.task("id-late")


def test_a_forced_read_reads_what_is_stored_even_with_a_warm_copy(counted):
    reader = CountingReader(snapshot(4))
    warm = asyncio.run(run_graph.load(reader, RUN))
    _add_node(reader, RUN, "beside")                         # changed under an unchanged head
    forced = asyncio.run(run_graph.load(reader, RUN, cached=False))
    assert counted.reads == 2
    assert forced.task("id-beside") and not warm.task("id-beside")


def test_two_readers_of_the_same_run_and_head_never_share_a_copy(counted):
    a, b = snapshot(4), snapshot(4)
    b["definition"]["tasks"][0]["params"] = {"value": "changed"}
    reader_a, reader_b = CountingReader(a), CountingReader(b)
    graph_a = asyncio.run(run_graph.load(reader_a, RUN))
    graph_b = asyncio.run(run_graph.load(reader_b, RUN))
    assert graph_a.task("id-source")["params"] == {"value": "source"}
    assert graph_b.task("id-source")["params"] == {"value": "changed"}
    assert counted.reads == 2


# ------------------------------------------------------------------------- evidence records

@pytest.mark.parametrize("items", [12, 48, 192])
def test_records_read_the_added_tasks_a_fixed_number_of_times_as_the_map_grows(counted, items):
    manifest = snapshot(items)
    _reset()
    run_rec, task_recs = asyncio.run(evidence.records_of(manifest))
    assert len(task_recs) == 3 + 3 * items and all(r.get("input") for r in task_recs)
    assert counted.reads <= 2, f"{counted.reads} full reads of the added tasks for {len(task_recs)} tasks"
    assert counted.decoded <= 2 * 3 * items


@pytest.mark.parametrize("items", [12, 48])
def test_records_are_the_same_as_with_a_fresh_read_on_every_lookup(counted, monkeypatch, items):
    manifest = snapshot(items)
    cached = asyncio.run(evidence.records_of(manifest))
    restore = _uncached(monkeypatch)
    fresh = asyncio.run(evidence.records_of(manifest))
    restore()
    assert cached == fresh
    assert evidence.root_of(*cached) == evidence.root_of(*fresh)


def _sealed(manifest):
    """The manifest with a seal over its own records (version 1)."""
    run_rec, task_recs = asyncio.run(evidence.records_of(manifest))
    root, leaves = evidence.root_of(run_rec, task_recs)
    envelope = {**evidence.RULES, "run": manifest["workflow_id"], "version": 1, "previous": None,
                "finish_generation": 1, "retrospective": False, "graph_head": None, "evidence_root": root,
                "tasks": len(task_recs), "sealed_at": "2026-12-22T00:00:00"}
    seal = {"envelope": envelope, "seal": evidence.seal_hash(envelope), "leaves": leaves}
    return {**manifest, "seals": [seal]}


def test_a_warm_copy_never_hides_a_damaged_snapshot_of_the_same_run_and_head(counted, monkeypatch):
    original = _sealed(snapshot(12))
    damaged = copy.deepcopy(original)
    for entry in damaged["graph"]["added"]:
        if entry["task"]["key"] == "score3":
            entry["task"]["params"] = {"from": "${read4.v}"}     # the stored node, changed

    async def warm_then_check():
        for reader in (CountingReader(original), CountingReader(original)):
            await run_graph.load(reader, RUN)
        await evidence.records_of(original)
        return (await evidence.verify(original), await evidence.verify(damaged),
                await evidence.records_of(damaged))

    intact, broken, damaged_recs = asyncio.run(warm_then_check())
    assert intact["verified"] is True and intact["changed"] == []
    assert broken["verified"] is False and broken["changed"] == ["score3"]
    restore = _uncached(monkeypatch)
    assert damaged_recs == asyncio.run(evidence.records_of(damaged))
    restore()


# ------------------------------------------------------------------------- the event loop meanwhile

async def _beats_during(work):
    """How often a callback queued on the loop ran while `work` ran."""
    beats, done = [0], [False]

    async def heartbeat():
        while not done[0]:
            beats[0] += 1
            await asyncio.sleep(0)
    beat = asyncio.ensure_future(heartbeat())
    await asyncio.sleep(0)
    start = beats[0]
    result = await work
    during = beats[0] - start
    done[0] = True
    await beat
    return during, result


def test_record_generation_lets_other_work_on_the_loop_run():
    manifest = snapshot(200)
    during, (run_rec, task_recs) = asyncio.run(_beats_during(evidence.records_of(manifest)))
    assert len(task_recs) == 603
    assert during >= 4, f"the loop ran other work {during} times while 603 records were made"


def test_the_checks_report_lets_other_work_on_the_loop_run():
    from gleitzeit.core.report import build_report
    manifest = snapshot(400)
    during, report = asyncio.run(_beats_during(build_report(manifest)))
    assert report["outcome"]["tasks"] == 1203
    assert during >= 2, f"the loop ran other work {during} times while the report of 1203 tasks was built"


# ------------------------------------------------------------------------- the live store

@pytest.mark.redis
def test_the_live_store_keeps_its_copy_until_the_head_moves():
    import json
    import redis.asyncio as aioredis
    from conftest import REDIS_URL, TEST_DB

    async def main():
        r = aioredis.from_url(REDIS_URL, db=TEST_DB)
        other = aioredis.from_url(REDIS_URL, db=TEST_DB)
        run = "run-graph-reads-live"
        manifest = snapshot(4, run=run)
        try:
            await r.flushdb()
            await r.hset(sh.get_workflow_key("data", run), "workflow", json.dumps(manifest["definition"]))
            await r.hset(commits.nodes_key(run), mapping={e["task"]["id"]: json.dumps(e)
                                                          for e in manifest["graph"]["added"]})
            await r.hset(sh.get_workflow_key("state", run), "graph_head", HEAD)
            first = await run_graph.load(r, run)
            again = await run_graph.load(r, run)
            elsewhere = await run_graph.load(other, run)
            forced = await run_graph.load(r, run, cached=False)
            await r.hset(sh.get_workflow_key("state", run), "graph_head", "head-synthetic-2")
            moved = await run_graph.load(r, run)
            return first, again, elsewhere, forced, moved
        finally:
            await r.flushdb()
            await r.aclose()
            await other.aclose()

    first, again, elsewhere, forced, moved = asyncio.run(main())
    assert len(first.tasks) == 15
    assert again is first, "the live store read and parsed an unchanged graph again"
    assert elsewhere is not first and elsewhere.task_ids == first.task_ids
    assert forced is not first and forced.task_ids == first.task_ids
    assert moved is not forced


def test_record_generation_also_yields_after_a_time_slice(monkeypatch):
    """Yielding only every so many records starves work that needs many short turns of the loop
    (a run's dispatch makes one Redis round trip per turn): a slice of time also ends a part."""
    from gleitzeit.core import pacing
    monkeypatch.setattr(evidence, "YIELD_EVERY", 10 ** 9)          # never by count
    monkeypatch.setattr(pacing, "SLICE_S", 0.0)                   # always by time
    manifest = snapshot(40)
    during, (run_rec, task_recs) = asyncio.run(_beats_during(evidence.records_of(manifest)))
    assert len(task_recs) == 123
    assert during >= 120, f"the loop ran other work {during} times while 123 records were made"


def test_the_checks_report_also_yields_after_a_time_slice(monkeypatch):
    from gleitzeit.core import pacing, report
    monkeypatch.setattr(report, "REPORT_YIELD_EVERY", 10 ** 9)
    monkeypatch.setattr(pacing, "SLICE_S", 0.0)
    manifest = snapshot(40)
    during, built = asyncio.run(_beats_during(report.build_report(manifest)))
    assert built["outcome"]["tasks"] == 123
    assert during >= 120, f"the loop ran other work {during} times while the report of 123 tasks was built"


class _ValueEqualReader(archive.ManifestRedis):
    """A reader that compares equal to, and hashes like, any other of the same run - a reader type
    with value equality. Weakly referenceable, as readers are."""

    def __init__(self, manifest, blobs=None):
        super().__init__(manifest, blobs=blobs)
        self._run = manifest["workflow_id"]

    def __eq__(self, other):
        return isinstance(other, _ValueEqualReader) and other._run == self._run

    def __hash__(self):
        return hash(self._run)


def test_readers_that_compare_equal_still_never_share_a_copy():
    a, b = snapshot(4), snapshot(4)
    b["definition"]["tasks"][0]["params"] = {"value": "changed"}
    reader_a, reader_b = _ValueEqualReader(a), _ValueEqualReader(b)
    assert reader_a == reader_b and hash(reader_a) == hash(reader_b) and reader_a is not reader_b
    graph_a = asyncio.run(run_graph.load(reader_a, RUN))
    graph_b = asyncio.run(run_graph.load(reader_b, RUN))
    assert graph_b.task("id-source")["params"] == {"value": "changed"}, \
        "a reader was answered with the copy of another reader that compares equal to it"
    assert graph_a.task("id-source")["params"] == {"value": "source"}
    assert asyncio.run(run_graph.load(reader_b, RUN)).task("id-source")["params"] == {"value": "changed"}


def test_a_reader_is_not_kept_alive_by_its_copies():
    import gc
    import weakref
    reader = CountingReader(snapshot(4))
    asyncio.run(run_graph.load(reader, RUN))
    gone = weakref.ref(reader)
    del reader
    gc.collect()
    assert gone() is None, "the table of copies kept a reader alive"
