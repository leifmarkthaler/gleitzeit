"""A run as W3C PROV (core/export.py, docs/design/export.md) - against a
running `gleitzeit serve`: the profiles, content vs provenance identity, a
replay's reused results, attempts, files, determinism, live and archived,
and a round trip through the `prov` package."""

import asyncio
import json
import os

import pytest
import redis.asyncio as aioredis

from conftest import API_URL, REDIS_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core import export
from test_e2e import finish, py

pytestmark = pytest.mark.api

KEY = b"an experiment's key, 32 bytes!!!"
SECRET_NAME = "patient_mueller_findings"
SECRET_VALUE = "lumbar MRI: L4/5 disc herniation"


def definition():
    return {"name": "export-check", "tasks": [
        py(SECRET_NAME, f"result = {SECRET_VALUE!r}"),
        py("summary", f"result = inputs[{SECRET_NAME!r}].upper()", deps=[SECRET_NAME]),
        py("write", "import os\nopen(os.path.join(output_dir, 'report_mueller.txt'), 'w').write('x')\nresult = 1"),
        {"name": "read", "type": "python", "depends_on": ["write"],
         "params": {"files": ["write/*.txt"], "code": "result = open(input_files[0]).read()"}},
    ]}


async def _run(c, d=None):
    wf = (await c.submit_workflow(d or definition())).workflow_id
    assert (await finish(c, wf))[0] == "completed"
    return wf


async def _export(wf, profile="metadata", key=KEY):
    r = aioredis.from_url(REDIS_URL)
    try:
        return await export.export_run(r, wf, profile, key)
    finally:
        await r.aclose()


def _ids(doc, kind, prov_type):
    return sorted(i for i, a in (doc.get(kind) or {}).items()
                  if (a.get("prov:type") or {}).get("$") == prov_type)


def test_the_default_profile_carries_structure_not_content():
    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = await _run(c)
        return await _export(wf), await _export(wf, "full")
    meta, full = asyncio.run(go())
    text, full_text = export.dumps(meta).decode(), export.dumps(full).decode()
    for secret in (SECRET_NAME, SECRET_VALUE, "report_mueller", "Leifs-Air", "export-check"):
        assert secret not in text, secret                      # names, values, files, workers, the run's name
    assert SECRET_NAME in full_text and json.dumps(SECRET_VALUE)[1:-1] in full_text
    assert "hmac-sha256" in text and len(_ids(meta, "activity", "gz:Attempt")) == 4
    assert ".txt" in text                                      # the type survives, the name not


def test_content_identity_is_not_provenance_identity():
    """Two runs with the same values: under one key, one content entity per
    value and two result entities each; with a fresh key per export the
    digests differ (two exports cannot be linked)."""
    async def go():
        async with GleitzeitClient(API_URL) as c:
            a, b = await _run(c), await _run(c)
        return (await _export(a), await _export(b), await _export(a, key=None), await _export(a, key=None))
    a, b, fresh1, fresh2 = asyncio.run(go())
    assert set(_ids(a, "entity", "gz:Value")) == set(_ids(b, "entity", "gz:Value"))
    assert not set(_ids(a, "entity", "gz:Result")) & set(_ids(b, "entity", "gz:Result"))
    assert set(_ids(fresh1, "entity", "gz:Value")) != set(_ids(fresh2, "entity", "gz:Value"))


def test_the_same_run_gives_the_same_bytes_live_and_archived():
    async def go():
        from gleitzeit.core.archive import archive_now, get_archive
        async with GleitzeitClient(API_URL) as c:
            wf = await _run(c)
        first, second = await _export(wf), await _export(wf)
        r = aioredis.from_url(REDIS_URL)
        try:
            for _ in range(200):                                   # sealed (archiving needs it)
                if (await r.hget(f"{{shard:{__import__('gleitzeit.core.sharding', fromlist=['x']).default_sharding.get_shard(wf)}}}:workflow:state:{wf}".encode(), "evidence_state") or b"").decode() in ("anchored", "verified"):
                    break
                await asyncio.sleep(0.25)
            assert (await archive_now(r, get_archive(), [wf]))["archived"] == [wf]
        finally:
            await r.aclose()
        return first, second, await _export(wf)
    first, second, archived = asyncio.run(go())
    assert export.dumps(first) == export.dumps(second) == export.dumps(archived)


def test_a_replay_refers_to_the_results_it_reused():
    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = await _run(c)
            changed = definition()
            changed["tasks"][1]["params"]["code"] = f"result = inputs[{SECRET_NAME!r}].lower()"
            replay = await c.replay_workflow(wf, workflow=changed)
            assert (await finish(c, replay["workflow_id"]))[0] == "completed"
        return wf, await _export(wf, "full"), await _export(replay["workflow_id"], "full")
    wf, original, replay = asyncio.run(go())
    reused = [i for i, a in replay["entity"].items() if a.get("gz:reusedBy")]
    assert reused and all(i.startswith(f"run:{wf}.") for i in reused)
    assert set(reused) <= set(original["entity"])               # the original's result entities themselves
    assert any(a["prov:informant"] == f"run:{wf}" for a in replay["wasInformedBy"].values())


def test_each_attempt_is_its_own_activity_and_the_final_one_has_the_result():
    """A task that failed once and then completed (a constructed record): two
    attempt activities, the result only from the second; a run from before
    attempts were recorded: marked unknown, nothing inferred."""
    def manifest(attempts):
        return {"workflow_id": "workflow-x", "state": {"status": "completed"}, "graph": {},
                "definition": {"tasks": [{"id": "t1", "key": "flaky", "protocol": "python/v1",
                                          "params": {"code": "result = 1"}, "dependencies": []}]},
                "tasks": [{"task_id": "t1", "key": "flaky", "state": {"status": "completed", "result": 1},
                           "attempts": attempts}]}
    two = [{"attempt": 1, "status": "failed", "error": "[HTTP_ERROR] 503", "started_at": "2026-12-09T10:00:00"},
           {"attempt": 2, "status": "completed", "started_at": "2026-12-09T10:00:05"}]
    g, _ = asyncio.run(export.prov_graph(manifest(two), "metadata", KEY))
    doc = export.to_prov_json(g)
    attempts = _ids(doc, "activity", "gz:Attempt")
    assert [a.rsplit(".", 1)[1] for a in attempts] == ["attempt-1", "attempt-2"]
    assert _ids(doc, "entity", "gz:Result") == [attempts[1] + ".result"]
    assert doc["activity"][attempts[0]]["gz:error"] == "HTTP_ERROR"          # its kind - not the text
    g, _ = asyncio.run(export.prov_graph(manifest([]), "metadata", KEY))
    old = export.to_prov_json(g)
    [act] = _ids(old, "activity", "gz:Attempt")
    assert old["activity"][act]["gz:unknown"] == "attempts not recorded" and "used" not in old


def test_files_written_and_read_and_the_round_trip():
    prov_model = pytest.importorskip("prov.model")
    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = await _run(c)
        return await _export(wf, "full")
    doc = asyncio.run(go())
    files = _ids(doc, "entity", "gz:File")
    assert len(files) == 1 and doc["entity"][files[0]]["gz:name"] == "report_mueller.txt"
    used = [a["prov:entity"] for a in doc["used"].values()]
    assert files[0] in used                                     # the reading task used the file
    back = prov_model.ProvDocument.deserialize(content=export.dumps(doc).decode(), format="json")
    assert len(list(back.get_records())) == sum(len(v) for k, v in doc.items() if k != "prefix")


def test_the_api_the_client_and_the_command_line(tmp_path):
    import base64
    import httpx
    from click.testing import CliRunner
    from gleitzeit.cli.main import cli
    from gleitzeit.core.api_token import find_token

    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = await _run(c)
            same = [await c.export_run(wf, key=KEY) for _ in range(2)]
            fresh = [await c.export_run(wf) for _ in range(2)]
            full_n = await c.export_run(wf, format="prov-n", profile="full")
        return wf, same, fresh, full_n
    wf, same, fresh, full_n = asyncio.run(go())
    assert same[0] == same[1] and fresh[0] != fresh[1]          # one key: comparable; fresh keys: not
    assert full_n.decode().startswith("document") and SECRET_NAME in full_n.decode()

    token, _ = find_token()
    headers = {"X-API-Key": token}
    for fmt, media in (("prov-json", "application/json"), ("prov-n", "text/provenance-notation"),
                       ("prov-jsonld", "application/ld+json"), ("prov-o", "text/turtle")):
        r = httpx.get(f"{API_URL}/workflows/{wf}/export", params={"format": fmt}, headers=headers, timeout=60)
        assert r.status_code == 200 and r.headers["content-type"].startswith(media), (fmt, r.text[:200])
        assert SECRET_NAME not in r.text and "attachment" in r.headers["content-disposition"]
    assert httpx.get(f"{API_URL}/workflows/{wf}/export", params={"format": "pdf"}, headers=headers).status_code == 422
    assert httpx.get(f"{API_URL}/workflows/workflow-nope/export", headers=headers).status_code == 404
    short = base64.b64encode(b"short").decode()
    assert httpx.post(f"{API_URL}/workflows/{wf}/export", json={"key": short}, headers=headers).status_code == 422

    keyfile = tmp_path / "experiment.key"
    keyfile.write_bytes(KEY)
    out = tmp_path / "run.json"
    result = CliRunner().invoke(cli, ["export", wf, "--key-file", str(keyfile), "-o", str(out), "--api-url", API_URL])
    assert result.exit_code == 0, result.output
    assert out.read_bytes() == same[0]


def _validate_crate(zip_bytes, tmp_path, name):
    """roc-validator against Provenance Run Crate 0.6, required checks."""
    import io
    import subprocess
    import sys
    import zipfile
    from pathlib import Path
    folder = tmp_path / name
    zipfile.ZipFile(io.BytesIO(zip_bytes)).extractall(folder)
    tool = Path(sys.executable).parent / "rocrate-validator"
    if not tool.exists():
        pytest.skip("roc-validator is not installed (a test dependency)")
    report = tmp_path / f"{name}.json"
    subprocess.run([str(tool), "validate", "-p", "provenance-run-crate-0.6", "-l", "required", "-v", "--no-paging",
                    "-f", "json", "-o", str(report), str(folder)], capture_output=True, timeout=300)
    return folder, json.loads(report.read_text())


def test_a_run_as_a_provenance_run_crate(tmp_path):
    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = await _run(c)
            meta = await c.export_run(wf, format="ro-crate", key=KEY)
            full = await c.export_run(wf, format="ro-crate", profile="full",
                                      license="https://spdx.org/licenses/CC-BY-4.0")
        r = aioredis.from_url(REDIS_URL)
        try:
            from gleitzeit.core.crate import crate_bytes
            same = [await crate_bytes(r, wf, "metadata", KEY, published="2026-12-09T00:00:00+00:00")
                    for _ in range(2)]
        finally:
            await r.aclose()
        return meta, full, same
    meta, full, same = asyncio.run(go())
    assert same[0] == same[1]                                       # one run, key and date: the same bytes
    for name, data in (("metadata", meta), ("full", full)):
        folder, result = _validate_crate(data, tmp_path, name)
        assert result["passed"], [i["message"] for i in result["issues"]]
        expected = ["README.md", "provenance.json", "report.json", "report.md", "ro-crate-metadata.json", "workflow.json"]
        assert sorted(p.name for p in folder.iterdir()) == sorted(expected + (["files"] if name == "full" else []))
    meta_text = "".join((tmp_path / "metadata" / f).read_text() for f in os.listdir(tmp_path / "metadata"))
    for secret in (SECRET_NAME, SECRET_VALUE, "report_mueller", "Leifs-Air", "export-check"):
        assert secret not in meta_text, secret                     # nowhere in the crate - report included
    crate = json.loads((tmp_path / "full" / "ro-crate-metadata.json").read_text())
    root = next(e for e in crate["@graph"] if e["@id"] == "./")
    assert root["license"] == {"@id": "https://spdx.org/licenses/CC-BY-4.0"}
    assert {"@id": "https://w3id.org/ro/wfrun/provenance/0.6"} in root["conformsTo"]
    # full: the file the run wrote is in the crate - the attempt that read it names it
    [written] = list((tmp_path / "full" / "files").rglob("report_mueller.txt"))
    path = str(written.relative_to(tmp_path / "full"))
    entities = {e["@id"]: e for e in crate["@graph"]}
    assert entities[path]["@type"] == "File" and {"@id": path} in [
        e.get("object") for e in crate["@graph"] if e.get("@type") == "CreateAction"]
