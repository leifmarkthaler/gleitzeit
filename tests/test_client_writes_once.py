"""
F18 (M9-3) and F19a (M9-12): the client sends a write at most once.

A controlled server (aiohttp, in a thread, on 127.0.0.1) counts the requests
it receives and the actions it performs, and misbehaves on request:
  lost  - acts, then answers after the client gave up (a reply lost after acceptance);
  5xx   - acts, then answers 500;
  429   - refuses with 429 (Retry-After: 0), does nothing;
  307 / 308 - redirects (body-preserving) to an address that would act.
For every write - submit, workflow replay, single-task replay, add-tasks,
signal, cancel, pause, resume - there must be exactly one request and at most
one action; an ambiguous outcome is "outcome unknown" with the check, a
definitive refusal is reported as such. Reads still retry; the expensive reads
(report, history verify, diff) take a timeout of their own and are sent once.
On v0.5.8 every write was re-sent up to three times (and redirects followed).
"""

import asyncio
import json
import socket
import threading
import time

import aiohttp
import pytest
from aiohttp import web
from click.testing import CliRunner

from gleitzeit.client import GleitzeitClient
import gleitzeit.client as client_package

OutcomeUnknownError = getattr(client_package, "OutcomeUnknownError", None)   # not in v0.5.8

FAST_RETRY = {"max_retries": 3, "initial_delay": 0.01, "max_delay": 0.02, "jitter": False}
CLIENT_TIMEOUT = 0.5
LOST_REPLY_DELAY = 1.5


class ControlledServer:
    """Counts requests and actions per (method, path); `mode` decides the answer."""

    def __init__(self):
        self.mode = "ok"
        self.requests = []         # (method, path)
        self.actions = []          # (method, path, body)
        self.slow = 0.0            # seconds before answering a read (M9-12)
        self.only = None           # 5xx on reads: only these paths (None: every read)
        self.loop = None
        self.port = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def _run(self):
        self.loop = asyncio.new_event_loop()
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        runner = web.AppRunner(app)
        self.loop.run_until_complete(runner.setup())
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        site = web.SockSite(runner, sock)
        self.loop.run_until_complete(site.start())
        self._ready.set()
        self.loop.run_forever()

    def start(self):
        self._thread.start()
        self._ready.wait(10)
        return self

    def stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)

    def reset(self, mode="ok", only=None):
        self.mode, self.requests, self.actions, self.slow, self.only = mode, [], [], 0.0, only

    async def _handle(self, request):
        body = await request.read()
        path = request.path
        self.requests.append((request.method, path))
        if request.method == "GET" or path in ("/workflows/", "/tasks/") or path.endswith("/export"):
            return await self._read(request, path)
        if path.startswith("/redirected"):                 # where a redirect points
            self.actions.append((request.method, path, body))
            return web.json_response(_answer(path))
        mode = self.mode
        if mode in ("307", "308"):
            raise web.HTTPTemporaryRedirect("/redirected" + path) if mode == "307" \
                else web.HTTPPermanentRedirect("/redirected" + path)
        if mode == "429":
            return web.json_response({"detail": "slow down"}, status=429, headers={"Retry-After": "0"})
        self.actions.append((request.method, path, body))
        if mode == "lost":
            await asyncio.sleep(LOST_REPLY_DELAY)
        if mode == "5xx":
            return web.json_response({"detail": "boom"}, status=500)
        return web.json_response(_answer(path))

    async def _read(self, request, path):
        if path == "/workflows/moved":                     # a read that is redirected
            raise web.HTTPTemporaryRedirect("/workflows/w-1")
        if self.slow:
            await asyncio.sleep(self.slow)
        if self.mode == "5xx" and (self.only is None or path in self.only) \
                and len([r for r in self.requests if r[1] == path]) < 3:
            return web.json_response({"detail": "boom"}, status=500)
        if path.endswith("/report"):
            return web.Response(text="# report", content_type="text/markdown")
        if "/diff/" in path:
            return web.json_response({"outcome": "same", "exit_code": 0, "tasks": [], "roots": []})
        if path == "/workflows/list":
            return web.json_response({"workflow_ids": ["w-1"]})
        if path == "/tasks/list":
            return web.json_response({"task_ids": ["t-1"]})
        if path.endswith("/export"):
            return web.Response(body=b"PK-export", content_type="application/zip")
        if path in ("/workflows/", "/tasks/"):
            return web.json_response({"workflows": [{"workflow_id": "w-1"}], "tasks": []})
        if path.endswith("/history"):
            return web.json_response({"versions": [], "verified": True, "problems": []})
        return web.json_response({"workflow_id": "w-1", "state": {"status": "running"}})


def _answer(path):
    if path.endswith("/submit"):
        return {"workflow_id": "x", "status": "submitted", "message": "", "submitted_at": ""}
    if path.endswith("/replay"):
        return {"workflow_id": "workflow-new", "rerun": [], "reused": [], "check": []}
    return {"message": "ok", "workflow_id": "w-1"}


@pytest.fixture(scope="module")
def server():
    s = ControlledServer().start()
    yield s
    s.stop()


def _client(server):
    return GleitzeitClient(server.url, timeout=CLIENT_TIMEOUT, retry_config=FAST_RETRY, api_key="test-token")


WRITES = {
    "submit": lambda c: c.submit_workflow({"name": "w", "tasks": []}, workflow_id="workflow-fixed-id"),
    "workflow_replay": lambda c: c.replay_workflow("w-1"),
    "task_replay": lambda c: c.replay_task("t-1"),
    "add_tasks": lambda c: c.add_tasks("w-1", [{"name": "x", "type": "python"}]),
    "signal": lambda c: c.send_signal("w-1", "go", {"ok": True}),
    "cancel": lambda c: c.cancel_workflow("w-1"),
    "pause": lambda c: c.pause_workflow("w-1"),
    "resume": lambda c: c.resume_workflow("w-1"),
}


def _call(server, op):
    async def go():
        async with _client(server) as c:
            return await op(c)
    return asyncio.run(go())


@pytest.mark.parametrize("fault", ["lost", "5xx", "429", "307", "308"])
@pytest.mark.parametrize("name", list(WRITES))
def test_a_write_is_sent_once(server, name, fault):
    server.reset(fault)
    error = None
    try:
        _call(server, WRITES[name])
    except Exception as e:                      # what the caller is told - checked after the counts
        error = e
    time.sleep(LOST_REPLY_DELAY if fault == "lost" else 0)
    seen = f"requests {server.requests}, actions {len(server.actions)}, error {error!r}"
    assert len(server.requests) == 1, seen
    assert len(server.actions) <= 1, seen
    assert error is not None, f"reported success - {seen}"
    assert OutcomeUnknownError is not None, "no OutcomeUnknownError"
    if fault in ("lost", "5xx"):
        assert isinstance(error, OutcomeUnknownError), seen
        assert "outcome unknown" in str(error)
        assert error.checks, seen
    else:                                       # a definitive refusal, reported as such
        assert not isinstance(error, OutcomeUnknownError), seen
        assert isinstance(error, aiohttp.ClientResponseError), seen
        assert error.status == int(fault), seen


def test_an_unknown_submit_names_the_run_id_and_the_check(server):
    server.reset("lost")
    with pytest.raises(Exception) as raised:
        _call(server, WRITES["submit"])
    e = raised.value
    assert OutcomeUnknownError is not None and isinstance(e, OutcomeUnknownError)
    assert e.run_id == "workflow-fixed-id"
    assert f"gleitzeit workflow status workflow-fixed-id --api-url {server.url}" in str(e)
    sent = json.loads(server.actions[0][2])
    assert sent["workflow_id"] == "workflow-fixed-id"


def test_an_unknown_replay_names_the_source_and_how_to_find_the_new_run(server):
    server.reset("lost")
    with pytest.raises(Exception) as raised:
        _call(server, WRITES["workflow_replay"])
    text = str(raised.value)
    assert "replay of run w-1" in text
    assert f"gleitzeit workflow list --api-url {server.url}" in text
    assert "/workflows/w-1/lineage" in text


def test_a_batch_sends_each_item_once_and_keeps_its_id(server):
    server.reset("lost")

    async def go():
        async with _client(server) as c:
            return await c.submit_workflows_batch([{"name": "a", "tasks": []}, {"name": "b", "tasks": []}])
    responses = asyncio.run(go())
    time.sleep(LOST_REPLY_DELAY)
    assert len(server.requests) == 2, server.requests
    sent_ids = sorted(json.loads(a[2])["workflow_id"] for a in server.actions)
    assert sorted(r.workflow_id for r in responses) == sent_ids
    assert all(r.status == "outcome_unknown" for r in responses), responses


def test_reads_still_retry(server):
    server.reset("5xx")                         # the first two answers to a read are 500
    _call(server, lambda c: c.get_workflow("w-1"))
    assert server.requests == [("GET", "/workflows/w-1")] * 3


def test_a_read_only_batch_post_still_retries(server):
    server.reset("5xx")
    _call(server, lambda c: c.list_workflows(full_data=True))
    assert server.requests.count(("POST", "/workflows/")) == 3, server.requests


# ---------------------------------------------------------------- GPT-46 (M9-16)
# Reads and writes by their effect, not by HTTP verb or attempt count.

def test_an_export_is_a_read_and_retries(server):
    """POST /export only reads the run: retried after a 5xx like any read (it
    was sent once and reported as an unknown write)."""
    server.reset("5xx")                         # the first two answers are 500
    assert _call(server, lambda c: c.export_run("w-1")) == b"PK-export"
    assert server.requests == [("POST", "/workflows/w-1/export")] * 3, server.requests


@pytest.mark.parametrize("name,call,path", [
    ("workflows", lambda c: c.list_workflows(full_data=True), "/workflows/"),
    ("tasks", lambda c: c.list_tasks(full_data=True), "/tasks/"),
])
def test_a_single_attempt_batch_read_reports_the_error_not_an_unknown_write(server, name, call, path):
    """max_retries=1: one request; its 500 is an ordinary error of a read."""
    server.reset("5xx", only={path})

    async def go():
        async with GleitzeitClient(server.url, timeout=CLIENT_TIMEOUT, api_key="test-token",
                                   retry_config={**FAST_RETRY, "max_retries": 1}) as c:
            return await call(c)
    with pytest.raises(Exception) as raised:
        asyncio.run(go())
    e = raised.value
    assert server.requests.count(("POST", path)) == 1, server.requests
    assert OutcomeUnknownError is None or not isinstance(e, OutcomeUnknownError), repr(e)
    assert isinstance(e, aiohttp.ClientResponseError) and e.status == 500, repr(e)


def test_a_task_batch_read_retries(server):
    server.reset("5xx")
    _call(server, lambda c: c.list_tasks(full_data=True))
    assert server.requests.count(("POST", "/tasks/")) == 3, server.requests


MORE_WRITES = {
    "archive": lambda c: c.archive_workflow("w-1"),
    "task_retry": lambda c: c.retry_task("t-1"),
    "task_cancel": lambda c: c.cancel_task("t-1"),
    "workflow_retry": lambda c: c.retry_workflow("w-1"),
}


@pytest.mark.parametrize("name", list(MORE_WRITES))
def test_other_writes_are_still_sent_once(server, name):
    server.reset("5xx")
    with pytest.raises(Exception) as raised:
        _call(server, MORE_WRITES[name])
    assert len(server.requests) == 1, server.requests
    assert OutcomeUnknownError is not None and isinstance(raised.value, OutcomeUnknownError), repr(raised.value)


# ---------------------------------------------------------------- M9-12 (F19a)

@pytest.mark.parametrize("name,call", [
    ("report", lambda c: c.get_workflow_report("w-1", format="markdown", timeout=0.5)),
    ("verify", lambda c: c.get_workflow_history("w-1", verify=True, timeout=0.5)),
    ("diff", lambda c: c.diff_runs("w-1", "w-2", timeout=0.5)),
])
def test_an_expensive_read_has_its_own_timeout_and_is_sent_once(server, name, call):
    server.reset()
    server.slow = 1.0
    with pytest.raises(asyncio.TimeoutError):
        _call(server, call)
    assert len(server.requests) == 1, server.requests


def test_an_expensive_read_waits_as_long_as_configured(server):
    server.reset()
    server.slow = 1.0                           # longer than the client's own 0.5 s
    assert _call(server, lambda c: c.get_workflow_report("w-1", format="markdown", timeout=3)) == "# report"


# ---------------------------------------------------------------- the CLI

def _cli(*args, env=None):
    from gleitzeit.cli.main import cli
    return CliRunner().invoke(cli, list(args), env=env or {}, catch_exceptions=False)


def _cli_client_timeout(monkeypatch):
    """The CLI's client, with the test's short timeout and fast retries (as on v0.5.8)."""
    import gleitzeit.client as package
    original = package.GleitzeitClient

    def short(*a, **kw):
        kw.setdefault("timeout", CLIENT_TIMEOUT)
        kw.setdefault("retry_config", FAST_RETRY)
        return original(*a, **kw)
    monkeypatch.setattr(package, "GleitzeitClient", short)


def test_cli_submit_with_an_unknown_outcome(server, tmp_path, monkeypatch):
    _cli_client_timeout(monkeypatch)
    server.reset("lost")
    path = tmp_path / "w.yaml"
    path.write_text("name: w\ntasks:\n  - name: a\n    type: python\n    code: 'x = 1'\n")
    result = _cli("submit", str(path), "--api-url", server.url)
    time.sleep(LOST_REPLY_DELAY)
    out = result.output
    assert len(server.requests) == 1, server.requests
    assert result.exit_code != 0, out
    run_id = json.loads(server.actions[0][2])["workflow_id"]
    assert "outcome unknown" in out
    assert f"gleitzeit workflow status {run_id} --api-url {server.url}" in out
    assert "Do not submit or send it again before checking" in out


@pytest.mark.parametrize("command", [["workflow", "cancel", "w-1"], ["workflow", "pause", "w-1"],
                                     ["workflow", "resume", "w-1"], ["workflow", "replay", "w-1"],
                                     ["signal", "send", "w-1", "go"]])
def test_cli_writes_with_an_unknown_outcome(server, monkeypatch, command):
    _cli_client_timeout(monkeypatch)
    server.reset("lost")
    result = _cli(*command, "--api-url", server.url)
    time.sleep(LOST_REPLY_DELAY)
    out = result.output
    assert len(server.requests) == 1, server.requests
    assert result.exit_code != 0, out
    assert "outcome unknown" in out
    check = (f"gleitzeit workflow list --api-url {server.url}" if "replay" in command
             else f"gleitzeit workflow status w-1 --api-url {server.url}")
    assert check in out, out


def test_cli_report_timeout_option_and_variable(server, monkeypatch):
    _cli_client_timeout(monkeypatch)
    server.reset()
    server.slow = 1.0
    result = _cli("report", "w-1", "--api-url", server.url, "--timeout", "0.3")
    assert result.exit_code != 0 and "no answer within 0.3 s" in result.output, result.output
    assert len(server.requests) == 1, server.requests

    server.reset()
    server.slow = 1.0
    result = _cli("report", "w-1", "--api-url", server.url, env={"GLEITZEIT_REQUEST_TIMEOUT": "3"})
    assert result.exit_code == 0 and "# report" in result.output, result.output
    assert len(server.requests) == 1


def test_cli_diff_timeout(server, monkeypatch):
    _cli_client_timeout(monkeypatch)
    server.reset()
    server.slow = 1.0
    result = _cli("diff", "w-1", "w-2", "--api-url", server.url, "--timeout", "0.3")
    assert result.exit_code == 2 and "no answer within 0.3 s" in result.output, result.output
    assert len(server.requests) == 1, server.requests


# M9-22: `gleitzeit history --verify` with the configurable timeout

def test_cli_history_verify_timeout_option_and_variable(server, monkeypatch):
    _cli_client_timeout(monkeypatch)
    server.reset()
    server.slow = 1.0
    result = _cli("history", "w-1", "--verify", "--api-url", server.url, "--timeout", "0.3")
    assert result.exit_code == 1 and "no answer within 0.3 s" in result.output, result.output
    assert server.requests == [("GET", "/workflows/w-1/history")], server.requests   # sent once

    server.reset()
    server.slow = 1.0                           # longer than the client's own 0.5 s
    result = _cli("history", "w-1", "--verify", "--api-url", server.url, env={"GLEITZEIT_REQUEST_TIMEOUT": "3"})
    assert result.exit_code == 0 and "verified" in result.output, result.output
    assert len(server.requests) == 1


def test_cli_history_without_verify(server, monkeypatch):
    _cli_client_timeout(monkeypatch)
    server.reset()
    result = _cli("history", "w-1", "--api-url", server.url, "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"versions": []}


def test_cli_submit_refused_is_reported_not_a_traceback(server, tmp_path, monkeypatch):
    _cli_client_timeout(monkeypatch)
    server.reset("429")
    path = tmp_path / "w.yaml"
    path.write_text("name: w\ntasks:\n  - name: a\n    type: python\n    code: 'x = 1'\n")
    result = _cli("submit", str(path), "--api-url", server.url)
    assert len(server.requests) == 1, server.requests
    assert result.exit_code == 1, result.output
    assert "rate limited" in result.output and "outcome unknown" not in result.output


def test_a_read_still_follows_a_redirect(server):
    """Not following redirects applies to writes; reads follow them as before."""
    server.reset()
    assert _call(server, lambda c: c.get_workflow("moved"))["workflow_id"] == "w-1"
    assert server.requests == [("GET", "/workflows/moved"), ("GET", "/workflows/w-1")]
