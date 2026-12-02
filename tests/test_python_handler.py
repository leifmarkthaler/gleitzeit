"""
Python handler: one runner, two launch modes (subprocess / container).

Container tests need Docker and the gleitzeit:<version> image
(docker compose -f docker/docker-compose.yml build); they are skipped otherwise.
"""

import shutil
import subprocess

import pytest

from gleitzeit import __version__
from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers.python import PythonHandler
from gleitzeit.handlers.python_runner import run_user_code

IMAGE = f"gleitzeit:{__version__}"


def _image_available() -> bool:
    if not shutil.which("docker"):
        return False
    r = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True)
    return r.returncode == 0


MODES = ["subprocess", pytest.param("container", marks=pytest.mark.skipif(
    not _image_available(), reason=f"needs Docker and the {IMAGE} image"))]


def handler(mode, **container):
    return PythonHandler({"execution": {"mode": mode, "container": container}, "default_timeout": 30})


async def run(h, code, inputs=None, method="python/execute", **extra):
    params = {"code": code} if method == "python/execute" else {"expression": code}
    if inputs is not None:
        params["inputs" if method == "python/execute" else "context"] = inputs
    params.update(extra.pop("params", {}))
    return await h.execute(Task(id="t1", name="t1", workflow_id="w1", protocol="python/v1",
                                method=method, params=params, **extra))


# ---------------------------------------------------------------- the runner itself

def test_runner_semantics():
    assert run_user_code("def f(n):\n    return 1 if n <= 1 else n * f(n - 1)\nresult = f(5)", {}) \
        == {"success": True, "result": 120}
    assert run_user_code("result = [inputs['a'], inputs['b']]", {"a": True, "b": None})["result"] == [True, None]
    assert run_user_code("output = 3", {})["result"] == 3
    assert run_user_code("x = 1", {})["result"] is None
    err = run_user_code("raise ValueError('bad')", {})
    assert err["success"] is False and err["error"] == "ValueError: bad" and "Traceback" in err["traceback"]
    assert "not JSON serializable" in run_user_code("result = object()", {})["error"]


# ---------------------------------------------------------------- both modes

@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_results(mode):
    h = handler(mode)
    r = await run(h, "def f(n):\n    return 1 if n <= 1 else n * f(n - 1)\nresult = f(5)")
    assert (r.status, r.result) == (TaskStatus.COMPLETED, 120)

    r = await run(h, "result = [inputs['a'], inputs['b']]", {"a": True, "b": None})
    assert r.result == [True, None]

    r = await run(h, "print('hello'); result = 0")
    assert r.result == 0                       # falsy results are results
    assert r.metadata["stdout"] == "hello\n"   # output is kept out of the result

    r = await run(h, "a + b", {"a": 2, "b": 3}, method="python/eval")
    assert r.result == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_errors_are_not_retryable_failures(mode):
    h = handler(mode)
    r = await run(h, "raise ValueError('bad')")
    assert r.status == TaskStatus.FAILED
    assert "ValueError: bad" in r.error
    assert r.metadata["error_type"] == "HandlerExecutionError"   # -> not retried

    r = await run(h, "result = object()")
    assert r.status == TaskStatus.FAILED and "not JSON serializable" in r.error


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_timeout(mode):
    h = handler(mode)
    r = await run(h, "import time; time.sleep(30)", timeout=2)
    assert r.status == TaskStatus.FAILED
    assert "timed out" in r.error


# ---------------------------------------------------------------- subprocess: environment

@pytest.mark.asyncio
async def test_subprocess_does_not_see_worker_secrets(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://secret-host:6379")
    monkeypatch.setenv("GLEITZEIT_API_KEY", "s3cret")
    r = await run(handler("subprocess"),
                  "import os; result = {k: os.environ.get(k) for k in ('REDIS_URL', 'GLEITZEIT_API_KEY', 'MY_VAR')}",
                  params={"env": {"MY_VAR": "from-task"}})
    assert r.result == {"REDIS_URL": None, "GLEITZEIT_API_KEY": None, "MY_VAR": "from-task"}


# ---------------------------------------------------------------- container: isolation

@pytest.mark.asyncio
@pytest.mark.skipif(not _image_available(), reason=f"needs Docker and the {IMAGE} image")
async def test_container_is_isolated():
    h = handler("container")
    r = await run(h, """
import socket, os
try:
    socket.create_connection(("1.1.1.1", 53), timeout=2); net = "open"
except OSError:
    net = "blocked"
try:
    open("/etc/gleitzeit-test", "w"); fs = "writable"
except OSError:
    fs = "read-only"
result = {"net": net, "fs": fs, "root": os.getuid() == 0}
""")
    assert r.result == {"net": "blocked", "fs": "read-only", "root": False}


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("docker"), reason="needs Docker")
async def test_container_fails_closed_without_image():
    r = await run(handler("container", image="gleitzeit:does-not-exist"), "result = 1")
    assert r.status == TaskStatus.FAILED      # never silently runs on the host instead
    assert r.result is None


@pytest.mark.asyncio
async def test_container_fails_closed_without_docker(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    r = await run(handler("container"), "result = 1")
    assert r.status == TaskStatus.FAILED and "needs Docker" in r.error
