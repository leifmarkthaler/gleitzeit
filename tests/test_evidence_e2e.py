"""The evidence seal (docs/design/evidence.md) end to end - against a running
`gleitzeit serve`."""

import asyncio
import json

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
    assert env["seal_schema"] == 2 and env["canonicalization"] == "jcs-rfc8785" and env["merkle"] == "rfc6962-mth"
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
                checked = await _verify(c, wf)
                assert checked["verified"] and checked["chain_verified"]
                # the earlier seal against the snapshot kept before the run was reopened
                assert checked["earlier"] == [{"version": 1, "verified": True}]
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


async def _verify(c, wf, deep=False):
    return (await c._request("GET", f"/workflows/{wf}/history",
                             params={"verify": "true", "deep": "true" if deep else "false"}))["evidence"]


async def _sealed_run(c, r, tasks, name="evidence-verify"):
    wf = (await c.submit_workflow({"name": name, "tasks": tasks})).workflow_id
    assert (await finish(c, wf))[0] == "completed"
    await _wait_state(r, wf, "anchored")
    return wf


async def _task_key(r, wf, name):
    graph = await run_graph.load(r, wf)
    return sh.get_task_key(graph.id_of(name), wf).encode()


def test_verification_finds_and_names_what_changed():
    big = "x" * 200_000

    async def go():
        async with GleitzeitClient(API_URL) as c:
            r = aioredis.from_url(REDIS_URL)
            try:
                tasks = [py("a", "result = {'n': 1}"), py("b", "result = inputs['a']['n'] + 1", deps=["a"]),
                         py("large", f"result = {big!r}")]
                out = {}
                wf = await _sealed_run(c, r, tasks)
                out["clean"] = (await _verify(c, wf), await _verify(c, wf, deep=True), await _state(r, wf))

                wf = await _sealed_run(c, r, tasks)                  # a result changed afterwards
                await r.hset(await _task_key(r, wf, "b"), "result", "3")
                out["result"] = (await _verify(c, wf), await _state(r, wf))

                wf = await _sealed_run(c, r, tasks)                  # a dependency's result: b's input differs
                await r.hset(await _task_key(r, wf, "a"), "result", '{"n": 5}')
                out["input"] = await _verify(c, wf)

                wf = await _sealed_run(c, r, tasks)                  # the run's own outcome
                await r.hset(sh.get_workflow_key("state", wf).encode(), "status", "completed_with_warnings")
                out["run"] = await _verify(c, wf)

                # a blob's content under its old address - a value not in the run's result
                # (that one is read for the run's record, so even the standard check sees it)
                wf = await _sealed_run(c, r, tasks + [py("size", "result = len(inputs['large'])", deps=["large"])])
                ref = json.loads(await r.hget(await _task_key(r, wf, "large"), "result"))
                await r.set(f"{{shard:{sh.get_shard(wf)}}}:blob:{wf}:{ref['$blob']}".encode(), json.dumps("y" * 200_000))
                out["blob"] = (await _verify(c, wf), await _verify(c, wf, deep=True))

                wf = await _sealed_run(c, r, tasks)                  # a forged seal
                key = sh.get_workflow_key("seals", wf).encode()
                obj = json.loads(await r.lindex(key, 0))
                obj["envelope"]["evidence_root"] = "00" * 32
                await r.lset(key, 0, json.dumps(obj))
                out["seal"] = await _verify(c, wf)
                return out
            finally:
                await r.aclose()
    import json
    out = asyncio.run(go())
    standard, deep, state = out["clean"]
    assert standard["verified"] and deep["verified"] and standard["chain_verified"] and standard["anchored"]
    assert state["evidence_state"] == "verified" and state["evidence_checked_at"]
    result, state = out["result"]
    # b is a leaf: its result is part of the run's result - the run's record changes with it
    assert not result["verified"] and result["changed"] == ["(the run)", "b"] and state["evidence_state"] == "mismatch"
    assert "b" in out["input"]["inputs_differ"] and set(out["input"]["changed"]) >= {"a", "b"}
    assert out["run"]["changed"] == ["(the run)"]
    standard, deep = out["blob"]
    assert standard["verified"] and not deep["verified"] and "does not match its digest" in deep["problems"][0]
    assert not out["seal"]["chain_verified"] and not out["seal"]["verified"]


def test_an_archived_run_verifies_the_same_way():
    async def go():
        from gleitzeit.core.archive import archive_now, get_archive
        async with GleitzeitClient(API_URL) as c:
            r = aioredis.from_url(REDIS_URL)
            try:
                wf = await _sealed_run(c, r, [py("a", "result = 1"), py("b", "result = 2", deps=["a"])])
                live = await _verify(c, wf, deep=True)
                assert (await archive_now(r, get_archive(), [wf]))["archived"] == [wf]
                archived = await _verify(c, wf, deep=True)
                # tamper with the archive: a forged manifest (a result changed), the
                # run's pointer replaced to name it - the manifest is consistent with
                # its own digest; the seal is what finds the change
                from gleitzeit.core.archive import canonical_bytes, pointer_object
                archive = get_archive()
                manifest = await archive.get_run(wf)
                pointer = await archive.get_pointer(wf)
                manifest.pop("archived_at", None)
                for t in manifest["tasks"]:
                    if t["key"] == "b":
                        t["state"]["result"] = 99
                forged = await archive.put_manifest(canonical_bytes(manifest))
                await archive.store.delete(pointer_object(wf))
                await archive.store.create(pointer_object(wf), canonical_bytes({**pointer, "manifest": forged}))
                tampered = await _verify(c, wf)
                # the manifest's bytes changed in place: not read at all (its digest)
                await archive.store.put(f"manifests/sha256/{forged[7:]}.json", b'{"workflow_id": "x"}')
                with pytest.raises(Exception, match="does not match its digest|missing"):
                    await archive.get_run(wf)
                return live, archived, tampered
            finally:
                await r.aclose()
    live, archived, tampered = asyncio.run(go())
    assert live["verified"] and archived["verified"] and archived["anchored"]
    assert not tampered["verified"] and tampered["changed"] == ["(the run)", "b"]


def test_a_sealed_run_is_not_reopened_without_its_snapshot(monkeypatch):
    """Failure policy: the snapshot cannot be stored - the retry is refused and
    the run stays as it was."""
    async def go():
        from gleitzeit.core import archive as A
        from gleitzeit.core.workflow_state import SnapshotError, request_resume
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "evidence-no-snapshot", "tasks": [
                py("boom", "raise ValueError('no')", retry={"max_attempts": 1})]})).workflow_id
            assert (await finish(c, wf))[0] == "failed"
        r = aioredis.from_url(REDIS_URL)
        try:
            await _wait_sealed(r, wf)

            class Broken:
                async def put_snapshot(self, *a, **k):
                    raise OSError("the store is down")
            monkeypatch.setattr(A, "get_archive", lambda *a, **k: Broken())
            with pytest.raises(SnapshotError, match="not reopened"):
                await request_resume(r, wf)
            return (await _state(r, wf))["status"]
        finally:
            await r.aclose()
    assert asyncio.run(go()) == "failed"


def test_a_run_whose_evidence_does_not_match_is_not_archived():
    async def go():
        from gleitzeit.core.archive import archive_now, get_archive
        async with GleitzeitClient(API_URL) as c:
            r = aioredis.from_url(REDIS_URL)
            try:
                wf = await _sealed_run(c, r, [py("a", "result = 1"), py("b", "result = 2", deps=["a"])])
                await r.hset(await _task_key(r, wf, "a"), "result", "7")
                done = await archive_now(r, get_archive(), [wf])
                return wf, done, await _state(r, wf)
            finally:
                await r.aclose()
    wf, done, state = asyncio.run(go())
    assert done["archived"] == [] and "does not match its seal" in done["skipped"][wf]
    assert state["evidence_state"] == "mismatch" and state["status"] == "completed"     # still in Redis


def test_an_unsealed_finished_run_is_sealed_retrospectively():
    async def go():
        from gleitzeit.core import evidence
        async with GleitzeitClient(API_URL) as c:
            r = aioredis.from_url(REDIS_URL)
            try:
                from gleitzeit.core.archive import get_archive, seal_object
                wf = await _sealed_run(c, r, [py("a", "result = 1")])
                # as a run from before 0.5.5: no seal, no generation - nor one in the archive
                await r.delete(sh.get_workflow_key("seals", wf).encode())
                await r.hdel(sh.get_workflow_key("state", wf).encode(), "evidence_seal", "evidence_version",
                             "sealed_generation", "finish_generation", "evidence_state", "sealed_at", "anchored_at")
                archive = get_archive()
                await archive.store.delete(seal_object(wf, 1))
                count = await evidence.seal_backlog(r, min_age_s=0, limit=10_000, archive=archive)
                return count, await evidence.seals(r, wf)
            finally:
                await r.aclose()
    count, all_seals = asyncio.run(go())
    assert count >= 1 and len(all_seals) == 1 and all_seals[0]["envelope"]["retrospective"] is True


def test_deleted_seals_are_found_against_the_archive_and_never_sealed_again():
    """Deleting a run's seals in Redis - all of them, or only the latest - is
    found against the archive's copies; the backlog does not seal the run
    again (that would replace the evidence): it marks it mismatch."""
    async def go():
        from gleitzeit.core import evidence
        from gleitzeit.core.archive import get_archive
        async with GleitzeitClient(API_URL) as c:
            r = aioredis.from_url(REDIS_URL)
            try:
                out = {}
                wf = await _sealed_run(c, r, [py("a", "result = 1")])
                await r.delete(sh.get_workflow_key("seals", wf).encode())       # the list only
                out["list"] = await _verify(c, wf)

                wf = await _sealed_run(c, r, [py("a", "result = 2")])           # and every trace in the state
                await r.delete(sh.get_workflow_key("seals", wf).encode())
                await r.hdel(sh.get_workflow_key("state", wf).encode(), "evidence_seal", "evidence_version",
                             "sealed_generation", "evidence_state", "sealed_at", "anchored_at")
                await evidence.seal_backlog(r, min_age_s=0, limit=10_000, archive=get_archive())
                out["backlog"] = (await evidence.seals(r, wf), await _state(r, wf), await _verify(c, wf))
                return out
            finally:
                await r.aclose()
    out = asyncio.run(go())
    assert out["list"]["verified"] is False and "deleted" in out["list"]["problems"][0]
    seals, state, verified = out["backlog"]
    assert seals == [] and state["evidence_state"] == "mismatch" and "archive" in state["evidence_problem"]
    assert verified["verified"] is False


def test_the_seal_binds_the_definition_that_ran_and_its_history():
    """Audit 0.5.6, V1-V3: a task's method changed in the stored definition
    still verified - the record covered its parameters only, and a process
    that had the graph cached never read the change; the history cut back
    (its last commits dropped) verified too."""
    import json

    async def go():
        async with GleitzeitClient(API_URL) as c:
            r = aioredis.from_url(REDIS_URL)
            try:
                out = {}
                tasks = [py("a", "result = 1"), py("b", "result = inputs['a'] + 1", deps=["a"])]
                wf = await _sealed_run(c, r, tasks)
                assert (await _verify(c, wf))["verified"]
                await c.get_workflow_tasks(wf)                          # the API has the graph cached now
                data_key = sh.get_workflow_key("data", wf).encode()
                definition = json.loads(await r.hget(data_key, "workflow"))
                definition["tasks"][1]["method"] = "python/elsewhere"   # same parameters, another method
                await r.hset(data_key, "workflow", json.dumps(definition))
                out["method"] = await _verify(c, wf)

                wf = await _sealed_run(c, r, [py("items", "result = [1, 2]"),
                                              {"name": "each", "type": "python", "depends_on": ["items"],
                                               "map": "${items}", "params": {"code": "result = 1"}}])
                from gleitzeit.core.commits import commits_key
                commits = commits_key(wf)
                assert await r.llen(commits) >= 2                       # v0 and the map's expansion
                await r.rpop(commits)                                   # the expansion dropped
                head = await r.lindex(commits, -1)
                await r.hset(sh.get_workflow_key("state", wf).encode(), "graph_head", head)
                out["cut"] = await _verify(c, wf)
                return out
            finally:
                await r.aclose()
    out = asyncio.run(go())
    method = out["method"]
    assert not method["verified"] and "b" in method["changed"]
    assert any("is not the one in the run's history" in p and "b" in p for p in method["problems"]), method
    cut = out["cut"]
    assert not cut["verified"]
    assert any("history does not end where the latest seal says" in p for p in cut["problems"]), cut


def test_deleted_or_cut_seals_are_found_without_an_archive_too():
    """V03 (adversarial audit): without the archive to compare with, a run whose
    seals were deleted read as "not sealed yet", and one cut back to an earlier
    seal verified - though its state still names the seal it had."""
    async def go():
        from gleitzeit.core import evidence
        from gleitzeit.core.archive import build_manifest
        async with GleitzeitClient(API_URL) as c:
            r = aioredis.from_url(REDIS_URL)
            try:
                wf = await _sealed_run(c, r, [py("a", "result = 1")])
                await r.delete(sh.get_workflow_key("seals", wf).encode())
                deleted = await evidence.verify(await build_manifest(r, wf, events=False), live=r, archive=None)
                wf = await _sealed_run(c, r, [py("a", "result = 2")])
                # a second seal recorded in the state, the list holding only the first
                await r.hset(sh.get_workflow_key("state", wf).encode(), mapping={
                    "evidence_version": "2", "evidence_seal": "sha256:" + "ab" * 32})
                cut = await evidence.verify(await build_manifest(r, wf, events=False), live=r, archive=None)
                return deleted, cut
            finally:
                await r.aclose()
    deleted, cut = asyncio.run(go())
    assert deleted["verified"] is False and "seal" in deleted["problems"][0]
    assert cut["verified"] is False and any("seal 2" in p for p in cut["problems"]), cut


def test_an_older_seal_says_which_checks_it_does_not_have():
    """V07 (adversarial audit): a seal made before 0.5.7 (schema 1, no node in a
    task's record) verified with fewer checks - a task's changed definition is
    not found - and the answer looked the same as for a current seal."""
    async def go():
        from gleitzeit.core import evidence
        from gleitzeit.core.archive import build_manifest
        async with GleitzeitClient(API_URL) as c:
            r = aioredis.from_url(REDIS_URL)
            try:
                wf = await _sealed_run(c, r, [py("a", "result = 1")])
                manifest = await build_manifest(r, wf, events=False)
                current = await evidence.verify(manifest, live=r, archive=None)
                # the same run under a schema-1 seal, as 0.5.5/0.5.6 made it
                run_rec, task_recs = await evidence.records_of(manifest, blobs=r, schema=1)
                root, leaves = evidence.root_of(run_rec, task_recs)
                env = {**manifest["seals"][0]["envelope"], "seal_schema": 1, "evidence_root": root}
                env.pop("graph_head")
                old = {"envelope": env, "seal": evidence.seal_hash(env), "leaves": leaves}
                legacy = {**manifest, "seals": [old],
                          "state": {**manifest["state"], "evidence_seal": old["seal"]}}
                return current, await evidence.verify(legacy, live=r, archive=None)
            finally:
                await r.aclose()
    current, legacy = asyncio.run(go())
    assert current["verified"] and current["seal_schema"] == 2 and current["limitations"] == []
    assert legacy["verified"] and legacy["seal_schema"] == 1                # verifies as it was made
    assert any("schema 1" in x for x in legacy["limitations"])              # and says what it lacks
    assert any("history" in x for x in legacy["limitations"])


def test_replays_leave_the_original_evidence_as_it_was():
    """R08 (adversarial audit): replays - modified definitions, from a task, from
    a version - change nothing of the original: its graph head, evidence root
    and seal stay, and it still verifies."""
    async def go():
        from gleitzeit.core import evidence
        from gleitzeit.core.archive import build_manifest
        async with GleitzeitClient(API_URL) as c:
            r = aioredis.from_url(REDIS_URL)
            try:
                tasks = [py("a", "result = 1"), py("b", "result = inputs['a'] + 1", deps=["a"])]
                wf = await _sealed_run(c, r, tasks, name="original-r08")
                before = await build_manifest(r, wf, events=False)
                seal = before["seals"][-1]
                head = (before.get("graph") or {}).get("commits", [None])[-1]
                for request in ({"workflow": {"name": "x", "tasks": [py("a", "result = 5"), tasks[1]]}},
                                {"from_task": "b"}, {}):
                    replay = await c.replay_workflow(wf, **request)
                    assert (await finish(c, replay["workflow_id"]))[0] == "completed"
                after = await build_manifest(r, wf, events=False)
                check = await evidence.verify(after, live=r, archive=None)
                return seal, head, after, check
            finally:
                await r.aclose()
    seal, head, after, check = asyncio.run(go())
    assert after["seals"][-1] == seal and len(after["seals"]) == 1
    assert after["graph"]["commits"][-1] == head
    assert check["verified"] is True and check["seal"] == seal["seal"]
    assert len(after["lineage"]["replays"]) == 3


def test_evidence_and_structure_are_verified_independently():
    """V01 (adversarial audit): a changed result fails the evidence check while
    the run's history (its structure) still verifies - the two answers are
    separate."""
    async def go():
        from gleitzeit.core import commits, evidence
        from gleitzeit.core.archive import build_manifest
        async with GleitzeitClient(API_URL) as c:
            r = aioredis.from_url(REDIS_URL)
            try:
                wf = await _sealed_run(c, r, [py("a", "result = 1"), py("b", "result = 2", deps=["a"])],
                                       name="v01")
                await r.hset(await _task_key(r, wf, "b"), "result", "99")       # content changed
                manifest = await build_manifest(r, wf, events=False)
                return (await evidence.verify(manifest, live=r, archive=None),
                        await commits.verify_chain(r, wf))
            finally:
                await r.aclose()
    check, chain_problems = asyncio.run(go())
    assert check["verified"] is False and "b" in check["changed"]
    assert check["chain_verified"] is True                                       # the seals themselves fine
    assert chain_problems == []                                                  # the history verifies


def test_seals_rewritten_with_their_record_escape_detection_without_an_archive():
    """V03 negative control (documented limitation, docs/guarantees.md): whoever
    can write Redis can replace the seals and the run's record of them
    consistently; without an independently kept archive copy verification does
    not find it. Kept as a test so the documentation stays true."""
    async def go():
        from gleitzeit.core import evidence
        from gleitzeit.core.archive import build_manifest
        async with GleitzeitClient(API_URL) as c:
            r = aioredis.from_url(REDIS_URL)
            try:
                wf = await _sealed_run(c, r, [py("a", "result = 1")], name="v03-limit")
                await r.hset(await _task_key(r, wf, "a"), "result", "42")       # the change to hide
                manifest = await build_manifest(r, wf, events=False)
                run_rec, task_recs = await evidence.records_of(manifest, blobs=r)
                root, leaves = evidence.root_of(run_rec, task_recs)
                env = {**manifest["seals"][0]["envelope"], "evidence_root": root}
                forged = {**manifest["seals"][0], "envelope": env, "seal": evidence.seal_hash(env), "leaves": leaves}
                await r.delete(sh.get_workflow_key("seals", wf))
                await r.rpush(sh.get_workflow_key("seals", wf), json.dumps(forged))
                await r.hset(sh.get_workflow_key("state", wf), "evidence_seal", forged["seal"])
                return await evidence.verify(await build_manifest(r, wf, events=False), live=r, archive=None)
            finally:
                await r.aclose()
    check = asyncio.run(go())
    assert check["verified"] is True                    # not found: the limit the documentation states
