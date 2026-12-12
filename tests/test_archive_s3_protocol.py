"""The archive protocol on an S3-compatible store (criterion P4): create-only
writes (If-None-Match: *) checked against the real store - a store that
overwrites is refused - and a run archived through pointer and manifest.
Needs GLEITZEIT_TEST_S3_ENDPOINT (+ _ACCESS_KEY, _SECRET_KEY): a throwaway
RustFS / Garage / MinIO container. Which stores were checked is recorded in
docs/features/archive.md."""

import os
import uuid

import pytest
import redis.asyncio as aioredis

from conftest import TEST_REDIS_URL
from gleitzeit.core import archive as A
from gleitzeit.core import archive_protocol as P
from gleitzeit.core.sharding import default_sharding as sh
from test_archive import make_run

pytestmark = pytest.mark.redis

ENDPOINT = os.environ.get("GLEITZEIT_TEST_S3_ENDPOINT")
# a store known not to honour If-None-Match (Garage up to v2.1.0): the archive
# must refuse it - the test checks that refusal instead of the archiving
UNSUPPORTED = os.environ.get("GLEITZEIT_TEST_S3_EXPECT_UNSUPPORTED") == "1"


@pytest.fixture
def s3_archive():
    if not ENDPOINT:
        pytest.skip("set GLEITZEIT_TEST_S3_ENDPOINT to check an S3-compatible store")
    settings = A.archive_settings({"archive": {"lease_seconds": 3, "max_archive_seconds": 30,
                                               "gc_grace_seconds": 60}})
    store = A.S3Store(ENDPOINT, os.environ.get("GLEITZEIT_TEST_S3_BUCKET") or f"gz-proto-{uuid.uuid4().hex[:8]}",
                      region=os.environ.get("GLEITZEIT_TEST_S3_REGION", "us-east-1"),
                      access_key=os.environ.get("GLEITZEIT_TEST_S3_ACCESS_KEY"),
                      secret_key=os.environ.get("GLEITZEIT_TEST_S3_SECRET_KEY"))
    return A.Archive(store, settings)


@pytest.fixture
async def r():
    client = aioredis.from_url(TEST_REDIS_URL)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


async def test_the_store_keeps_an_existing_object_on_a_create(s3_archive):
    store = s3_archive.store
    key = f"probe/test-{uuid.uuid4().hex}"
    assert await store.create(key, b"first") is True
    second = await store.create(key, b"second")
    kept = await store.get(key)
    await store.delete(key)
    if UNSUPPORTED:                                   # it overwrote: found by the probe, refused
        assert (second, kept) == (True, b"second")
        assert await s3_archive.verify_create_only() is False
        return
    assert second is False and kept == b"first"
    assert await s3_archive.verify_create_only() is True


async def test_a_run_is_archived_on_the_store(r, s3_archive):
    wf, _, _ = await make_run(r, f"workflow-s3-{uuid.uuid4().hex[:6]}")
    out = await P.archive_one(r, s3_archive, wf, s3_archive.settings)
    if UNSUPPORTED:                                   # refused: the run stays in Redis, nothing written
        assert out["outcome"] == "failed" and "create-only" in out["why"], out
        assert await r.exists(sh.get_workflow_key("state", wf))
        assert await s3_archive.get_pointer(wf) is None
        return
    assert out["outcome"] == "archived", out
    pointer = await s3_archive.get_pointer(wf)
    assert pointer["manifest"] == out["manifest"] and await s3_archive.has_manifest(pointer["manifest"])
    assert (await s3_archive.get_run(wf))["workflow_id"] == wf
    assert await r.keys(f"*{wf}*") == []
    # a second pointer cannot replace it
    assert await s3_archive.store.create(A.pointer_object(wf), b"{}") is False
