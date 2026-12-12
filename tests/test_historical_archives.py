"""Archives written by released versions (tests/fixtures/archives, made by
make_fixture.sh with the gleitzeit:0.5.6 and gleitzeit:0.5.8 images - not by
the current code): seal schema 1 and 2. They must stay readable and verify as
they were made, with an empty Redis; verification says what each schema does
not cover; and nothing the 0.5.9 archive protocol or garbage collection does
rewrites them."""

import hashlib
import json
import shutil
import time
from pathlib import Path

import pytest
import redis.asyncio as aioredis

from conftest import TEST_REDIS_URL
from gleitzeit.core import archive as A
from gleitzeit.core import commits, evidence

FIXTURES = Path(__file__).parent / "fixtures" / "archives"
CASES = [("schema1", 1, "0.5.6"), ("schema2", 2, "0.5.8")]

pytestmark = pytest.mark.redis


def tree(root: Path) -> dict:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture
def copy(tmp_path):
    """A copy of a fixture's archive (the checked-in one is never touched)."""
    def make(name):
        dest = tmp_path / name
        shutil.copytree(FIXTURES / name / "archive", dest)
        settings = A.archive_settings({"archive": {"path": str(dest), "lease_seconds": 3,
                                                   "max_archive_seconds": 30, "gc_grace_seconds": 60}})
        return dest, A.Archive(A.FileSystemStore(str(dest)), settings)
    return make


@pytest.fixture
async def r():
    client = aioredis.from_url(TEST_REDIS_URL)
    await client.flushdb()                         # an empty Redis
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.mark.parametrize("name,schema,version", CASES)
def test_the_fixtures_are_unchanged(name, schema, version):
    """Made once by the released version; checked in with their checksums."""
    sums = dict(reversed(line.split("  ", 1)) for line in (FIXTURES / name / "SHA256SUMS").read_text().splitlines())
    root = FIXTURES / name
    assert {k: v for k, v in tree(root / "archive").items()} == {k[len("archive/"):]: v for k, v in sums.items()}
    assert f"version {version}" in (root / "VERSION").read_text()


@pytest.mark.parametrize("name,schema,version", CASES)
async def test_an_earlier_archive_is_read_and_verified_without_redis(r, copy, name, schema, version):
    _, archive = copy(name)
    wf = f"fixture-{name}"
    assert await archive.archived_ids() == [wf]
    manifest = await archive.get_run(wf)
    assert manifest["workflow_id"] == wf and manifest["status"] == "completed"
    # its seal: the bytes as written, the hash as recorded
    raw = await archive.get_seal(wf, 1)
    seal = json.loads(raw)
    assert evidence.seal_bytes(seal) == raw
    assert evidence.seal_hash(seal["envelope"]) == seal["seal"] == manifest["seals"][0]["seal"]
    # deep verification, nothing from Redis
    check = await evidence.verify(manifest, live=None, archive=archive, deep=True)
    assert check["verified"] is True and check["chain_verified"] and check["anchored"], check
    assert check["seal_schema"] == schema
    assert bool(check["limitations"]) == (schema == 1)               # schema 1 says what it lacks
    # the history verifies from the manifest alone
    assert await commits.verify_chain(A.ManifestRedis(manifest), wf) == []
    # the large value is in the archive and matches its digest
    for digest in manifest["blobs"]:
        assert A.digest_of_bytes(await archive.get_blob(digest)) == digest


@pytest.mark.parametrize("name,schema,version", CASES)
async def test_the_new_protocol_rewrites_no_earlier_evidence(r, copy, name, schema, version, monkeypatch, tmp_path):
    """Recovery, garbage collection far past the grace period, a claim of the
    run's id - every file of the earlier archive stays byte for byte."""
    from gleitzeit.core import archive_protocol as P
    from gleitzeit.core.run_ids import DuplicateWorkflowId, claim
    monkeypatch.setenv("GLEITZEIT_RETIRED_ID_KEYS", str(tmp_path / "keys.json"))
    root, archive = copy(name)
    before = tree(root)
    await P.recover(r, archive)
    now = time.time()
    for i in range(4):
        await A.collect_garbage(archive, now + i * 3 * archive.settings["gc_grace_seconds"], r)
    with pytest.raises(DuplicateWorkflowId):
        await claim(r, f"fixture-{name}", True, archive)              # its id is taken
    after = {k: v for k, v in tree(root).items() if not k.startswith("gc/")}
    assert after == before
