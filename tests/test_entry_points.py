"""Entry points no other test called (found 2026-12-09): client methods and
CLI commands, each against the running server - that it does what its
documentation says, not only that the feature behind it works.
tests/test_surface.py keeps it that way."""

import asyncio
import json
import os

import pytest
import redis.asyncio as aioredis
from click.testing import CliRunner

from conftest import API_URL, REDIS_URL
from gleitzeit.cli.main import cli
from gleitzeit.client import GleitzeitClient
from gleitzeit.core.sharding import default_sharding as sh
from test_e2e import _needs_file, _resumed, _wait_status, finish, py, sig

pytestmark = pytest.mark.api


async def _anchored(wf, timeout=60):
    """Archiving needs the run's seal anchored (docs/features/evidence.md)."""
    r = aioredis.from_url(REDIS_URL)
    try:
        for _ in range(timeout * 4):
            state = await r.hget(sh.get_workflow_key("state", wf).encode(), b"evidence_state")
            if state in (b"anchored", b"verified"):
                return
            await asyncio.sleep(0.25)
        raise AssertionError(f"{wf} not anchored")
    finally:
        await r.aclose()


async def _done_run(c, name="entry-points", code="result = 1"):
    wf = (await c.submit_workflow({"name": name, "tasks": [py("a", code)]})).workflow_id
    assert (await finish(c, wf))[0] == "completed"
    await _anchored(wf)
    return wf


# --------------------------------------------------------------------------- client

def test_archive_workflow_and_archive_workflows():
    async def go():
        async with GleitzeitClient(API_URL) as c:
            one, two = await _done_run(c), await _done_run(c)
            running = (await c.submit_workflow({"name": "entry-points-wait", "tasks": [
                sig("wait", "signal/wait", signal_name="never", timeout=60)]})).workflow_id
            dry = await c.archive_workflows([two], dry_run=True)
            archived_one = await c.archive_workflow(one)
            again = await c.archive_workflow(one)
            many = await c.archive_workflows([two])
            try:
                await c.archive_workflow(running)
                refused = None
            except Exception as e:
                refused = str(e)
            await c.cancel_workflow(running)
            status = await c.get_workflow_status(one)
            return dry, archived_one, again, many, refused, status
    dry, archived_one, again, many, refused, status = asyncio.run(go())
    assert dry["dry_run"] and dry["selected"] == 1 and dry["remaining"] == 0
    assert archived_one["status"] == "archived" and again["message"] == "Already archived"
    assert many["selected"] == 1 and len(many["archived"]) == 1 and many["remaining"] == 0
    assert refused and "409" in refused                       # a running run is never archived
    assert getattr(status, "status", None) == "completed"      # still readable, from the archive


def test_diff_task_shows_one_tasks_values_in_both_runs():
    async def go():
        async with GleitzeitClient(API_URL) as c:
            a = await _done_run(c, code="result = 1")
            b = await _done_run(c, code="result = 2")
            one = await c.diff_task(a, b, "a")
            try:
                await c.diff_task(a, b, "nope")
                missing = None
            except Exception as e:
                missing = str(e)
            return one, missing
    one, missing = asyncio.run(go())
    assert one["key"] == "a" and one["a"]["value"] == "1" and one["b"]["value"] == "2"   # shown as text
    assert one["a"]["output"]["digest"] != one["b"]["output"]["digest"] and one["diff"]["kind"] == "json"
    assert missing and "404" in missing and "No task 'nope' in either run" in missing


def test_cancel_workflows_batch_cancels_each_and_reports_errors():
    async def go():
        async with GleitzeitClient(API_URL) as c:
            ids = [(await c.submit_workflow({"name": "entry-points-batch", "tasks": [
                sig("wait", "signal/wait", signal_name="never", timeout=60)]})).workflow_id for _ in range(2)]
            results = await c.cancel_workflows_batch(ids + ["workflow-does-not-exist"], max_concurrent=2)
            return ids, results, [(await finish(c, wf, timeout=20))[0] for wf in ids]
    ids, results, finals = asyncio.run(go())
    assert finals == ["cancelled", "cancelled"]
    assert "error" in results[2] and results[2]["workflow_id"] == "workflow-does-not-exist"
    assert all("error" not in r for r in results[:2])


def test_retry_failed_tasks_resumes_a_failed_run(tmp_path):
    marker = tmp_path / "ready"

    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "entry-points-retry", "tasks": [
                py("flaky", _needs_file(marker))]})).workflow_id
            await _wait_status(c, wf, "failed")
            marker.write_text("x")
            answer = await c.retry_failed_tasks(wf)
            await _resumed(c, wf)                    # the resume is asynchronous
            return answer, await finish(c, wf)
    answer, (status, tasks) = asyncio.run(go())
    assert answer["retried_tasks"] and status == "completed" and tasks["flaky"]["result"] == "ok"


def test_unsubscribe_replaces_the_websockets_filters():
    import websockets

    async def go():
        async with GleitzeitClient(API_URL) as c:
            url = API_URL.replace("http", "ws", 1).rstrip("/") + "/ws/events"
            async with websockets.connect(url, additional_headers=c._auth_headers()) as ws:
                await ws.recv()                                     # the connection message
                answer = await c.unsubscribe(ws, workflow_ids=["workflow-x"], task_ids=["task-y"])
        return json.loads(answer) if isinstance(answer, str) else answer
    answer = asyncio.run(go())
    assert answer["type"] == "subscription_updated" and answer["filters"] == ["workflow-x", "task-y"]


def test_ensure_connected_opens_a_session_once():
    async def go():
        c = GleitzeitClient(API_URL)
        try:
            await c.ensure_connected()
            first = c._session
            await c.ensure_connected()
            return first is not None and c._session is first, (await c.health_check()) is not None
        finally:
            await c.close()
    assert asyncio.run(go()) == (True, True)


# --------------------------------------------------------------------------- CLI

VALID = """document
  prefix ex <http://example.org/>
  entity(ex:a)
  activity(ex:run, 2026-12-09T10:00:00, 2026-12-09T10:05:00)
  used(ex:run, ex:a, -)
endDocument
"""


def test_prov_validate_exit_codes(tmp_path, monkeypatch):
    from gleitzeit.core import provvalidate
    path = tmp_path / "doc.provn"
    path.write_text(VALID)
    runner = CliRunner()
    monkeypatch.setattr(provvalidate, "IMAGE", "gleitzeit-no-such-image-0")
    missing = runner.invoke(cli, ["prov", "validate", str(path)])
    assert missing.exit_code == 2 and "not validated" in missing.output and "docker build" in missing.output
    monkeypatch.undo()
    if provvalidate.available() is not None and os.environ.get("GLEITZEIT_REQUIRE_PROV_VALIDATOR") != "1":
        pytest.skip("the prov validator image is not built")
    valid = runner.invoke(cli, ["prov", "validate", str(path)])
    assert valid.exit_code == 0 and "valid PROV" in valid.output, valid.output
    path.write_text(VALID.replace("used(ex:run, ex:a, -)", "activity(ex:a)"))
    invalid = runner.invoke(cli, ["prov", "validate", str(path)])
    assert invalid.exit_code == 1 and "not valid PROV" in invalid.output


def test_export_redacted_and_validate_from_the_command_line(tmp_path):
    from gleitzeit.core import provvalidate

    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "entry-points-export", "tasks": [
                py("a", "result = 'Patient Mueller'")]})).workflow_id
            assert (await finish(c, wf))[0] == "completed"
            return wf
    wf = asyncio.run(go())
    rules = tmp_path / "rules.yaml"
    rules.write_text("patterns: ['Mueller']\n")
    runner = CliRunner()
    out = tmp_path / "red.json"
    done = runner.invoke(cli, ["export", wf, "--profile", "redacted", "--redaction", str(rules),
                               "-o", str(out), "--api-url", API_URL])
    assert done.exit_code == 0, done.output
    text = out.read_text()
    assert "Mueller" not in text and "[REDACTED]" in text and "gz:Redaction" in text
    # rules and the profile go together; --validate only for PROV-JSON / PROV-N / a crate
    assert runner.invoke(cli, ["export", wf, "--profile", "redacted", "--api-url", API_URL]).exit_code == 2
    assert runner.invoke(cli, ["export", wf, "--redaction", str(rules), "--api-url", API_URL]).exit_code == 2
    assert runner.invoke(cli, ["export", wf, "--format", "prov-o", "--validate", "--api-url", API_URL]).exit_code == 2
    if provvalidate.available() is None or os.environ.get("GLEITZEIT_REQUIRE_PROV_VALIDATOR") == "1":
        checked = runner.invoke(cli, ["export", wf, "--validate", "-o", str(tmp_path / "x.json"),
                                      "--api-url", API_URL])
        assert checked.exit_code == 0 and "valid PROV" in checked.output, checked.output


def test_worker_list_names_the_running_workers():
    out = CliRunner().invoke(cli, ["worker", "list"])
    assert out.exit_code == 0 and "Registered Workers" in out.output
    for kind in ("api", "archive", "dependency"):
        assert f"Worker: {kind}-" in out.output, kind


def test_token_prints_the_configured_token(monkeypatch):
    monkeypatch.setenv("GLEITZEIT_API_TOKEN", "a-test-token-0123456789")
    out = CliRunner().invoke(cli, ["token"])        # Click 8.2+: stdout and stderr apart
    assert out.exit_code == 0 and out.stdout.strip() == "a-test-token-0123456789"   # only the token: $(...)
    assert "GLEITZEIT_API_TOKEN" in out.stderr                                     # where it came from


def test_the_old_registry_views_are_gone():
    """0.5.6: process ps / inspect / logs / machines and /discovery read a
    registry nothing wrote any more (gleitzeit ps, gleitzeit logs, worker list
    show the same, correctly)."""
    assert CliRunner().invoke(cli, ["process", "ps"]).exit_code != 0
