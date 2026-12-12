"""Blob store for large values (core/blobs.py), against Redis database 15."""

import json

import pytest
import redis.asyncio as aioredis

from conftest import REDIS_URL, TEST_DB, open_run
from gleitzeit.core import blobs

pytestmark = pytest.mark.redis

BIG = {"text": "x" * (blobs.THRESHOLD + 10)}


@pytest.fixture
async def r():
    client = aioredis.from_url(REDIS_URL, db=TEST_DB)   # a running `serve` uses database 0
    await client.flushdb()
    await open_run(client, "wf-1", "wf-2")                # blobs are written only for runs that exist
    yield client
    await client.flushdb()
    await client.aclose()


async def test_small_values_stay_inline(r):
    assert await blobs.store_value(r, "wf-1", {"n": 1}) == {"n": 1}
    assert await r.keys(b"*:blob*") == []


async def test_large_value_becomes_one_blob(r):
    ref = await blobs.store_value(r, "wf-1", BIG)
    again = await blobs.store_value(r, "wf-1", BIG)
    assert blobs.is_ref(ref) and ref == again and ref["run"] == "wf-1"
    assert ref["size"] == len(json.dumps(BIG).encode())
    assert await r.keys(b"*:blob:wf-1:*") == [blobs.blob_key("wf-1", ref["$blob"])]   # stored once
    assert await r.smembers(blobs.run_blobs_key("wf-1")) == {ref["$blob"].encode()}  # known to the run
    assert await blobs.load(r, ref) == BIG
    assert await blobs.store_value(r, "wf-1", ref) == ref         # a reference stays one


async def test_too_large_is_refused(r, monkeypatch):
    monkeypatch.setattr(blobs, "MAX_VALUE", blobs.THRESHOLD + 5)
    with pytest.raises(blobs.ValueTooLarge, match="max_value_mb"):
        await blobs.store_value(r, "wf-1", BIG)


async def test_materialize_nested(r):
    ref = await blobs.store_value(r, "wf-1", BIG)
    params = {"code": "x", "inputs": {"doc": ref, "small": 1}, "list": [ref]}
    assert blobs.contains_ref(params)
    out = await blobs.materialize(r, params)
    assert out == {"code": "x", "inputs": {"doc": BIG, "small": 1}, "list": [BIG]}
    assert not blobs.contains_ref(out)


async def test_copy_to_another_run(r):
    ref = await blobs.store_value(r, "wf-1", BIG)
    copied = await blobs.copy_blobs(r, {"a": ref}, "wf-2")
    assert copied["a"]["run"] == "wf-2" and copied["a"]["$blob"] == ref["$blob"]
    await r.delete(blobs.blob_key("wf-1", ref["$blob"]))          # original gone
    assert await blobs.load(r, copied["a"]) == BIG


async def test_missing_blob(r):
    with pytest.raises(blobs.BlobMissing):
        await blobs.load(r, {"$blob": "sha256:" + "00" * 32, "size": 1, "run": "wf-gone"})
    with pytest.raises(blobs.BlobMissing):                      # not an address at all
        await blobs.load(r, {"$blob": "sha256:../x", "size": 1, "run": "wf-gone"})


# --------------------------------------------------------------------------- forged references

def test_only_a_sha256_digest_is_a_blob_reference():
    """Audit 0.5.6, V5: `{"$blob": "sha256:../../runs/<other>.json", "run": ...}`
    was followed into any object of the archive (filesystem store)."""
    from gleitzeit.core.archive import blob_object, graph_object
    from gleitzeit.core.blobs import is_ref
    good = "sha256:" + "ab" * 32
    assert is_ref({"$blob": good, "run": "r"})
    for bad in ("sha256:../../runs/workflow-x.json", "sha256:" + "AB" * 32, "md5:" + "a" * 32,
                "sha256:" + "a" * 63, "sha256:" + "a" * 64 + "/x"):
        assert not is_ref({"$blob": bad, "run": "r"}), bad
        for build in (blob_object, graph_object):
            with pytest.raises(ValueError):
                build(bad)
    assert blob_object(good) == f"blobs/sha256/ab/{'ab' * 31}"


@pytest.mark.api
async def test_a_task_cannot_hand_on_a_blob_reference_of_its_own():
    """A result that looks like a reference: a forged path is a plain value
    (never followed); a real-looking one is refused - references are
    Gleitzeit's own."""
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    from test_e2e import finish, py
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "forged-blob", "tasks": [
            py("path", "result = {'$blob': 'sha256:../../runs/workflow-x.json', 'run': 'x'}"),
            py("read_path", "result = inputs['path']", ["path"])]})).workflow_id
        status, tasks = await finish(c, wf)
        refused = (await c.submit_workflow({"name": "forged-blob-digest", "tasks": [
            py("digest", "result = {'v': {'$blob': 'sha256:' + 'ab' * 32, 'run': 'workflow-other'}}")]})).workflow_id
        refused_status, refused_tasks = await finish(c, refused)
    assert status == "completed"
    assert tasks["read_path"]["result"] == {"$blob": "sha256:../../runs/workflow-x.json", "run": "x"}
    assert refused_status == "failed" and refused_tasks["digest"]["status"] == "failed"
    assert "blob reference" in str(refused_tasks["digest"].get("error"))
