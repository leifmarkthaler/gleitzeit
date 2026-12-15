"""Cross-line release contracts. All HTTP calls go to a local fixture in the test stack."""
import inspect
import os

import pytest
from aiohttp import web
from click.testing import CliRunner

if not (os.environ.get("GLEITZEIT_REQUIRE_TEST_REDIS") == "1" or os.environ.get("TEST_STACK_ID")) or not os.environ.get("REDIS_URL"):
    raise RuntimeError("Run via scripts/test_stack.sh")

import gleitzeit.client as sdk
from gleitzeit.cli.main import cli


def test_history_command():
    result = CliRunner().invoke(cli, ["history", "--help"])
    print("history exit", result.exit_code, "verify and timeout", "--verify" in result.output and "--timeout" in result.output)
    assert result.exit_code == 0 and "--verify" in result.output and "--timeout" in result.output


def test_unknown_outcome():
    assert hasattr(sdk, "OutcomeUnknownError")


@pytest.mark.parametrize("name", ["get_workflow_history", "get_workflow_report", "diff_task", "diff_runs"])
def test_accepts_timeout(name):
    assert "timeout" in inspect.signature(getattr(sdk.GleitzeitClient, name)).parameters


@pytest.mark.parametrize("effect", ["read", "write"])
async def test_transport_after_busy(effect):
    calls = []

    async def handle(req):
        calls.append(req.method)
        if len(calls) == 1:
            return web.json_response({"detail": "busy"}, status=503)
        return web.json_response({"task_id": "test", "state": {"status": "cancelled"}})

    app = web.Application()
    app.router.add_get("/tasks/test", handle)
    app.router.add_post("/tasks/test/cancel", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        error = None
        async with sdk.GleitzeitClient(url, retry_config={"initial_delay": .01, "jitter": False}) as c:
            try:
                await (c.get_task("test") if effect == "read" else c.cancel_task("test"))
            except Exception as exc:
                error = type(exc).__name__
        print("transport", effect, "calls", calls, "error", error)
        if effect == "read":
            assert calls == ["GET", "GET"] and error is None
        else:
            assert calls == ["POST"] and error == "OutcomeUnknownError"
    finally:
        await runner.cleanup()
