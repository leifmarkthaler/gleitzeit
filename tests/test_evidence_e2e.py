"""The evidence seal (docs/design/evidence.md) end to end - against a running
`gleitzeit serve`."""

import asyncio

import pytest
import redis.asyncio as aioredis

from conftest import API_URL, REDIS_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core import fingerprint, run_graph
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.task_record import get_attempts
from test_e2e import finish, py

pytestmark = pytest.mark.api


def test_each_attempt_records_its_input_and_it_matches_the_reconstruction():
    """The execution worker hashes what the handler is given (parameters, then
    the files it reads); reconstructed from the run's records the fingerprint
    is the same - for plain tasks, a task reading another's files, and one
    whose input is a large value (a blob reference, by digest)."""
    big = "x" * 200_000

    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "evidence-input", "tasks": [
                py("load", "result = {'n': 3}"),
                py("double", "result = inputs['load']['n'] * 2", deps=["load"]),
                py("write", "import os\nopen(os.path.join(output_dir, 'a.txt'), 'w').write('hello')\nresult = 1"),
                {"name": "read", "type": "python", "depends_on": ["write"],
                 "params": {"files": ["write/*.txt"], "code": "result = open(input_files[0]).read()"}},
                py("large", f"result = {big!r}"),
                {"name": "size", "type": "shell", "depends_on": ["large"],
                 "params": {"command": "sh", "args": ["-c", "wc -c"], "stdin": "${large}"}},
            ]})).workflow_id
            status, _ = await finish(c, wf)
            assert status == "completed"
        r = aioredis.from_url(REDIS_URL)
        try:
            graph = await run_graph.load(r, wf)
            out = {}
            for node in graph.tasks:
                state = {k.decode(): v.decode() for k, v in
                         (await r.hgetall(sh.get_task_key(node["id"], wf).encode())).items()}
                recorded = [a.get("input_fingerprint") for a in await get_attempts(r, wf, node["id"])]
                out[node["key"]] = (recorded, await fingerprint.recorded(r, wf, node, state))
            return out
        finally:
            await r.aclose()
    out = asyncio.run(go())
    for key, (recorded, reconstructed) in out.items():
        assert recorded and recorded[-1], f"{key}: no fingerprint recorded"
        assert recorded[-1] == reconstructed, f"{key}: recorded {recorded[-1]} != reconstructed {reconstructed}"


async def _state(r, wf):
    return {k.decode(): v.decode() for k, v in (await r.hgetall(sh.get_workflow_key("state", wf).encode())).items()}


async def _wait_sealed(r, wf, version=1, timeout=90):
    for _ in range(timeout * 4):
        st = await _state(r, wf)
        if st.get("evidence_state") in ("sealed", "anchored", "verified") and \
                int(st.get("evidence_version") or 0) >= version:          # anchoring follows within ms
            return st
        await asyncio.sleep(0.25)
    raise AssertionError(f"{wf} not sealed (v{version}): {await _state(r, wf)}")


async def _recomputed_root(r, wf):
    from gleitzeit.core import evidence
    from gleitzeit.core.archive import build_manifest
    run_rec, tasks = await evidence.records_of(await build_manifest(r, wf, events=False), blobs=r)
    return evidence.root_of(run_rec, tasks)[0]


def test_a_finished_run_is_sealed_and_its_root_recomputes():
    async def go():
        from gleitzeit.core import evidence
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "evidence-seal", "tasks": [
                py("a", "result = 1"), py("b", "result = inputs['a'] + 1", deps=["a"])]})).workflow_id
            assert (await finish(c, wf))[0] == "completed"
        r = aioredis.from_url(REDIS_URL)
        try:
            st = await _wait_sealed(r, wf)
            [obj] = await evidence.seals(r, wf)
            return st, obj, await _recomputed_root(r, wf)
        finally:
            await r.aclose()
    st, obj, root = asyncio.run(go())
    env = obj["envelope"]
    assert env["seal_schema"] == 1 and env["canonicalization"] == "jcs-rfc8785" and env["merkle"] == "rfc6962-mth"
    assert env["version"] == 1 and env["previous"] is None and env["tasks"] == 2 and env["graph_head"]
    assert env["evidence_root"] == root                                   # deterministic
    assert st["evidence_seal"] == obj["seal"] and set(obj["leaves"]) >= {"run"}
    from gleitzeit.core import evidence
    assert evidence.seal_hash(env) == obj["seal"]                         # the rules are inside the hash
    assert evidence.seal_hash({**env, "merkle": "other"}) != obj["seal"]


def test_a_run_that_failed_fast_is_sealed_once_its_running_sibling_settled():
    """The run is failed at once while a sibling still runs and then writes its
    result: the seal waits for it - else that write would look like a change."""
    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "evidence-settle", "tasks": [
                py("boom", "raise ValueError('no')", retry={"max_attempts": 1}),
                py("slow", "import time; time.sleep(4); result = 2")]})).workflow_id
            assert (await finish(c, wf))[0] == "failed"
        r = aioredis.from_url(REDIS_URL)
        try:
            await _wait_sealed(r, wf)
            from gleitzeit.core import evidence
            [obj] = await evidence.seals(r, wf)
            await asyncio.sleep(1)
            return obj["envelope"]["evidence_root"], await _recomputed_root(r, wf)
        finally:
            await r.aclose()
    sealed, now = asyncio.run(go())
    assert sealed == now


def test_two_sealers_of_one_finish_commit_one_seal():
    async def go():
        from gleitzeit.core import evidence
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "evidence-race", "tasks": [py("a", "result = 1")]})).workflow_id
            assert (await finish(c, wf))[0] == "completed"
        r = aioredis.from_url(REDIS_URL)
        try:
            await _wait_sealed(r, wf)
            again = await asyncio.gather(evidence.seal(r, wf), evidence.seal(r, wf))
            return again, await evidence.seals(r, wf)
        finally:
            await r.aclose()
    again, all_seals = asyncio.run(go())
    assert [x["outcome"] for x in again] == ["already", "already"] and len(all_seals) == 1


def test_a_resumed_run_gets_a_second_seal_naming_the_first():
    async def go(tmp=None):
        from gleitzeit.core import evidence
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "evidence-resume", "tasks": [
                py("flaky", "import os\nif not os.path.exists('/tmp/gz-evidence-flag'):\n"
                            "    open('/tmp/gz-evidence-flag', 'w').write('1')\n    raise ValueError('first')\n"
                            "result = 1", retry={"max_attempts": 1})]})).workflow_id
            assert (await finish(c, wf))[0] == "failed"
            r = aioredis.from_url(REDIS_URL)
            try:
                await _wait_sealed(r, wf, 1)
                await c.retry_workflow(wf)
                for _ in range(80):                       # until the resume took effect
                    if getattr(await c.get_workflow_status(wf), "status", None) != "failed":
                        break
                    await asyncio.sleep(0.25)
                assert (await finish(c, wf))[0] == "completed"
                await _wait_sealed(r, wf, 2)
                return await evidence.seals(r, wf)
            finally:
                await r.aclose()
    import os
    if os.path.exists("/tmp/gz-evidence-flag"):
        os.remove("/tmp/gz-evidence-flag")
    try:
        s1, s2 = asyncio.run(go())
    finally:
        if os.path.exists("/tmp/gz-evidence-flag"):
            os.remove("/tmp/gz-evidence-flag")
    assert s2["envelope"]["previous"] == s1["seal"] and s2["envelope"]["version"] == 2
    assert s2["envelope"]["finish_generation"] > s1["envelope"]["finish_generation"]
    assert s1["envelope"]["evidence_root"] != s2["envelope"]["evidence_root"]


async def _wait_state(r, wf, state, timeout=90):
    for _ in range(timeout * 4):
        st = await _state(r, wf)
        if st.get("evidence_state") == state:
            return st
        await asyncio.sleep(0.25)
    raise AssertionError(f"{wf} never {state}: {await _state(r, wf)}")


def test_a_seal_is_anchored_in_the_archive_and_read_back():
    async def go():
        from gleitzeit.core import evidence
        from gleitzeit.core.archive import archive_now, get_archive
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "evidence-anchor", "tasks": [py("a", "result = 1")]})).workflow_id
            assert (await finish(c, wf))[0] == "completed"
        r = aioredis.from_url(REDIS_URL)
        try:
            st = await _wait_state(r, wf, "anchored")                 # sealed first, then anchored
            [obj] = await evidence.seals(r, wf)
            archive = get_archive()
            copy = await archive.get_seal(wf, 1)
            with pytest.raises(ValueError, match="other content"):        # write once
                await archive.put_seal(wf, 1, evidence.seal_bytes({**obj, "seal": "sha256:forged"}))
            done = await archive_now(r, archive, [wf])                   # archiving keeps the anchor
            manifest = await archive.get_run(wf)
            return st, obj, copy, done, manifest
        finally:
            await r.aclose()
    st, obj, copy, done, manifest = asyncio.run(go())
    from gleitzeit.core import evidence
    assert st["anchored_at"] and copy == evidence.seal_bytes(obj)
    assert done["archived"] and manifest["seals"][0]["seal"] == obj["seal"]
