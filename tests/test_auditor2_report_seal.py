"""Cross the report boundary with a real, sealed run and reconstruct its run record."""
import pytest
from test_auditor2_inputs import GleitzeitClient, API_URL, submit, py, redis, REDIS_URL
from test_evidence_e2e import _wait_sealed
from gleitzeit.core import evidence
from gleitzeit.core.archive import build_manifest


@pytest.mark.api
@pytest.mark.parametrize("kind", ["nested-hit", "flat-miss", "nested-miss"])
async def test_seal_check_summary(kind):
    r = redis.from_url(REDIS_URL)
    try:
        async with GleitzeitClient(API_URL) as c:
            spec = {"x": "${job.measurement}" if kind == "nested-hit" else "${job.unknown}"}
            if kind.startswith("nested"):
                spec = {"experiment": spec}
            wf, _ = await submit(c, [py("job", "result = {'measurement':42}")], result=spec)
            await _wait_sealed(r, wf, timeout=30)
            manifest = await build_manifest(r, wf, events=False)
            check = await evidence.verify(manifest, live=r)
            rec, tasks = await evidence.records_of(manifest, blobs=r)
            same = evidence.root_of(rec, tasks)[0] == manifest["seals"][-1]["envelope"]["evidence_root"]
            print("record", kind, "verified", check["verified"], "same root", same, "checks present", "checks" in rec)
            assert same and check["verified"]
            assert "checks" in rec, "the sealed run record lacks its checks summary"
    finally:
        await r.aclose()
