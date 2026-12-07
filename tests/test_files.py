"""The files of a run (core/files.py): what Python, shell and HTTP tasks write
into their output folder is stored by its hash, recorded with the task, listed
for the run, readable by hash, in the report - and carried along by a replay."""

import asyncio
import hashlib

import pytest

from gleitzeit.core import files as run_files
from gleitzeit.core.archive import FileSystemStore


# ---------------------------------------------------------------- storing

@pytest.fixture
def store(tmp_path, monkeypatch):
    s = FileSystemStore(str(tmp_path / "store"))
    monkeypatch.setattr(run_files, "_store", s)
    return s


def test_an_address_is_a_sha256():
    digest = "sha256:" + "ab" * 32
    assert run_files.object_key(digest) == f"files/sha256/ab/{'ab' * 31}"
    for bad in ("sha256:xyz", "md5:" + "a" * 32, "../etc", "sha256:" + "A" * 64):
        with pytest.raises(ValueError):
            run_files.object_key(bad)


def test_types_by_name():
    assert run_files.mime_of("a.pdf") == "application/pdf"
    assert run_files.mime_of("scan.png") == "image/png"
    assert run_files.mime_of("notes.md") in ("text/markdown", "text/plain")
    assert run_files.mime_of("blob.unknownext") == "application/octet-stream"


async def test_collect_stores_each_file_once_by_its_content(tmp_path, store):
    out = tmp_path / "out"
    (out / "sub").mkdir(parents=True)
    (out / "a.txt").write_text("same")
    (out / "sub" / "b.txt").write_text("same")                      # the same content twice
    (out / "c.json").write_text('{"x": 1}')
    records = await run_files.collect(str(out))
    assert [r["name"] for r in records] == ["a.txt", "c.json", "sub/b.txt"]
    digest = "sha256:" + hashlib.sha256(b"same").hexdigest()
    assert records[0]["sha256"] == records[2]["sha256"] == digest and records[0]["stored"] is True
    assert await run_files.read(digest) == b"same"
    assert len(await store.list("files/")) == 2                     # stored once


async def test_a_file_too_large_is_recorded_not_stored(tmp_path, store, monkeypatch):
    monkeypatch.setattr(run_files, "MAX_FILE_BYTES", 10)
    out = tmp_path / "out"
    out.mkdir()
    (out / "big.bin").write_bytes(b"x" * 11)
    (record,) = await run_files.collect(str(out))
    assert record["stored"] is False and record["sha256"] is None and "larger than" in record["reason"]


async def test_no_folder_no_files(tmp_path, store):
    assert await run_files.collect(str(tmp_path / "missing")) == []


def test_save_as_stays_inside_the_output_folder():
    from gleitzeit.handlers.http import save_as_name
    from gleitzeit.core.errors import GleitzeitError
    assert save_as_name("papers/PMC1.xml") == "papers/PMC1.xml"
    for bad in ("../x", "/etc/passwd", "", "a/../../b"):
        with pytest.raises(GleitzeitError):
            save_as_name(bad)


def test_python_code_sees_its_output_folder(monkeypatch, tmp_path):
    from gleitzeit.handlers.python_runner import run_user_code
    monkeypatch.setenv("GLEITZEIT_OUTPUT_DIR", str(tmp_path))
    assert run_user_code("result = output_dir", {})["result"] == str(tmp_path)
    monkeypatch.delenv("GLEITZEIT_OUTPUT_DIR")
    assert run_user_code("result = output_dir", {})["result"] is None


# ---------------------------------------------------------------- end to end

WRITE = ("import os, json\n"
         "open(os.path.join(output_dir, 'notes.txt'), 'w').write('hello')\n"
         "os.makedirs(os.path.join(output_dir, 'data'), exist_ok=True)\n"
         "json.dump({'a': 1}, open(os.path.join(output_dir, 'data', 'a.json'), 'w'))\n"
         "result = 'ok'")


def a_run(extra=()):
    from conftest import API_URL
    return {"name": "files", "tasks": [
        {"name": "write", "type": "python", "params": {"code": WRITE}},
        {"name": "shell", "type": "shell", "params": {"command": "sh", "args": [
            "-c", 'printf "id,n\\n1,2\\n" > "$GLEITZEIT_OUTPUT_DIR/table.csv"']}},
        {"name": "download", "type": "http", "params": {"url": f"{API_URL}/health/", "save_as": "health.json"}},
        *extra]}


async def _files(c, wf):
    return {(f["task"], f["name"]): f for f in (await c._request("GET", f"/workflows/{wf}/files"))["files"]}


@pytest.mark.api
async def test_python_shell_and_http_tasks_produce_files():
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    from test_e2e import finish
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow(a_run())).workflow_id
        status, tasks = await finish(c, wf)
        assert status == "completed"
        files = await _files(c, wf)
        assert set(files) == {("write", "notes.txt"), ("write", "data/a.json"), ("shell", "table.csv"),
                              ("download", "health.json")}
        assert tasks["download"]["result"]["file"] == "health.json"               # the result says what was saved
        note = files[("write", "notes.txt")]
        assert note["sha256"] == "sha256:" + hashlib.sha256(b"hello").hexdigest() and note["mime"] == "text/plain"
        import aiohttp
        from gleitzeit.core.api_token import load_token
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{API_URL}/files/{note['sha256']}", params={"name": "notes.txt"},
                                   headers={"X-API-Key": load_token()}) as response:
                assert response.status == 200 and await response.read() == b"hello"
        report = await c.get_workflow_report(wf)
        assert {(f["task"], f["name"]) for f in report["files"]} == set(files)


@pytest.mark.api
async def test_a_failed_task_keeps_no_files():
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    from test_e2e import finish
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "files-failed", "tasks": [
            {"name": "half", "type": "python", "params": {"code":
                "import os\nopen(os.path.join(output_dir, 'partial.txt'), 'w').write('x')\nraise ValueError('no')"}}]})).workflow_id
        status, _ = await finish(c, wf)
        assert status == "failed" and await _files(c, wf) == {}


@pytest.mark.api
async def test_a_replay_that_reuses_a_task_keeps_its_files():
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    from test_e2e import finish
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow(a_run([{"name": "last", "type": "python", "depends_on": ["write"],
                                              "params": {"code": "result = 1"}}]))).workflow_id
        assert (await finish(c, wf))[0] == "completed"
        replay = await c.replay_workflow(wf, from_task="last")
        assert "write" in replay["reused"]
        for _ in range(80):
            if (await c.get_workflow_status(replay["workflow_id"])).status == "completed":
                break
            await asyncio.sleep(0.25)
        same = lambda files: {key: (f["sha256"], f["size"]) for key, f in files.items()}   # noqa: E731
        assert same(await _files(c, replay["workflow_id"])) == same(await _files(c, wf))


# ---------------------------------------------------------------- one place

def test_files_go_to_the_archive_path_also_when_archiving_is_off(tmp_path, monkeypatch):
    from gleitzeit.core import archive
    monkeypatch.setattr(run_files, "_store", None)
    monkeypatch.setattr(archive, "archive_settings",
                        lambda config=None: {"enabled": False, "backend": "filesystem", "path": str(tmp_path / "a")})
    monkeypatch.setattr(run_files, "archive_settings", archive.archive_settings)
    s = run_files.store()
    assert isinstance(s, FileSystemStore) and s.root == tmp_path / "a"


def test_a_worker_on_another_machine_with_a_local_folder_is_warned(tmp_path):
    local = FileSystemStore(str(tmp_path))
    assert run_files.not_shared_warning(["localhost"], local) is None
    assert run_files.not_shared_warning(["127.0.0.1", "::1"], local) is None
    assert run_files.not_shared_warning(["/var/run/redis.sock"], local) is None
    warning = run_files.not_shared_warning(["redis.lab.internal"], local)
    assert "redis.lab.internal" in warning and "S3" in warning


def test_a_worker_on_another_machine_with_s3_is_fine():
    class S3Like:            # anything but a local folder
        pass
    assert run_files.not_shared_warning(["redis.lab.internal"], S3Like()) is None


@pytest.mark.api
async def test_the_files_of_the_newest_runs():
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    from test_e2e import finish
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow(a_run())).workflow_id
        assert (await finish(c, wf))[0] == "completed"
        listed = (await c._request("GET", "/files?limit=1000"))["files"]
        mine = {(f["task"], f["name"]) for f in listed if f["workflow_id"] == wf}
        assert mine == set(await _files(c, wf))
        f = next(f for f in listed if f["workflow_id"] == wf)
        assert f["workflow_name"] == "files" and "test" in f["labels"] and f["sha256"].startswith("sha256:")
        hidden = (await c._request("GET", "/files?limit=1000&exclude_label=test"))["files"]
        assert not any(f["workflow_id"] == wf for f in hidden)
