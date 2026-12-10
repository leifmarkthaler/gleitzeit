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


# ---------------------------------------------------------------- served to a browser

async def test_a_run_file_opened_in_the_browser_runs_no_script(store):
    """A run's file is content from outside (a fetched page, a model's
    report.html, an SVG): served in a sandbox - an opaque origin, no scripts,
    no requests - so it cannot act as the logged-in UI (audit 0.5.6, S1)."""
    from gleitzeit.api.routes.files import file_content
    page = b"<script>fetch('/api/workflows/x/replay', {method: 'POST'})</script>"
    digest = "sha256:" + hashlib.sha256(page).hexdigest()
    await store.put(run_files.object_key(digest), page)
    for name in ("page.html", "chart.svg", "feed.xml", "page.xhtml", "notes.txt", "data.json", "no-name", ""):
        response = await file_content(digest, name=name)
        csp = response.headers.get("content-security-policy", "")
        assert csp.startswith("sandbox;") and "default-src 'none'" in csp, (name, csp)
        assert "allow-scripts" not in csp and "script-src" not in csp
        assert response.headers["x-content-type-options"] == "nosniff"
    pdf = await file_content(digest, name="paper.pdf")              # the PDF viewer does not run sandboxed
    assert "content-security-policy" not in pdf.headers


async def test_the_ui_passes_the_sandbox_on(monkeypatch):
    """The UI serves run files through itself (same origin as its pages): it
    must keep the API's sandbox header, not drop it."""
    import httpx
    import gleitzeit.ui.api.app as ui_app
    sent = httpx.Response(200, content=b"<svg/>", headers={
        "content-type": "image/svg+xml", "content-security-policy": "sandbox; default-src 'none'",
        "content-disposition": 'inline; filename="a.svg"', "x-content-type-options": "nosniff"})

    async def get(url, params=None):
        return sent
    monkeypatch.setattr(ui_app.client, "get", get)
    response = await ui_app.file_raw("sha256:" + "ab" * 32, name="a.svg")
    assert response.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert response.headers["x-content-type-options"] == "nosniff"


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


# ---------------------------------------------------------------- files as inputs

def test_input_specs():
    assert run_files.parse_spec("fetch") == ("fetch", "*")
    assert run_files.parse_spec("fetch/papers/*.xml") == ("fetch", "papers/*.xml")
    assert run_files.spec_problems(["fetch/*.pdf", "render"]) == []
    assert run_files.spec_problems("fetch") == []
    for bad in (["fetch/../x"], [""], [3], {"a": 1}, ["/abs"]):
        assert run_files.spec_problems(bad), bad


def test_files_in_the_python_api():
    import gleitzeit as gz
    from gleitzeit.builder import _files, Ref
    specs, deps = _files([Ref("fetch"), Ref("fetch")["*.pdf"], "render/out/*.png"], "t()")
    assert specs == ["fetch", "fetch/*.pdf", "render/out/*.png"] and set(deps) == {"fetch", "render"}
    with pytest.raises(gz.DefinitionError):
        _files([3], "t()")


WRITE3 = "import os\nfor n in ('a.txt','b.txt','c.csv'):\n    open(os.path.join(output_dir, n), 'w').write(n.upper())\nresult = 'w'"


def reading_run():
    return {"name": "files-in", "tasks": [
        {"name": "write", "type": "python", "params": {"code": WRITE3}},
        {"name": "read_py", "type": "python", "depends_on": ["write"], "params": {
            "files": ["write/*.txt"],
            "code": "import os\nresult = [[os.path.relpath(p, input_dir), open(p).read()] for p in input_files]"}},
        {"name": "read_sh", "type": "shell", "depends_on": ["write"], "params": {
            "files": "write", "command": "sh",
            "args": ["-c", 'cd "$GLEITZEIT_INPUT_DIR" && find . -type f | sort | tr "\\n" " "']}},
        {"name": "items", "type": "python", "params": {"code": "result = ['x', 'y']"}},
        {"name": "per_item", "depends_on": ["items"], "map": "${items}", "tasks": [
            {"name": "make", "type": "python", "params": {"inputs": {"item": "${item}"}, "code":
                "import os\nopen(os.path.join(output_dir, 'item.txt'), 'w').write(inputs['item'])\nresult = 1"}},
            {"name": "use", "type": "python", "depends_on": ["make"], "params": {
                "files": ["make/*.txt"], "code": "result = [open(p).read() for p in input_files]"}}]},
        {"name": "after_map", "type": "python", "depends_on": ["per_item"], "params": {
            "files": ["make"], "code": "import os\nresult = sorted(os.path.relpath(p, input_dir) for p in input_files)"}},
    ]}


async def _results(c, wf):
    out = {}
    for t in await c.get_workflow_tasks(wf):
        out[t["name"]] = (t["status"], await c.get_task_result(t["task_id"], wf) if t["status"] == "completed" else None)
    return out


@pytest.mark.api
async def test_tasks_read_files_of_tasks_before_them():
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    from test_e2e import finish
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow(reading_run())).workflow_id
        status, _ = await finish(c, wf)
        r = await _results(c, wf)
        files = await c._request("GET", f"/workflows/{wf}/files")
    assert status == "completed"
    assert r["read_py"][1] == [["write/a.txt", "A.TXT"], ["write/b.txt", "B.TXT"]]          # by pattern
    assert r["read_sh"][1]["stdout"].split() == ["./write/a.txt", "./write/b.txt", "./write/c.csv"]
    assert r["use[0]"][1] == ["x"] and r["use[1]"][1] == ["y"]          # in a map item: that item's file
    assert r["after_map"][1] == ["make[0]/item.txt", "make[1]/item.txt"]                  # after it: every item's
    read_by = {(f["task"], f["name"]): f["read_by"] for f in files["files"]}
    assert set(read_by[("write", "a.txt")]) == {"read_py", "read_sh"} and read_by[("write", "c.csv")] == ["read_sh"]
    assert set(read_by[("make[0]", "item.txt")]) == {"use[0]", "after_map"}


@pytest.mark.api
async def test_a_pattern_without_a_file_fails_the_task_at_once():
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    from test_e2e import finish
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "files-missing", "tasks": [
            {"name": "write", "type": "python", "params": {"code": WRITE3}},
            {"name": "read", "type": "python", "depends_on": ["write"], "retry": {"max_attempts": 3},
             "params": {"files": ["write/*.pdf"], "code": "result = 1"}}]})).workflow_id
        status, tasks = await finish(c, wf)
        task = await c._request("GET", f"/tasks/{tasks['read']['task_id']}")
    state = task.get("state") or task
    assert status == "failed" and "no stored file matching '*.pdf'" in str(state.get("error"))
    assert int(state.get("retry_count") or 0) == 0                     # not retried: it would not change


@pytest.mark.api
async def test_files_of_a_task_not_upstream_are_refused():
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    async with GleitzeitClient(API_URL) as c:
        r = await c._request("POST", "/workflows/validate", json_data={"workflow": {"name": "x", "tasks": [
            {"name": "write", "type": "python", "params": {"code": WRITE3}},
            {"name": "read", "type": "python", "params": {"files": ["write"], "code": "result = 1"}},
            {"name": "typo", "type": "python", "depends_on": ["write"], "params": {"files": ["wirte/*"], "code": "result = 1"}},
            {"name": "bad", "type": "python", "depends_on": ["write"], "params": {"files": ["write/../x"], "code": "result = 1"}},
            {"name": "http", "type": "http", "method": "http/post", "depends_on": ["write"],
             "params": {"url": "http://x", "body_file": "write/a.txt", "json": {"a": 1}}},
            {"name": "http_ok", "type": "http", "method": "http/post", "depends_on": ["write"],
             "params": {"url": "http://x", "files": ["write"], "data": {"k": "v"}}}]}})
    errors = " | ".join(r["errors"])
    assert not r["valid"]
    assert "read: reads files of 'write' but does not depend on it" in errors
    assert "'wirte' is no task before this one" in errors and "not a path" in errors
    assert "body_file is the whole body - not together with json" in errors
    assert "Task http_ok" not in errors


def _replayed(seed_text, comment=""):
    seed = f"import os\n{comment}\nopen(os.path.join(output_dir, 's.txt'), 'w').write({seed_text!r})\nresult = 1"
    return {"name": "files-replay", "tasks": [
        {"name": "seed", "type": "python", "params": {"code": seed}},
        {"name": "items", "type": "python", "params": {"code": "result = [1, 2]"}},
        {"name": "per_item", "depends_on": ["items", "seed"], "map": "${items}", "tasks": [
            {"name": "use", "type": "python", "params": {"files": ["seed"], "inputs": {"i": "${item}"},
             "code": "result = open(input_files[0]).read() + str(inputs['i'])"}}]}]}


@pytest.mark.api
async def test_a_replay_reuses_a_map_item_only_if_it_reads_the_same_files():
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    from test_e2e import finish

    async def items(c, wf):
        assert (await finish(c, wf))[0] == "completed"
        out = {}
        for t in await c.get_workflow_tasks(wf):
            if t["name"].startswith("use["):
                state = await c._request("GET", f"/tasks/{t['task_id']}")
                out[t["name"]] = (await c.get_task_result(t["task_id"], wf),
                                  bool((state.get("state") or state).get("reused_from")))
        return out

    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow(_replayed("A"))).workflow_id
        assert await items(c, wf) == {"use[0]": ("A1", False), "use[1]": ("A2", False)}
        same = await c.replay_workflow(wf, workflow=_replayed("A", "# other code, same file"))
        assert await items(c, same["workflow_id"]) == {"use[0]": ("A1", True), "use[1]": ("A2", True)}
        other = await c.replay_workflow(wf, workflow=_replayed("B"))
        assert await items(c, other["workflow_id"]) == {"use[0]": ("B1", False), "use[1]": ("B2", False)}


# ---------------------------------------------------------------- images for models

IMG = [{"name": "scan/page.png", "mime": "image/png", "base64": "iVBORw0KGgo="}]


def test_ollama_sends_the_images_with_the_prompt_or_the_last_user_message():
    from test_ollama_embed import run as ollama_run
    from unittest.mock import AsyncMock, Mock, patch
    from gleitzeit.core.models import Task
    from gleitzeit.handlers.ollama import OllamaHandler
    import asyncio as aio

    def sent(method, params):
        response = AsyncMock(status=200)
        response.json = AsyncMock(return_value={"response": "ok", "message": {"role": "assistant", "content": "ok"},
                                                "done": True, "model": "m"})
        post_cm = AsyncMock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=None))
        tags = AsyncMock(status=200, json=AsyncMock(return_value={"models": []}))
        get_cm = AsyncMock(__aenter__=AsyncMock(return_value=tags), __aexit__=AsyncMock(return_value=None))
        session = AsyncMock(post=Mock(return_value=post_cm), get=Mock(return_value=get_cm))
        session_cm = AsyncMock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=None))
        task = Task(id="t1", workflow_id="w1", name="look", protocol="ollama/v1", method=method,
                    params={"model": "m", "_images": IMG, **params})
        with patch("aiohttp.ClientSession", return_value=session_cm):
            aio.run(OllamaHandler({"base_url": "http://o:11434"}).execute(task))
        # the model call - not the provenance lookup (/api/show) that follows it
        return next(c for c in session.post.call_args_list
                    if str(c.args[0]).endswith(("/api/generate", "/api/chat"))).kwargs["json"]

    assert sent("ollama/generate", {"prompt": "What is it?"})["images"] == ["iVBORw0KGgo="]
    body = sent("ollama/chat", {"messages": [{"role": "system", "content": "Brief."},
                                             {"role": "user", "content": "What is it?"}]})
    assert body["messages"][0] == {"role": "system", "content": "Brief."}
    assert body["messages"][1] == {"role": "user", "content": "What is it?", "images": ["iVBORw0KGgo="]}


@pytest.mark.asyncio
async def test_openai_sends_the_images_as_image_url_parts(monkeypatch):
    from test_openai_handler import ENDPOINTS, call, task
    from gleitzeit.handlers.openai_compatible import OpenAICompatibleHandler
    monkeypatch.setenv("TEST_GEMINI_KEY", "k")
    reply = {"choices": [{"message": {"role": "assistant", "content": "a page"}}]}
    result, _, kwargs = await call(OpenAICompatibleHandler(ENDPOINTS), task(prompt="What is it?", _images=IMG), reply=reply)
    assert result.result["response"] == "a page"
    assert kwargs["json"]["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "What is it?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}]}]


async def test_only_images_are_shown_to_a_model(store):
    data = b"\x89PNG\r\n\x1a\nfake"
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    await store.put(run_files.object_key(digest), data)
    (image,) = await run_files.load_images([{"task": "scan", "name": "p.png", "sha256": digest, "size": len(data)}])
    assert image["mime"] == "image/png" and image["name"] == "scan/p.png"
    with pytest.raises(ValueError, match="not an image"):
        await run_files.load_images([{"task": "n", "name": "n.txt", "sha256": digest, "size": 4}])


def test_images_in_the_python_api():
    import gleitzeit as gz

    @gz.workflow
    def look():
        page = gz.shell("true", name="scan")
        gz.ollama("What is it?", "m", images=[page["*.png"]], name="a")
        return gz.openai("What is it?", "m", images=page, name="b")

    tasks = {t["name"]: t for t in look.to_dict()["tasks"]}
    assert tasks["a"]["params"]["images"] == ["scan/*.png"] and "scan" in tasks["a"]["depends_on"]
    assert tasks["b"]["params"]["images"] == ["scan"] and "scan" in tasks["b"]["depends_on"]


@pytest.mark.api
async def test_images_are_checked_like_files():
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    async with GleitzeitClient(API_URL) as c:
        r = await c._request("POST", "/workflows/validate", json_data={"workflow": {"name": "x", "tasks": [
            {"name": "scan", "type": "python", "params": {"code": "result = 1"}},
            {"name": "look", "type": "ollama", "params": {"model": "m", "prompt": "?", "images": ["scan"]}},
            {"name": "py", "type": "python", "depends_on": ["scan"], "params": {"images": ["scan"], "code": "result = 1"}},
            {"name": "ok", "type": "openai", "depends_on": ["scan"], "params": {"model": "m", "prompt": "?", "images": ["scan/*.png"]}}]}})
    errors = " | ".join(r["errors"])
    assert "look: reads files of 'scan' but does not depend on it" in errors
    assert "Task py" in errors                                     # Python tasks read files, not images
    assert "Task ok" not in errors


# ---------------------------------------------------------------- HTTP uploads

@pytest.fixture
async def echo_server():
    """A local service that says what it received: the body's type and hash,
    or a form's fields and files."""
    from aiohttp import web

    async def echo(request):
        if request.content_type.startswith("multipart/"):
            fields, files = {}, []
            async for part in (await request.multipart()):
                data = await part.read()
                if part.filename:
                    files.append({"field": part.name, "filename": part.filename,
                                  "type": part.headers.get("Content-Type"),
                                  "sha256": "sha256:" + hashlib.sha256(data).hexdigest()})
                else:
                    fields[part.name] = data.decode()
            return web.json_response({"form": fields, "files": files})
        body = await request.read()
        return web.json_response({"type": request.content_type, "size": len(body),
                                  "sha256": "sha256:" + hashlib.sha256(body).hexdigest()})

    app = web.Application()
    app.router.add_route("*", "/echo", echo)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}/echo"
    await runner.cleanup()


@pytest.mark.api
async def test_http_tasks_upload_files_of_the_run(echo_server):
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    from test_e2e import finish
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "files-upload", "tasks": [
            {"name": "write", "type": "python", "params": {"code": WRITE3}},
            {"name": "put", "type": "http", "method": "http/put", "depends_on": ["write"],
             "params": {"url": echo_server, "body_file": "write/c.csv"}},
            {"name": "form", "type": "http", "method": "http/post", "depends_on": ["write"],
             "params": {"url": echo_server, "files": ["write/*.txt"], "file_field": "doc",
                        "data": {"run": "${workflow.id}", "n": 2}}},
            {"name": "two", "type": "http", "method": "http/put", "depends_on": ["write"], "optional": True,
             "params": {"url": echo_server, "body_file": "write/*.txt"}}]})).workflow_id
        status, tasks = await finish(c, wf)
        assert status == "completed_with_failures"                     # only "two" failed
        r = await _results(c, wf)
        files = {(f["task"], f["name"]): f for f in (await c._request("GET", f"/workflows/{wf}/files"))["files"]}
        two = await c._request("GET", f"/tasks/{tasks['two']['task_id']}")
    put = r["put"][1]["data"] if "data" in (r["put"][1] or {}) else r["put"][1]
    assert put["type"] == "text/csv" and put["sha256"] == files[("write", "c.csv")]["sha256"]
    form = r["form"][1]["data"] if "data" in (r["form"][1] or {}) else r["form"][1]
    assert form["form"] == {"run": wf, "n": "2"}
    assert [(f["field"], f["filename"], f["sha256"]) for f in form["files"]] == [
        ("doc", "a.txt", files[("write", "a.txt")]["sha256"]), ("doc", "b.txt", files[("write", "b.txt")]["sha256"])]
    assert set(files[("write", "a.txt")]["read_by"]) == {"form"}
    assert "matches 2 files - name one" in str((two.get("state") or two).get("error"))   # one body, not two



def test_uploads_in_the_python_api():
    import gleitzeit as gz

    @gz.workflow
    def send():
        page = gz.shell("true", name="render")
        gz.http("http://x/put", "put", body_file=page["letter.pdf"], name="put")
        return gz.http("http://x/post", "post", files=[page], data={"k": "v"}, file_field="doc", name="post")

    tasks = {t["name"]: t for t in send.to_dict()["tasks"]}
    assert tasks["put"]["params"]["body_file"] == "render/letter.pdf" and "render" in tasks["put"]["depends_on"]
    assert tasks["post"]["params"]["files"] == ["render"] and tasks["post"]["params"]["file_field"] == "doc"
    assert "render" in tasks["post"]["depends_on"]


def test_the_image_classification_example_is_a_valid_workflow():
    """examples/image_classification.py builds a workflow the server accepts."""
    import asyncio as aio
    import importlib.util
    import os
    from gleitzeit.api.routes.workflows import _check_workflow
    path = os.path.join(os.path.dirname(__file__), "..", "examples", "image_classification.py")
    spec = importlib.util.spec_from_file_location("example_15", path)
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    definition = example.image_classification.to_dict(example.PHOTOS[:2])
    _, errors, _ = aio.run(_check_workflow(definition))
    assert not errors, errors
    body = next(t for t in definition["tasks"] if t.get("map"))["tasks"]
    classify = next(t for t in body if t["name"] == "classify")
    assert classify["params"]["images"] == ["download"] and classify["params"]["extract"] == "json"


def test_files_of_a_body_task_after_its_map_in_the_python_api():
    """files=["make/*.txt"] after a map whose body has a task `make`: the task
    depends on the map (the builder refused it as a use of a body task)."""
    import gleitzeit as gz

    @gz.task
    def make(x):
        return x

    @gz.task
    def use(x):
        return x

    @gz.task
    def after():
        return len(input_files)

    def body(item):
        return use(make(item, name="make"), name="use")

    @gz.workflow
    def wf(items):
        gz.map(body, items, name="per_item")
        return after(files=["make/*.txt"], name="after")

    tasks = {t["name"]: t for t in wf.to_dict(["a", "b"])["tasks"]}
    assert tasks["after"]["depends_on"] == ["per_item"] and tasks["after"]["params"]["files"] == ["make/*.txt"]

    @gz.workflow
    def wrong(items):
        made = gz.map(body, items, name="per_item")
        return after(depends_on=["make"], name="after")            # not through files= - still refused
    with pytest.raises(gz.DefinitionError, match="inside a map"):
        wrong.to_dict(["a"])


async def test_a_pattern_without_a_match_says_which_files_there_are(tmp_path, store, monkeypatch):
    from gleitzeit.core import run_graph

    class Graph:
        tasks = [{"id": "s", "key": "sources"}, {"id": "me", "key": "me", "dependencies": ["s"]}]

    class Redis:
        def pipeline(self, transaction=False):
            class Pipe:
                def hget(self, *a):
                    pass

                async def execute(self):
                    return [json.dumps([{"name": "sources/pub-1.json", "stored": True, "sha256": "sha256:" + "0" * 64}])]
            return Pipe()

    import json
    async def load(redis, wf):
        return Graph()
    monkeypatch.setattr(run_graph, "load", load)
    with pytest.raises(ValueError, match="it has: sources/pub-1.json"):
        await run_files.resolve_inputs(Redis(), "wf", "me", ["sources/pub-1.json"])


@pytest.mark.api
async def test_a_replay_that_reuses_a_whole_map_reads_its_items_files_from_the_original():
    """The replay takes the map's result over - its items are not in the
    replay; a step after it that reads their files gets the original's."""
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    from test_e2e import finish

    def definition(after_code):
        run = reading_run()
        run["tasks"] = [t for t in run["tasks"] if t["name"] in ("items", "per_item")] + [
            {"name": "after_map", "type": "python", "depends_on": ["per_item"],
             "params": {"files": ["make"], "code": after_code}}]
        return run

    first = "import os\nresult = sorted(os.path.relpath(p, input_dir) for p in input_files)"
    changed = "import os\nresult = ['changed'] + sorted(os.path.relpath(p, input_dir) for p in input_files)"
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow(definition(first))).workflow_id
        assert (await finish(c, wf))[0] == "completed"
        replay = await c.replay_workflow(wf, workflow=definition(changed))
        assert "per_item" in replay["reused"] and "after_map" in replay["rerun"]
        status, tasks = await finish(c, replay["workflow_id"])
        assert status == "completed", tasks["after_map"]
        result = await c.get_task_result(tasks["after_map"]["task_id"], replay["workflow_id"])
    assert result == ["changed", "make[0]/item.txt", "make[1]/item.txt"]


@pytest.mark.api
async def test_a_replay_that_reuses_a_single_task_map_reads_its_items_files_by_the_maps_name():
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    from test_e2e import finish

    def definition(after_code):
        return {"name": "files-map-reuse", "tasks": [
            {"name": "items", "type": "python", "params": {"code": "result = ['x', 'y']"}},
            {"name": "made", "type": "python", "depends_on": ["items"], "map": "${items}", "params": {
                "inputs": {"item": "${item}"},
                "code": "import os\nopen(os.path.join(output_dir, 'item.txt'), 'w').write(inputs['item'])\nresult = 1"}},
            {"name": "after", "type": "python", "depends_on": ["made"],
             "params": {"files": ["made/*.txt"], "code": after_code}}]}

    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow(definition("result = sorted(open(p).read() for p in input_files)"))).workflow_id
        assert (await finish(c, wf))[0] == "completed"
        replay = await c.replay_workflow(wf, workflow=definition(
            "result = ['again'] + sorted(open(p).read() for p in input_files)"))
        assert "made" in replay["reused"]
        status, tasks = await finish(c, replay["workflow_id"])
        assert status == "completed", tasks["after"]
        assert await c.get_task_result(tasks["after"]["task_id"], replay["workflow_id"]) == ["again", "x", "y"]
        # a replay of the replay: the map is reused there too - its files come from the first run
        again = await c.replay_workflow(replay["workflow_id"], workflow=definition(
            "result = ['third'] + sorted(open(p).read() for p in input_files)"))
        status, tasks = await finish(c, again["workflow_id"])
        assert status == "completed", tasks["after"]
        assert await c.get_task_result(tasks["after"]["task_id"], again["workflow_id"]) == ["third", "x", "y"]


@pytest.mark.api
async def test_files_of_a_map_without_items_are_none_not_an_error():
    from conftest import API_URL
    from gleitzeit.client import GleitzeitClient
    from test_e2e import finish
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "files-empty-map", "tasks": [
            {"name": "items", "type": "python", "params": {"code": "result = []"}},
            {"name": "made", "type": "python", "depends_on": ["items"], "map": "${items}", "params": {
                "code": "import os\nopen(os.path.join(output_dir, 'x.txt'), 'w').write('x')\nresult = 1"}},
            {"name": "after", "type": "python", "depends_on": ["made"],
             "params": {"files": ["made/*.txt"], "code": "result = len(input_files)"}}]})).workflow_id
        status, tasks = await finish(c, wf)
    assert status == "completed" and tasks["after"]["result"] == 0


def test_a_map_body_depending_on_a_task_outside_is_not_changed_by_reloading():
    """grounded in the body reads sources/<id>.json - a dependency on the outer
    task `sources`, stored by its id, new with each load. The replay planner
    took the map for changed every time (its items all ran again)."""
    import asyncio as aio
    from gleitzeit.api.routes.workflows import _check_workflow
    from gleitzeit.core import replay
    definition = {"name": "x", "tasks": [
        {"name": "sources", "type": "python", "params": {"code": "result = [{'id': 'a'}]"}},
        {"name": "each", "depends_on": ["sources"], "map": "${sources}", "tasks": [
            {"name": "use", "type": "python", "depends_on": ["sources"],
             "params": {"files": ["sources/${item.id}.json"], "code": "result = 1"}}]}]}
    first, errors, _ = aio.run(_check_workflow(definition))
    assert not errors, errors
    again, errors, _ = aio.run(_check_workflow(replay.submittable(first)))
    assert not errors, errors
    p = replay.plan(first, again, {"sources", "each"}, None)
    assert p["changed"] == [] and set(p["rerun"]) == {"sources", "each"}       # a plain replay: all, not "changed"
    p = replay.plan(first, again, {"sources", "each"}, "each")
    assert p["changed"] == [] and p["rerun"] == ["each"]


def test_the_literature_search_example_is_a_valid_workflow():
    """examples/literature_search.py builds a workflow the server accepts - for each kind of model."""
    import asyncio as aio
    import importlib.util
    import os
    from gleitzeit.api.routes.workflows import _check_workflow
    path = os.path.join(os.path.dirname(__file__), "..", "examples", "literature_search.py")
    spec = importlib.util.spec_from_file_location("example_16", path)
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    for model in ("ollama:qwen3.5:4b", "claude-cli:haiku", "openai:gemini-3.5-flash"):
        _, errors, _ = aio.run(_check_workflow(example.literature_search.to_dict(example.TOPIC, model, 5, 4)))
        assert not errors, (model, errors)
    # candidates: duplicates merged by DOI or title, a published DOI before an arXiv one
    state = {"steps": [
        {"tool": "openalex_search", "input": "q", "result": {"candidates": [{"title": "PROV-AGENT: Unified", "doi": "10.1/pub"}]}},
        {"tool": "arxiv_search", "input": "q", "result": {"candidates": [{"title": "PROV-AGENT: unified", "doi": "10.48550/arxiv.1"}]}},
        {"tool": "done", "input": "ok"}]}
    (c,) = example.candidates.fn(state)
    assert c["id"] == "c01" and c["doi"] == "10.1/pub" and c["found_by"] == ["arxiv_search", "openalex_search"]
    # picks only from the candidates: an unknown id is rejected, not added
    selection = example.chosen.fn([c], {"picks": [{"id": "c01", "why": "a"}, {"id": "c07", "why": "b"}]}, 3)
    assert [p["id"] for p in selection["picks"]] == ["c01"] and selection["rejected"][0]["reason"] == "not a candidate"
    assert set(c["versions"]) == {"10.1/pub", "10.48550/arxiv.1"} and selection["wanted"] == 1 and selection["missing"] == 0
    assert example.distinct_so_far.fn({"steps": [{"tool": "x", "result": {"candidates": [
        {"doi": "10.1/A", "title": "a"}, {"doi": "10.1/a", "title": "a"}, {"title": "B b"}]}}]}) == 2
    assert example.chosen.fn([], {"picks": []}, 10) == {"picks": [], "rejected": [], "wanted": 0, "missing": 0}
