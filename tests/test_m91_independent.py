"""Independent v0.5.9.1 gate checks. Disposable test stack only, serial."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

if not os.environ.get("TEST_STACK_ID") or not os.environ.get("REDIS_URL"):
    raise RuntimeError("Run via scripts/test_stack.sh")
from test_auditor2_inputs import API_URL, GleitzeitClient, blobs, fingerprint, finish, py, submit
from test_auditor2_progress import (
    REDIS_URL, TEST_DB, redis, sh, TaskExecutionWorker, TaskStatus, TaskResult,
    worker, register, signals, SignalWorker, sweep, state,
)


# Replaced with the owner's authorization (release register cdeb9e1, GPT-134): the former
# test_ci_collection[False] simulated a CI job without the test-Redis declaration and required it to
# collect; CI now declares it explicitly and nothing derives it implicitly. Two explicit controls,
# built from the job environment .github/workflows/ci.yml actually declares, replace it.
def _ci_job_env():
    import yaml
    jobs = yaml.safe_load(Path(".github/workflows/ci.yml").read_text())["jobs"]
    declared = {k: str(v) for job in jobs.values() for k, v in (job.get("env") or {}).items()}
    env = dict(os.environ)
    for k in ("GITHUB_ACTIONS", "CI", "TEST_STACK_ID", "GLEITZEIT_REQUIRE_TEST_REDIS",
              "GLEITZEIT_TEST_INSTALLED", "GLEITZEIT_ROCRATE_CACHE"):
        env.pop(k, None)
    for k, v in declared.items():
        if k in ("REDIS_URL", "GLEITZEIT_ROCRATE_CACHE"):
            continue          # keep the stack's isolated Redis; the cache is not needed to collect
        env[k] = v.replace("${{ github.run_id }}", "0").replace("${{ matrix.python }}", "3")
    return declared, env


def _collect_nine(env):
    files = sorted(str(p) for pat in ("test_a2_*.py", "test_auditor2_*.py")
                   for p in Path("tests").glob(pat))
    assert len(files) == 9
    return subprocess.run([sys.executable, "-m", "pytest", "-n", "0", "-o", "pythonpath=",
                           "--collect-only", "-q", *files], env=env, text=True,
                          capture_output=True, timeout=90)


def test_ci_declared_environment_collects():
    declared, env = _ci_job_env()
    assert declared.get("GLEITZEIT_REQUIRE_TEST_REDIS") == "1" and declared.get("TEST_STACK_ID")
    p = _collect_nine(env)
    print("CI's declared job environment: exit", p.returncode)
    assert p.returncode == 0 and "63 tests collected" in p.stdout


def test_an_undeclared_environment_is_refused():
    _, env = _ci_job_env()
    for k in ("GLEITZEIT_REQUIRE_TEST_REDIS", "TEST_STACK_ID"):
        env.pop(k, None)          # the installed package and REDIS_URL alone declare nothing
    p = _collect_nine(env)
    print("undeclared environment: exit", p.returncode)
    assert p.returncode == 2 and "RuntimeError" in p.stdout


@pytest.mark.api
@pytest.mark.parametrize("variant", ["other-digest", "large-content", "digest-only"])
async def test_blob_or_document(variant):
    # The source document crosses the real blob threshold. A later *small*
    # literal containing its digest has no 'run' and is ordinary user data.
    n = max(100000, blobs.THRESHOLD + 512)
    d = blobs.digest_of(json.dumps("x" * n).encode())
    obj = {"$blob": d if variant == "digest-only" else blobs.digest_of(b"other")}
    assert not blobs.is_ref(obj)
    def jobs(old):
        code = ("result = 'x' * %d" % n if old else
                "result = 'y' * %d" % n if variant == "large-content" else
                "result = " + repr(obj))
        return [py("doc", code), py("analysis",
            "v = inputs['doc']\nresult = 'object' if isinstance(v, dict) else v[:1]", deps=["doc"])]
    async with GleitzeitClient(API_URL) as c:
        src, a = await submit(c, jobs(True))
        p = await c.replay_workflow(src, workflow={"name": "audit-input", "tasks": jobs(False)})
        st, replayed = await finish(c, p["workflow_id"])
        _, fresh = await submit(c, jobs(False))
        expected = "y" if variant == "large-content" else "object"
        answers = [r["analysis"]["result"] for r in (a, replayed, fresh)]
        print("input", variant, "original/replay/fresh", answers, "check", p["check"])
        assert st == "completed" and answers[0] == "x" and answers[2] == expected
        if variant != "large-content":
            assert replayed["doc"]["result"] == fresh["doc"]["result"] == obj
        assert answers[1] == answers[2], "replay and a fresh execution disagree"


def test_file_and_blob_comparison():
    a, b = [blobs.digest_of(x) for x in (b"first", b"second")]
    def key(d, run):
        return fingerprint.same_input({"inputs": {"doc": {"$blob": d, "run": run}}}, "python/v1")
    assert key(a, "old") == key(a, "new") != key(b, "new")
    assert fingerprint.fingerprint({}, "python/v1", [("doc", "note", a)]) != \
           fingerprint.fingerprint({}, "python/v1", [("doc", "note", b)])


@pytest.mark.redis
@pytest.mark.parametrize("prior", [False, True])
async def test_upgrade_expiry(prior):
    # Load the v0.5.9 producer unchanged from a disposable copy of its Git blob.
    spec = importlib.util.spec_from_file_location("gleitzeit.core._prior_signals",
        Path(__file__).with_name("v059_signals.py"))
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    wf, name = "workflow-upgrade-" + str(int(prior)), "wanted"
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    try:
        await r.hset(sh.get_workflow_key("state", wf), "status", "running")
        sw = worker(SignalWorker, "signal", r)
        producer = old if prior else signals
        mid = await producer.deliver(r, wf, name, {"seq": 1}, registry_ttl=1)
        key = f"signal:registry:{wf}:{name}"
        assert mid and await r.exists(key)
        for _ in range(60):
            if not await r.exists(key):
                break
            await asyncio.sleep(.05)
        assert not await r.exists(key)
        await sweep(sw)
        assert await signals.deliver(r, wf, name, {"seq": 2}, registry_ttl=60)
        await register(r, wf, "late")
        await sweep(sw)
        result = json.loads(await r.hget(sh.get_task_key("late", wf), "result"))
        print("prior producer", prior, "sequence received", result["payload"]["seq"])
        assert result["payload"]["seq"] == 2, "expired payload crossed the upgrade"
    finally:
        await r.aclose()


@pytest.mark.redis
@pytest.mark.parametrize("mode", ["shared", "ordinary", "restart"])
async def test_recorded_deadline(mode):
    wf, t = "workflow-deadline-" + mode, "short"
    r = redis.from_url(REDIS_URL, db=TEST_DB)
    key = sh.get_global_key("signal:timeouts")
    try:
        await r.hset(sh.get_workflow_key("state", wf), "status", "running")
        tw = worker(TaskExecutionWorker, "task_execution", r)
        await tw.emit_task_waiting(t, wf, TaskResult(task_id=t, status=TaskStatus.WAITING,
            metadata={"signal_type": "wait", "signal_names": ["wanted"], "timeout": 1}))
        deadline = await r.zscore(key, f"{wf}:{t}")
        assert deadline is not None
        if mode == "shared":
            await register(r, wf, "other")
        await asyncio.sleep(max(0., deadline - time.time()) + .10)
        if mode == "restart":
            class Stop(Exception):
                pass
            class AfterRemove:
                def __getattr__(self, attr):
                    return getattr(r, attr)
                async def zrem(self, name, *members):
                    removed = await r.zrem(name, *members)
                    if removed and f"{wf}:{t}".encode() in members:
                        raise Stop("lost worker after deadline removal")
                    return removed
            await worker(SignalWorker, "signal", AfterRemove())._check_signal_timeouts()
            assert await r.zscore(key, f"{wf}:{t}") is None
            assert await state(r, wf, t) == b"waiting"
        mid = await signals.deliver(r, wf, "wanted", {"late": True})
        delta = int(mid.split("-")[0]) / 1000 - deadline
        assert delta > .05
        sw = worker(SignalWorker, "signal", r)
        await sweep(sw)
        await sw._check_signal_timeouts()
        print("delay", mode, "arrival past deadline", round(delta, 3), "outcome", await state(r, wf, t))
        if mode == "shared":
            assert await state(r, wf, "other") == b"completed"
        assert await state(r, wf, t) == b"failed", "late message beat the recorded timeout"
    finally:
        await r.aclose()


@pytest.mark.redis
@pytest.mark.parametrize("cut", ["before-queue", "after-queue"])
@pytest.mark.parametrize("lose", [False, True])
async def test_queue_reply(monkeypatch, cut, lose):
    """Call the intact regression and lose only a reply refusing to queue or start."""
    import test_a2_redis_paths as paths
    from redis.exceptions import TimeoutError as RedisTimeout
    original = paths.redis.Redis.eval
    target = paths.concurrency._QUEUE if cut == "before-queue" else paths.concurrency._START
    hits = []

    async def once(self, script, *args, **kwargs):
        result = await original(self, script, *args, **kwargs)
        if script == target and result == 0:
            hits.append(result)
            if lose:
                raise RedisTimeout("test cut after server returned refusal")
        return result

    monkeypatch.setattr(paths.redis.Redis, "eval", once)
    try:
        await paths.test_cancel_at_queue_boundary(cut)
    finally:
        print("slot cut", cut, "lost", lose, "refusal hook", hits)
        assert hits == [0]
