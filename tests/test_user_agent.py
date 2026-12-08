"""HTTP tasks send a User-Agent of Gleitzeit's own - aiohttp's default was
refused by the medRxiv API ("Request limit exceeded", HTTP 200, an empty
result). Checked on the wire: a local server reports what it received."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gleitzeit.core.models import Task
from gleitzeit.core.user_agent import default_user_agent
from gleitzeit.handlers.http import HttpHandler


class _Echo(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"user_agent": self.headers.get("User-Agent")}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def echo():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Echo)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


async def _sent(url, config=None, headers=None):
    handler = HttpHandler(config or {})
    params = {"url": url, **({"headers": headers} if headers else {})}
    try:
        result = await handler.execute(Task(id="t", workflow_id="w", name="t", protocol="http/v1",
                                            method="http/get", params=params))
    finally:
        await handler.cleanup()
    body = result.result.get("body", result.result) if isinstance(result.result, dict) else result.result
    body = json.loads(body) if isinstance(body, str) else body
    return body["user_agent"]


@pytest.mark.asyncio
async def test_gleitzeit_names_itself(echo):
    sent = await _sent(echo)
    assert sent == default_user_agent() and sent.startswith("gleitzeit/")
    assert "aiohttp" not in sent


@pytest.mark.asyncio
async def test_the_config_sets_it_and_a_task_header_wins(echo):
    assert await _sent(echo, config={"user_agent": "my-lab-bot/1.0"}) == "my-lab-bot/1.0"
    assert await _sent(echo, config={"user_agent": "my-lab-bot/1.0"},
                       headers={"User-Agent": "this-task/2"}) == "this-task/2"
