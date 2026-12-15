"""Independent 3b0d1c715 functional checks. Serial, disposable stack only."""
import asyncio
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from redis.exceptions import TimeoutError as RedisTimeout

if not os.environ.get("TEST_STACK_ID") or not os.environ.get("REDIS_URL"):
    raise RuntimeError("Run via scripts/test_stack.sh")

import test_a2_redis_paths as paths
from test_auditor2_progress import (
    REDIS_URL, TEST_DB, redis, sh, TaskExecutionWorker, TaskStatus, TaskResult,
    worker, register, signals, SignalWorker, sweep, state,
)
from test_signal_upgrade import _v059
from gleitzeit.core import evidence, fingerprint, blobs


@pytest.mark.redis
@pytest.mark.parametrize("cut", ["acquire", "release"])
@pytest.mark.parametrize("lost", [False, True])
async def test_adjacent_reply(monkeypatch, cut, lost):
    """Use the original cancellation and HTTP observation exactly as in GPT-104."""
    # A missing release may leave a lease. Keep each variant on a fresh isolated database.
    monkeypatch.setattr(paths, "TEST_DB", 5 + 2 * int(lost) + int(cut == "release"))
    client = paths.redis.Redis
    real_eval, real_zrem = client.eval, client.zrem
    seen = []

    async def evaluate(self, script, *args, **kwargs):
        result = await real_eval(self, script, *args, **kwargs)
        if script == paths.concurrency._ACQUIRE and result == 0:
            seen.append("waiting")
        if script == paths.concurrency._ACQUIRE and result == 1 and "waiting" in seen:
            seen.append("granted")
            if lost and cut == "acquire":
                raise RedisTimeout("lost successful shared-slot reply")
        if script == paths.concurrency._START and result == 0:
            seen.append("refused")
        return result

    async def release(self, key, *args, **kwargs):
        result = await real_zrem(self, key, *args, **kwargs)
        if result == 1 and "refused" in seen:
            seen.append("returned")
            if lost and cut == "release":
                raise RedisTimeout("lost reply after slot was returned")
        return result

    monkeypatch.setattr(client, "eval", evaluate)
    monkeypatch.setattr(client, "zrem", release)
    try:
        await paths.test_cancel_at_queue_boundary("after-queue")
    finally:
        print("decision steps", cut, lost, seen)
        assert seen.count("granted") == 1
        if cut == "release":
            assert seen.count("returned") == 1


async def wait(r, wf, task, name, seconds=None, older=False):
    tw = worker(TaskExecutionWorker, "task_execution", r)
    if older:
        spec = importlib.util.spec_from_file_location("gleitzeit.workers._old_registration",
            Path(__file__).with_name("old_registration.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        tw = worker(mod.TaskExecutionWorker, "task_execution", r)
    await tw.emit_task_waiting(task, wf, TaskResult(task_id=task, status=TaskStatus.WAITING,
        metadata={"signal_type": "wait", "signal_names": [name], "timeout": seconds}))


async def expire(r, wf):
    key = f"signal:registry:{wf}:wanted"
    assert await r.exists(key)
    for _ in range(80):
        if not await r.exists(key):
            return
        await asyncio.sleep(.035)
    pytest.fail("fixture did not expire")


@pytest.mark.redis
@pytest.mark.parametrize("case", ["ordinary", "both-old", "still-live", "at-999", "at-1000"])
async def test_old_payload(case):
    """By the first wanted delivery both messages are visible inside 1,000."""
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    wf = "workflow-up2-" + case
    old = _v059()
    stream = sh.get_workflow_key("signals", wf)
    try:
        await r.hset(sh.get_workflow_key("state", wf), "status", "running")
        sw = worker(SignalWorker, "signal", r)
        prefix = int(case[3:]) if case.startswith("at-") else 0
        if prefix:
            # One prefix name is consumed twice before the target gets any waiter.
            for j in range(prefix):
                await old.deliver(r, wf, "other", {"seq": j}, registry_ttl=180)
        a = await old.deliver(r, wf, "wanted", {"seq": 1},
                              registry_ttl=120 if case == "still-live" else 1)
        if case != "still-live":
            await expire(r, wf)
        b = await (old if case == "both-old" else signals).deliver(
            r, wf, "wanted", {"seq": 2}, registry_ttl=120)
        if prefix:
            for j in range(2):
                task = "take-" + str(j)
                await wait(r, wf, task, "other")
                await sweep(sw)
                assert await state(r, wf, task) == b"completed"
        page = [mid.decode() for mid, _ in await r.xrange(stream, count=1000)]
        assert b in page and await r.exists(f"signal:registry:{wf}:wanted")
        await register(r, wf, "target")
        await sweep(sw)
        assert await state(r, wf, "target") == b"completed"
        seq = json.loads(await r.hget(sh.get_task_key("target", wf), "result"))["payload"]["seq"]
        print("upgrade", case, "old visible", a in page, "fresh index", page.index(b), "got", seq)
        assert seq == (1 if case == "still-live" else 2), "expired old entry delivered"
    finally:
        await r.aclose()


class Cut(Exception):
    pass


@pytest.mark.redis
@pytest.mark.parametrize("older,cut", [(True, "none"), (False, "index"), (True, "index"),
                                        (False, "before-event"), (False, "after-event")])
async def test_timeout_interruption(older, cut):
    wf = "workflow-hold-" + str(int(older)) + "-" + cut
    task = "target-" + str(int(older)) + "-" + cut
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    timeout = sh.get_global_key("signal:timeouts")
    settling = sh.get_global_key("signal:timeouts:settling")
    entry = f"{wf}:{task}"
    fail = sh.get_stream_key("task:failed", wf)
    hooks = []

    class Proxy:
        def __getattr__(self, attr):
            return getattr(r, attr)

        async def zrem(self, name, *members):
            removed = await r.zrem(name, *members)
            if cut == "index" and removed and entry.encode() in members:
                hooks.append(cut)
                raise Cut("after zrem")
            return removed

        async def xadd(self, name, *args, **kwargs):
            if name in (fail, fail.encode()) and cut == "before-event":
                hooks.append(cut)
                raise Cut("before failure notification")
            answer = await r.xadd(name, *args, **kwargs)
            if name in (fail, fail.encode()) and cut == "after-event":
                hooks.append(cut)
                raise Cut("after failure notification")
            return answer

    try:
        await r.hset(sh.get_workflow_key("state", wf), "status", "running")
        await wait(r, wf, task, "wanted", 1, older)
        deadline = await r.zscore(timeout, entry)
        backup = await r.hget(sh.get_signal_key("metadata", wf, task), "deadline")
        assert deadline is not None and (backup is None) == older
        await asyncio.sleep(max(0, deadline - time.time()) + .1)
        if cut != "none":
            await worker(SignalWorker, "signal", Proxy())._check_signal_timeouts()
            assert hooks == [cut] and await r.sismember(settling, entry)
            assert await r.zscore(timeout, entry) is None
        mid = await signals.deliver(r, wf, "wanted", {"late": True})
        delta = int(mid.split("-")[0]) / 1000 - deadline
        assert delta > .05
        sw = worker(SignalWorker, "signal", r)
        await sweep(sw)
        await sw._check_signal_timeouts()
        await sw._check_signal_timeouts()
        result = await state(r, wf, task)
        pending = await r.sismember(settling, entry)
        count = sum(d[b"task_id"] == task.encode() for _, d in await r.xrange(fail))
        print("settlement", older, cut, "delta", round(delta, 3), "status", result,
              "failure count", count, "outstanding", pending)
        assert result == b"failed", "late message beat old recorded timeout"
        assert not pending and count == 1, "failure notification lost or duplicated"
    finally:
        await r.aclose()


@pytest.mark.api
async def test_real_new_seal():
    from test_auditor2_inputs import GleitzeitClient, API_URL, submit, py
    from test_evidence_e2e import _wait_sealed
    from gleitzeit.core.archive import build_manifest
    r = redis.from_url(REDIS_URL)
    try:
        async with GleitzeitClient(API_URL) as c:
            doc = {"inner": [{"$blob": "sample", "$$blob": "literal", "revision": 1}]}
            wf, t = await submit(c, [py("doc", "result = " + repr(doc)), py(
                "analysis", "result = inputs['doc']['inner'][0]['revision'] * 2", deps=["doc"])])
            assert t["analysis"]["result"] == 2
            await _wait_sealed(r, wf, timeout=30)
            snapshot = await build_manifest(r, wf, events=False)
            env = snapshot["seals"][-1]["envelope"]
            ok = await evidence.verify(snapshot, live=r)
            altered = copy.deepcopy(snapshot)
            task = next(x for x in altered["tasks"] if x["key"] == "analysis")
            task["state"]["result"] = "9"
            changed = await evidence.verify(altered, live=r)
            print("new seal rules", env.get("input_fingerprint"), "verified", ok["verified"],
                  "differ", ok["inputs_differ"], "altered", changed["verified"])
            assert env["input_fingerprint"] == fingerprint.FORMAT
            assert ok["verified"] and not ok["inputs_differ"] and not changed["verified"]
    finally:
        await r.aclose()


def test_literal_keys():
    digest = blobs.digest_of(b"same")
    values = [{"$"*i + "blob": digest} for i in range(1, 21)]
    values.append({"$blob": digest, "run": "first"})
    for wrap in (lambda obj: obj, lambda obj: [{"nested": [obj]}]):
        def code(obj):
            return fingerprint.same_input({"inputs": {"doc": wrap(obj)}}, "python/v1")
        distinct = {code(v) for v in values}
        assert len(distinct) == len(values)
        assert code({"$blob": digest, "run": "second"}) == code(values[-1])


@pytest.mark.parametrize("env_case", ["explicit", "source", "installed"])
def test_collection_outside_ci(env_case):
    # All checks are collection-only, confined to the same test Docker network.
    env = dict(os.environ)
    for k in ("GITHUB_ACTIONS", "CI", "TEST_STACK_ID", "GLEITZEIT_REQUIRE_TEST_REDIS",
              "GLEITZEIT_TEST_INSTALLED"):
        env.pop(k, None)
    if env_case != "source":
        env["GLEITZEIT_TEST_INSTALLED"] = "1"
    if env_case == "explicit":
        env["GLEITZEIT_REQUIRE_TEST_REDIS"] = "1"
    assert env.get("REDIS_URL") == REDIS_URL
    p = subprocess.run([sys.executable, "-m", "pytest", "-n", "0", "-o", "pythonpath=",
        "--collect-only", "-q", "tests/test_auditor2_inputs.py"],
        env=env, text=True, capture_output=True, timeout=90)
    refused = "RuntimeError: Run in designated stack only" in p.stdout
    print("collection outside CI", env_case, "exit", p.returncode, "refused", refused)
    if env_case == "explicit":
        assert p.returncode == 0 and not refused
    else:
        assert p.returncode == 2 and refused, "no isolated Redis declaration outside CI"
