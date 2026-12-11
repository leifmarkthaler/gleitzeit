"""
End-to-end behaviour against a running Gleitzeit (`gleitzeit serve`).

Each test submits a small workflow through the API and checks the outcome:
data flow between tasks, fan-in, skip propagation, retries (transient vs. code
errors) and signals between workflows.
"""

import asyncio
import json
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from gleitzeit.client import GleitzeitClient
from conftest import API_URL

pytestmark = pytest.mark.api

from gleitzeit.core.statuses import WORKFLOW_FINAL as FINAL


def py(id_, code, deps=(), **extra):
    return {"name": id_, "type": "python", "depends_on": list(deps), "params": {"code": code}, **extra}


def sig(id_, method, deps=(), **params):
    return {"name": id_, "type": "signal", "method": method, "depends_on": list(deps), "params": params}


async def run(tasks, timeout=60):
    """Submit a workflow and wait for it; returns (status, {task name: task dict with result})."""
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "e2e", "tasks": tasks})).workflow_id
        return await finish(c, wf, timeout)


async def finish(c, wf, timeout=60):
    status = None
    for _ in range(timeout * 4):
        status = getattr(await c.get_workflow_status(wf), "status", None)
        if status in FINAL:
            break
        await asyncio.sleep(0.25)
    tasks = {}
    for t in await c.get_workflow_tasks(wf):
        t = t if isinstance(t, dict) else t.__dict__
        if t.get("status") == "completed":
            t["result"] = await c.get_task_result(t["task_id"], wf)
        tasks[t["name"]] = t
    return status, tasks


# ---------------------------------------------------------------- data flow

@pytest.mark.asyncio
async def test_results_flow_by_task_id():
    status, tasks = await run([
        py("gen", "result = {'n': 21}"),
        py("double", "result = inputs['gen']['n'] * 2", deps=["gen"]),
        {"name": "ref", "type": "python", "depends_on": ["gen"],
         "params": {"code": "result = inputs['n'] + 1", "inputs": {"n": "${gen.n}"}}},
        py("falsy", "result = 0"),
    ])
    assert status == "completed"
    assert tasks["double"]["result"] == 42
    assert tasks["ref"]["result"] == 22
    assert tasks["falsy"]["result"] == 0


@pytest.mark.asyncio
async def test_fan_in_runs_once():
    status, tasks = await run([
        py("a", "result = 1"), py("b", "result = 2"),
        py("c", "result = inputs['a'] + inputs['b']", deps=["a", "b"]),
    ])
    assert status == "completed" and tasks["c"]["result"] == 3


@pytest.mark.asyncio
async def test_skipped_validation_skips_downstream():
    status, tasks = await run([
        py("data", "result = {'v': 10}"),
        {"name": "check", "protocol": "validation/v1", "method": "validation/evaluate", "depends_on": ["data"],
         "params": {"conditions": [{"expression": "v > 50", "name": "big"}], "mode": "all",
                    "on_failure": "skip", "context": {"v": "${data.v}"}}},
        py("s1", "result = 1", deps=["check"]), py("s2", "result = 2", deps=["s1"]),
        py("other", "result = 3", deps=["data"]),
    ])
    assert status == "completed_with_skips"
    assert (tasks["s1"]["status"], tasks["s2"]["status"], tasks["other"]["status"]) == \
        ("skipped", "skipped", "completed")


# ---------------------------------------------------------------- failures and retries

@pytest.mark.asyncio
async def test_code_error_fails_fast_and_blocks_downstream():
    status, tasks = await run([
        py("boom", "raise ValueError('bad input')", retry={"max_attempts": 4}),
        py("after", "result = 1", deps=["boom"]),
    ])
    assert status == "failed"
    assert tasks["boom"]["status"] == "failed" and "ValueError: bad input" in tasks["boom"]["error"]
    assert tasks["after"]["status"] == "blocked"


@pytest.fixture
def flaky_server():
    """HTTP server answering 503 twice, then 200 - per path."""
    hits = Counter()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits[self.path] += 1
            code = 503 if hits[self.path] <= 2 else 200
            body = json.dumps({"attempt": hits[self.path]}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()


@pytest.mark.asyncio
async def test_transient_http_errors_are_retried(flaky_server):
    url, hits = flaky_server
    status, tasks = await run([
        py("make", "result = {'n': 1}"),
        {"name": "fetch", "type": "http", "depends_on": ["make"], "retry": {"max_attempts": 4, "delay": 0.2},
         "params": {"url": f"{url}/flaky"}},
        py("use", "result = inputs['fetch']['attempt']", deps=["fetch"]),
    ])
    assert status == "completed"
    assert hits["/flaky"] == 3
    assert tasks["use"]["result"] == 3

    # every attempt is recorded, with the error of the failed ones
    async with GleitzeitClient(API_URL) as c:
        attempts = (await c.get_task_attempts(tasks["fetch"]["task_id"]))["attempts"]
    assert [a["status"] for a in attempts] == ["failed", "failed", "completed"]
    assert "503" in attempts[0]["error"]


# ---------------------------------------------------------------- manual retry (resume)

def _needs_file(path):
    return f"import pathlib\nif not pathlib.Path({str(path)!r}).exists(): raise RuntimeError('missing')\nresult = 'ok'"


async def _wait_status(c, wf, wanted, timeout=30):
    for _ in range(timeout * 4):
        if getattr(await c.get_workflow_status(wf), "status", None) == wanted:
            return
        await asyncio.sleep(0.25)
    raise AssertionError(f"workflow did not become {wanted}")


async def _resumed(c, wf, timeout=30):
    """Wait until the (asynchronous) resume has made the workflow leave "failed"."""
    for _ in range(timeout * 4):
        if getattr(await c.get_workflow_status(wf), "status", None) != "failed":
            return
        await asyncio.sleep(0.25)
    raise AssertionError("workflow was not resumed")


@pytest.mark.asyncio
async def test_retry_failed_task_resumes_workflow(tmp_path):
    marker = tmp_path / "ready"
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "resume", "tasks": [
            py("flaky", _needs_file(marker)),
            py("after", "result = inputs['flaky'] + '!'", deps=["flaky"]),
            py("slow_side", "import time; time.sleep(2); result = 1"),
            py("side_next", "result = 2", deps=["slow_side"]),
        ]})).workflow_id
        await _wait_status(c, wf, "failed")
        _, tasks = await finish(c, wf)
        assert tasks["after"]["status"] == "blocked"

        with pytest.raises(Exception, match="Only failed tasks"):
            await c.retry_task(tasks["after"]["task_id"])

        marker.write_text("x")
        await c.retry_task(tasks["flaky"]["task_id"])
        await _resumed(c, wf)
        status, tasks = await finish(c, wf)

        assert status == "completed"
        assert tasks["after"]["result"] == "ok!"
        # blocked only because the workflow failed while slow_side was running
        assert tasks["side_next"]["status"] == "completed"

        with pytest.raises(Exception, match="Only failed workflows"):
            await c.retry_workflow(wf)


@pytest.mark.asyncio
async def test_retry_workflow_retries_all_failed_tasks(tmp_path):
    marker = tmp_path / "ready"
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "resume-all", "tasks": [
            py("a", _needs_file(marker)), py("b", _needs_file(marker)),
            py("c", "result = inputs['a'] + inputs['b']", deps=["a", "b"]),
        ]})).workflow_id
        await _wait_status(c, wf, "failed")
        # the run fails at the first failure: wait for the second one as well
        # (a fixed second was too short on the slower CI runner)
        for _ in range(120):
            statuses = {t["name"]: t["status"] for t in await c.get_workflow_tasks(wf)}
            if statuses.get("a") == statuses.get("b") == "failed":
                break
            await asyncio.sleep(0.25)
        assert statuses.get("a") == statuses.get("b") == "failed", statuses
        marker.write_text("x")
        response = await c.retry_workflow(wf)
        await _resumed(c, wf)
        status, tasks = await finish(c, wf)
    assert status == "completed" and tasks["c"]["result"] == "okok"
    assert len(response["retried_tasks"]) >= 1


# ---------------------------------------------------------------- signals

@pytest.mark.asyncio
async def test_signal_waits():
    status, tasks = await run([
        sig("any", "signal/wait_any", signal_names=["a", "b"], timeout=20),
        sig("all", "signal/wait_all", signal_names=["a", "b"], timeout=20),
        sig("send_b", "signal/send", signal_name="b"),
        sig("send_a", "signal/send", ["send_b"], signal_name="a"),
    ])
    assert status == "completed"


@pytest.mark.asyncio
async def test_signal_timeout_fails_task():
    status, tasks = await run([sig("w", "signal/wait", signal_name="never", timeout=2)], timeout=30)
    assert status == "failed" and tasks["w"]["error"] == "Signal wait timed out"


@pytest.mark.asyncio
async def test_broadcast_between_workflows():
    async with GleitzeitClient(API_URL) as c:
        consumer = (await c.submit_workflow({"name": "consumer", "tasks": [
            sig("wait_data", "signal/wait", signal_name="e2e-data", timeout=30),
            sig("ack", "signal/broadcast", ["wait_data"], signal_name="e2e-ack")]})).workflow_id
        # the consumer must be waiting before the broadcast (it reaches the runs
        # waiting when it is sent) - a fixed 2 s was too short on a loaded machine
        for _ in range(120):
            waiting = {(t if isinstance(t, dict) else t.__dict__).get("name"):
                       (t if isinstance(t, dict) else t.__dict__).get("status")
                       for t in await c.get_workflow_tasks(consumer)}
            if waiting.get("wait_data") == "waiting":
                break
            await asyncio.sleep(0.25)
        producer = (await c.submit_workflow({"name": "producer", "tasks": [
            sig("send", "signal/broadcast", signal_name="e2e-data", payload={"n": 7}),
            sig("wait_ack", "signal/wait", ["send"], signal_name="e2e-ack", timeout=30)]})).workflow_id
        p_status, _ = await finish(c, producer)
        c_status, c_tasks = await finish(c, consumer)
    assert (p_status, c_status) == ("completed", "completed")
    assert c_tasks["wait_data"]["result"]["payload"] == {"n": 7}


# ---------------------------------------------------------------- logs, events, client

@pytest.mark.asyncio
async def test_task_logs_and_events():
    async with GleitzeitClient(API_URL) as c:
        status, tasks = await run([py("a", "result = 1"), py("b", "result = 2", deps=["a"])])
        task_id = tasks["a"]["task_id"]
        logs = await c._request("GET", f"/tasks/{task_id}/logs")     # always [] before
        events = [e.get("event_type") for e in await c.get_task_events(task_id)]
        wf = tasks["a"]["workflow_id"]
        everything = await c.get_workflow_events_history(wf)          # always [] before
        completed = await c.get_workflow_events_history(wf, event_types=["task:completed"], limit=1)
    assert status == "completed"
    assert logs["log_count"] > 0 and all(entry["task_id"] == task_id for entry in logs["logs"])
    assert {"task:started", "task:completed"} <= set(events)
    # either spelling: "task:completed" (event stream) and "task_completed" (from the task's state)
    assert len(everything) > 2 and [e["type"].replace("_", ":", 1) for e in completed] == ["task:completed"]


def test_client_can_be_created_outside_an_event_loop():
    client = GleitzeitClient(API_URL)          # raised "no running event loop" before
    assert client.api_url == API_URL


@pytest.mark.asyncio
async def test_cancel_cancels_open_tasks_once():
    tasks = [py(f"slow{i}", "import time; time.sleep(4); result = 1") for i in range(6)]
    tasks += [py(f"after{i}", "result = 2", deps=[f"slow{i}"]) for i in range(6)]
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "cancel-me", "tasks": tasks})).workflow_id
        await asyncio.sleep(1.5)
        response = await c.cancel_workflow(wf)
        await asyncio.sleep(6)          # the running ones finish their sleep
        status, final = await finish(c, wf, timeout=5)
        events = await c.get_workflow_events_history(wf, event_types=["workflow:cancelled"], limit=100)
    assert status == "cancelled" and response["tasks_cancelled"] == 12
    # never-started tasks are cancelled; nothing after the cancel ran
    assert all(final[f"after{i}"]["status"] == "cancelled" for i in range(6))
    assert len(events) == 1         # one per task (+1) before: each task re-cancelled the workflow


def test_partial_retry_config_keeps_the_defaults():
    client = GleitzeitClient(API_URL, retry_config={"max_retries": 5})
    assert client.retry_config["max_retries"] == 5 and client.retry_config["initial_delay"] == 1.0


@pytest.mark.asyncio
async def test_string_results_keep_their_type():
    status, t = await run([py("s", "result = '{\"a\": 1}'"), py("n", "result = '42'"), py("d", "result = {'a': 1}")])
    assert status == "completed"
    assert (t["s"]["result"], t["n"]["result"], t["d"]["result"]) == ('{"a": 1}', "42", {"a": 1})


@pytest.mark.asyncio
async def test_references_index_lists():
    status, t = await run([
        py("items", "result = {'rows': [{'name': 'a'}, {'name': 'b'}], 'list': [10, 20, 30]}"),
        {"name": "pick", "type": "python", "depends_on": ["items"],
         "params": {"inputs": {"first": "${items.rows.0.name}", "last": "${items.list.-1}"},
                    "code": "result = [inputs['first'], inputs['last']]"}},
    ])
    assert status == "completed" and t["pick"]["result"] == ["a", 30]


@pytest.mark.asyncio
async def test_unresolvable_reference_fails_the_task():
    status, t = await run([
        py("a", "result = {'x': 1}"),
        {"name": "b", "type": "shell", "depends_on": ["a"],
         "params": {"command": "echo", "args": ["${a.y}"]}},
    ])
    assert status == "failed" and t["b"]["status"] == "failed"
    assert t["b"]["error"].startswith("[TASK_PARAMETER_ERROR] Cannot resolve ${a.y}: 'y' is not a field of a (fields: x)")


@pytest.mark.asyncio
async def test_none_result_resolves_and_literal_dollar_braces():
    status, t = await run([
        py("a", "result = None"),
        {"name": "b", "type": "python", "depends_on": ["a"],
         "params": {"inputs": {"v": "${a}"}, "code": "result = inputs['v'] is None"}},
        {"name": "c", "type": "shell", "params": {"command": "echo", "args": ["$${HOME} stays"]}},
    ])
    assert status == "completed", t
    assert t["b"]["result"] is True and t["c"]["result"]["stdout"] == "${HOME} stays"


@pytest.mark.asyncio
async def test_dollar_braces_of_no_task_are_text():
    # ${amount} in an f-string is Python, not a reference (amount is no task)
    status, t = await run([py("price", "amount = 5\nresult = f'${amount}'")])
    assert status == "completed" and t["price"]["result"] == "$5"
    async with GleitzeitClient(API_URL) as c:
        r = await c._request("POST", "/workflows/validate", json_data={"workflow": {"name": "x", "tasks": [
            {"name": "a", "type": "shell", "params": {"command": "echo", "args": ["${ghost.stdout}"]}}]}})
    assert r["valid"] and "'ghost' is no task" in r["warnings"][0]


@pytest.mark.asyncio
async def test_invalid_workflow_is_rejected_with_reasons():
    async with GleitzeitClient(API_URL) as c:
        r = await c._request("POST", "/workflows/validate", json_data={"workflow": {"name": "x", "tasks": [
            {"name": "a", "type": "http", "params": {"url": "http://x", "method": "POST"}},
            {"name": "b", "type": "shell", "params": {"command": "echo", "args": ["${a.status}"]}}]}})
    assert not r["valid"]
    assert any("the HTTP method is the task's method" in e for e in r["errors"])
    assert any("does not depend on 'a'" in e for e in r["errors"])


@pytest.fixture
def json_server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"show": {"author": "Ada", "slides": [{"title": "One"}, {"title": "Two"}]}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.mark.asyncio
async def test_http_extract_path(json_server):
    status, t = await run([
        {"name": "title", "type": "http", "params": {"url": json_server, "extract_path": "$.show.slides[1].title"}},
        {"name": "missing", "type": "http", "params": {"url": json_server, "extract_path": "$.nope"}},
    ])
    assert t["title"]["result"] == "Two"
    assert t["missing"]["status"] == "failed" and "JSONPath '$.nope' not found" in t["missing"]["error"]


# ---------------------------------------------------------------- cancelling

async def _tasks(c, wf):
    return {t["name"]: t for t in await c.get_workflow_tasks(wf)}


@pytest.mark.asyncio
async def test_cancelling_a_running_task_stops_it_not_the_run(tmp_path):
    marker = tmp_path / "written"
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "cancel-running", "tasks": [
            py("slow", f"import time, pathlib\ntime.sleep(4)\npathlib.Path({str(marker)!r}).write_text('x')\nresult = 1"),
            py("next", "result = 2", deps=["slow"]),
            py("side", "import time; time.sleep(3); result = 3"),      # unrelated: keeps running
        ]})).workflow_id
        await asyncio.sleep(1.5)
        response = await c._request("POST", f"/tasks/{(await _tasks(c, wf))['slow']['task_id']}/cancel")
        await asyncio.sleep(5)
        status, tasks = await finish(c, wf, timeout=10)
    assert response["workflow_status"] == "running"
    assert status == "cancelled"                # once the rest finished: something was cancelled
    assert tasks["slow"]["status"] == "cancelled" and tasks["next"]["status"] == "cancelled"
    assert tasks["side"]["status"] == "completed" and tasks["side"]["result"] == 3
    assert not marker.exists()                  # the process was stopped


@pytest.mark.asyncio
async def test_cancelling_a_waiting_task_does_not_hang_the_run():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "cancel-waiting", "tasks": [
            sig("w", "signal/wait", signal_name="never", timeout=4),
            py("after", "result = 1", deps=["w"])]})).workflow_id
        await asyncio.sleep(2)
        tasks = await _tasks(c, wf)
        assert tasks["after"]["status"] == "pending"     # listed although not dispatched
        await c._request("POST", f"/tasks/{tasks['w']['task_id']}/cancel")
        await asyncio.sleep(6)                           # past the signal timeout
        status, tasks = await finish(c, wf, timeout=5)
    assert status == "cancelled"                         # it used to hang "waiting"
    assert tasks["w"]["status"] == "cancelled"           # not overwritten by the timeout
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    from gleitzeit.core.sharding import default_sharding as sh
    r = aioredis.from_url(REDIS_URL)
    counters = await r.hmget(sh.get_workflow_key("state", wf), ["waiting_tasks", "pending_tasks", "cancelled_tasks"])
    await r.aclose()
    assert [int(v or 0) for v in counters] == [0, 0, 2]
    assert tasks["after"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_a_redelivered_failure_is_counted_once(tmp_path):
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    from gleitzeit.core.sharding import default_sharding as sh

    marker = tmp_path / "ready"
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "redelivery", "tasks": [
            py("flaky", _needs_file(marker)), py("after", "result = 1", deps=["flaky"])]})).workflow_id
        await _wait_status(c, wf, "failed")
        task_id = (await _tasks(c, wf))["flaky"]["task_id"]
        r = aioredis.from_url(REDIS_URL)
        state_key = sh.get_workflow_key("state", wf).encode()
        before = await r.hmget(state_key, b"failed_tasks", b"running_tasks")
        # the same final failure once more - streams deliver at least once
        await r.xadd(sh.get_stream_key("task:permanently_failed", wf).encode(), {
            b"workflow_id": wf.encode(), b"task_id": task_id.encode(), b"status": b"failed",
            b"error": b"redelivered", b"timestamp": b"2026-01-01T00:00:00"})
        await asyncio.sleep(2)
        after = await r.hmget(state_key, b"failed_tasks", b"running_tasks")
        await r.aclose()
        assert before == after and int(after[0]) == 1          # it used to become 2

        # after a resume the task's next outcome counts again
        marker.write_text("x")
        await c.retry_task(task_id)
        await _resumed(c, wf)
        status, tasks = await finish(c, wf)
    assert status == "completed" and tasks["after"]["status"] == "completed"


@pytest.mark.asyncio
async def test_a_completion_lost_in_a_crash_is_sent_again():
    """A worker that died after storing a task's result but before sending
    task:completed: the task is `completed` in Redis, nobody heard it, its
    message is still pending and is delivered again. The worker used to ack
    it without a word - the dependents never started and the run failed as a
    zombie. Now it sends the completion again (and does not run the task)."""
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    from gleitzeit.core.sharding import default_sharding as sh

    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "lost-completion", "tasks": [
            sig("first", "signal/wait", signal_name="never-sent-lost-completion", timeout=120),
            py("after", "result = inputs['first']", deps=["first"])]})).workflow_id
        for _ in range(120):                            # the signal task is waiting
            first = (await _tasks(c, wf)).get("first") or {}
            if first.get("status") == "waiting":
                break
            await asyncio.sleep(0.25)
        assert first.get("status") == "waiting", first
        first = first["task_id"]
        r = aioredis.from_url(REDIS_URL)
        # the state the crash left: result stored, status completed, no event sent
        await r.hset(sh.get_task_key(first, wf).encode(), mapping={b"status": b"completed", b"result": b'"stored"'})
        # ... and the task's message delivered again
        await r.xadd(sh.get_stream_key("task:ready", wf).encode(), {
            b"workflow_id": wf.encode(), b"task_id": first.encode(),
            b"task": json.dumps({"id": first, "workflow_id": wf, "name": "first"}).encode(),
            b"timestamp": b"2026-01-01T00:00:00"})
        await r.aclose()
        status, tasks = await finish(c, wf, timeout=30)
    assert status == "completed" and tasks["after"]["status"] == "completed"
    assert tasks["after"]["result"] == "stored"


@pytest.mark.asyncio
async def test_a_counted_completion_whose_dependents_were_not_released_releases_them():
    """The DependencyWorker counted a completion, then died (or raised) before
    releasing its dependents; the message is delivered again. It used to be
    skipped as a duplicate - the dependents never started, the run failed as
    a zombie. Now counting is atomic and the release runs again."""
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    from gleitzeit.core.sharding import default_sharding as sh

    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "counted-not-released", "tasks": [
            sig("first", "signal/wait", signal_name="never-sent-counted", timeout=120),
            py("after", "result = inputs['first']", deps=["first"])]})).workflow_id
        for _ in range(120):
            first = (await _tasks(c, wf)).get("first") or {}
            if first.get("status") == "waiting":
                break
            await asyncio.sleep(0.25)
        assert first.get("status") == "waiting", first
        first = first["task_id"]
        r = aioredis.from_url(REDIS_URL)
        # what the crash left: completed, stored, counted - dependents not released
        await r.hset(sh.get_task_key(first, wf).encode(), mapping={b"status": b"completed", b"result": b'"counted"'})
        await r.sadd(sh.get_workflow_key("tasks:completed", wf).encode(), first.encode())
        state = sh.get_workflow_key("state", wf).encode()
        await r.hincrby(state, b"completed_tasks", 1)
        await r.hincrby(state, b"waiting_tasks", -1)
        # ... and its completion delivered again
        await r.xadd(sh.get_stream_key("task:completed", wf).encode(), {
            b"workflow_id": wf.encode(), b"task_id": first.encode(), b"result": b'"counted"',
            b"timestamp": b"2026-01-01T00:00:00"})
        status, tasks = await finish(c, wf, timeout=30)
        counters = await r.hmget(state, b"completed_tasks", b"waiting_tasks", b"running_tasks")
        await r.aclose()
    assert status == "completed" and tasks["after"]["result"] == "counted"
    assert [int(v or 0) for v in counters] == [2, 0, 0]          # counted once, nothing left in flight


@pytest.mark.asyncio
async def test_resume_evaluates_validations_again(tmp_path):
    """A task a validation stopped (on_failure: fail) must not run on a resume
    while the validation still fails - resume used to skip the check."""
    ran = tmp_path / "ran"
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "resume-validation", "tasks": [
            py("data", "result = {'v': 1}"),
            {"name": "check", "type": "validation", "method": "validation/evaluate", "depends_on": ["data"],
             "params": {"conditions": [{"expression": "v > 5", "name": "big"}], "mode": "all",
                        "on_failure": "fail", "context": {"v": "${data.v}"}}},
            py("guarded", f"import pathlib\npathlib.Path({str(ran)!r}).write_text('x')\nresult = 1",
               deps=["check"])]})).workflow_id
        await _wait_status(c, wf, "failed")
        guarded = (await _tasks(c, wf))["guarded"]
        assert guarded["status"] == "failed"
        response = await c.retry_workflow(wf)
        assert guarded["task_id"] in response["retried_tasks"]
        # resumed, the validation is checked again and fails the task again at
        # once (too fast to watch the run leave "failed"), so wait and look
        await asyncio.sleep(4)
        status, tasks = await finish(c, wf, timeout=20)
    assert status == "failed" and tasks["guarded"]["status"] == "failed"
    assert not ran.exists()                     # it used to run on the resume
    assert tasks["guarded"]["error"] == "Validation 'check' failed"   # its name, not its UUID


@pytest.mark.asyncio
async def test_in_flight_counters_follow_the_tasks():
    """running / waiting / scheduled count what is in flight, and return to 0.
    (A timer stayed in scheduled_tasks, a signal task in waiting_tasks, and
    signal/send counted as waiting.)"""
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    from gleitzeit.core.sharding import default_sharding as sh

    fields = [b"running_tasks", b"waiting_tasks", b"scheduled_tasks"]
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "counters", "tasks": [
            sig("wait", "signal/wait", signal_name="counter-go", timeout=30),
            py("slow", "import time; time.sleep(3); result = 1"),
            sig("send", "signal/send", ["slow"], signal_name="counter-go"),
            {"name": "nap", "type": "timer", "method": "timer/sleep", "depends_on": ["wait"],
             "params": {"duration": 1}}]})).workflow_id
        r = aioredis.from_url(REDIS_URL)
        state_key = sh.get_workflow_key("state", wf).encode()
        await asyncio.sleep(1.5)
        during = [int(v or 0) for v in await r.hmget(state_key, fields)]
        status, _ = await finish(c, wf, timeout=30)
        after = [int(v or 0) for v in await r.hmget(state_key, fields)]
        await r.aclose()
    assert during == [1, 1, 0]          # slow running, wait waiting, nothing scheduled yet
    assert status == "completed" and after == [0, 0, 0]


@pytest.mark.asyncio
async def test_finished_runs_and_tasks_cannot_be_cancelled():
    status, tasks = await run([py("x", "result = 1")])
    assert status == "completed"
    async with GleitzeitClient(API_URL) as c:
        with pytest.raises(Exception, match="409"):
            await c._request("POST", f"/workflows/{tasks['x']['workflow_id']}/cancel")
        with pytest.raises(Exception, match="409"):
            await c._request("POST", f"/tasks/{tasks['x']['task_id']}/cancel")
        assert (await c.get_workflow_status(tasks["x"]["workflow_id"])).status == "completed"



@pytest.mark.asyncio
async def test_explicit_inputs_are_not_overwritten_by_a_dependency_of_the_same_name():
    status, tasks = await run([
        py("plan", "result = {'text': 'a\\nb'}"),
        {"name": "use", "type": "python", "depends_on": ["plan", "other"],
         "params": {"inputs": {"plan": "${plan.text}"}, "code": "result = [inputs['plan'], inputs['other']]"}},
        py("other", "result = 2"),
    ])
    assert status == "completed"
    assert tasks["use"]["result"] == ["a\nb", 2]     # the author's value; other dependencies still injected


@pytest.mark.asyncio
async def test_a_timeout_names_the_task():
    status, tasks = await run([{"name": "slow", "type": "shell", "timeout": 1,
                                "params": {"command": "sleep", "args": ["5"]}}], timeout=60)
    assert status == "failed"
    assert "Task slow timed out after 1s" in tasks["slow"]["error"]


@pytest.mark.asyncio
async def test_a_slow_task_does_not_hold_up_others():
    """Workers keep up to max_concurrent tasks running and take new ones as
    slots free up - they used to read a batch and wait for all of it, so one
    slow task held back every task behind it."""
    import time as _time
    async with GleitzeitClient(API_URL) as c:
        start = _time.time()
        wf = (await c.submit_workflow({"name": "no-head-of-line", "tasks": [
            py("slow1", "import time; time.sleep(10); result = time.time()"),
            py("slow2", "import time; time.sleep(10); result = time.time()"),
            py("a", "result = 1"), py("b", "result = 2", deps=["a"]),
            py("c", "result = 3", deps=["b"]), py("d", "import time; result = time.time()", deps=["c"]),
        ]})).workflow_id
        status, tasks = await finish(c, wf, timeout=60)
    assert status == "completed"
    # the chain finished before the slow tasks - not "within 5 s", which a
    # loaded machine (the suite with -n 8) did not always keep
    assert tasks["d"]["result"] < min(tasks["slow1"]["result"], tasks["slow2"]["result"])


async def test_a_task_that_has_not_started_is_pending_not_unknown():
    """GET /tasks/{id} of a task that waits (not dispatched yet) said 404 "Task
    not found" - client.wait_for_task failed when the server was busy."""
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "pending-task", "tasks": [
            sig("gate", "signal/wait", signal_name="never-sent", timeout=60),
            py("after", "result = 1", ["gate"])]})).workflow_id
        try:
            for _ in range(40):
                tasks = {t["name"]: t for t in await c.get_workflow_tasks(wf)}
                if "after" in tasks:
                    break
                await asyncio.sleep(0.25)
            state = await c._request("GET", f"/tasks/{tasks['after']['task_id']}")
            assert state["state"]["status"] == "pending" and state["workflow_id"] == wf
        finally:
            await c.cancel_workflow(wf)
