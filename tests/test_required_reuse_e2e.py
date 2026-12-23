"""Required reuse in a replay, through `gleitzeit serve` in the isolated stack.

A run of three moments, each a loop iteration: a routing task picks the agent for its moment from the
run's policy ("A", or "A>B@k": agent B from moment k on), and a structured model decision acts on
it. The model is a synthetic service on localhost:11434 - the stack's Ollama and the loopback hosted
endpoint `stack-hosted` - that counts every inference request. A branch replays the run with the
policy changed; loop iterations are numbered from 1.

What a branch with `require_reuse` gives, against an ordinary replay under the same change:
- the routing task may run (its input, the policy, changed) while the protected model step of the
  moments before the cut is reused - no request; the moments after the cut run;
- a protected model step whose input did change is refused before dispatch - zero requests from it
  - where the ordinary replay calls the model again;
- naming only the decision's final step is not enough: the model step runs first;
- evidence lost after the replay was accepted: refused, where the ordinary replay runs it;
- the original archived, a replay of a replay, a pause during the branch, an instance the branch
  never reaches, and the refusals decided at the request (nothing is submitted).
"""

import asyncio
import json

import aiohttp
import pytest
import redis.asyncio as aioredis

import gleitzeit as gz
from conftest import API_URL, REDIS_URL
from gleitzeit.client import GleitzeitClient
from pause_ready import cancel_after_failure, completed_while_paused, until_pausable_with
from gleitzeit.core import required_reuse
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.worker_registry import registry_key, register, unregister

from model_fakes import chat_reply, generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434

pytestmark = pytest.mark.api


def _auth():
    """The API token for direct HTTP requests (the client sends it itself)."""
    from gleitzeit.core.api_token import load_token
    return {"X-API-Key": load_token()}

FLAG = {"type": "object", "required": ["ok"], "additionalProperties": False,
        "properties": {"ok": {"type": "boolean"}}}
LOCAL, HOSTED = "ollama:qwen-synthetic:1b", "openai:stack-hosted/synthetic-model"
ROUTES = {"local": (LOCAL, "ollama"), "hosted": (HOSTED, "openai")}


@gz.task
def route(policy, moment):
    """The agent for this moment: "A", or "A>B@k" - B from moment k on ("A>B@2>C@3": C from 3)."""
    parts = policy.split(">")
    agent = parts[0]
    for step in parts[1:]:
        later, at = step.split("@")
        if moment >= int(at):
            agent = later
    return f"moment {moment}: act as agent {agent}"


@gz.task
def route_slowly(policy, moment):
    """The same routing, taking its time - a window after the replay was accepted."""
    import time as _time
    _time.sleep(4)
    parts = policy.split(">")
    agent = parts[0]
    for step in parts[1:]:
        later, at = step.split("@")
        if moment >= int(at):
            agent = later
    return f"moment {moment}: act as agent {agent}"


@gz.task
def setup(policy_family):
    return {"family": policy_family}


def moments(selector, policy, *, router=route, iterations=3):
    @gz.workflow
    def world():
        setup("synthetic", name="setup")
        gz.loop(lambda previous: gz.model_decision(selector, router(policy, gz.iteration, name="route"), FLAG,
                                                   options={"temperature": 0}, name="choice"),
                max_iterations=iterations, name="moments")
    return world


def answer(dialect, ok):
    content = json.dumps({"ok": ok})
    return generate_reply(content) if dialect == "ollama" else chat_reply(content)


def run_original(fake, selector, dialect, policy="A", iterations=3):
    fake.queue(dialect, *[answer(dialect, True) for _ in range(iterations)])
    run = moments(selector, policy, iterations=iterations).run(api_url=API_URL, timeout=180)
    assert run.ok, run.errors
    return run.workflow_id


async def _replay(parent, definition, **kwargs):
    async with GleitzeitClient(API_URL) as c:
        plan = await c.replay_workflow(parent, workflow=definition, **kwargs)
        status = (await c.wait_for_workflow(plan["workflow_id"], timeout=180)).status
        return plan, status


def replay(parent, definition, **kwargs):
    return asyncio.run(_replay(parent, definition, **kwargs))


async def _states(run_id):
    r = aioredis.from_url(REDIS_URL)
    try:
        out = {}
        async with GleitzeitClient(API_URL) as c:
            for t in await c.get_workflow_tasks(run_id):
                t = t if isinstance(t, dict) else t.__dict__
                h = await r.hgetall(sh.get_task_key(t["task_id"], run_id).encode())
                out[t["name"]] = {k.decode(): v.decode() for k, v in h.items()}
        return out
    finally:
        await r.aclose()


def states(run_id):
    return asyncio.run(_states(run_id))


def summary(run_id):
    async def go():
        async with GleitzeitClient(API_URL) as c:
            return await c.get_required_reuse(run_id)
    return asyncio.run(go())


def definition(selector, policy, **kw):
    return moments(selector, policy, **kw).to_dict()


def requests_since(fake, before):
    return len(fake.inference()) - before


# --------------------------------------------------------------------------- the server says so

def test_the_server_lists_the_feature():
    async def go():
        async with aiohttp.ClientSession(headers=_auth()) as s:
            async with s.get(f"{API_URL}/system/features") as resp:
                assert resp.status == 200
                return await resp.json()
    assert required_reuse.FEATURE in asyncio.run(go())["features"]


# --------------------------------------------------------------------------- the branch

@pytest.mark.parametrize("route_name", sorted(ROUTES))
def test_a_protected_branch_reuses_the_moment_before_the_cut_and_runs_the_rest(ollama, route_name):
    """1+3 split, branch after global moment 2: in run 2 the cut lies after its first moment."""
    selector, dialect = ROUTES[route_name]
    parent = run_original(ollama, selector, dialect)
    before = len(ollama.inference())
    ollama.queue(dialect, answer(dialect, False), answer(dialect, False))
    plan, status = replay(parent, definition(selector, "A>B@2"), require_reuse=["choice_model#1"])
    assert status == "completed"
    assert plan["require_reuse"] == ["choice_model#1"]
    assert requests_since(ollama, before) == 2                  # moments 2 and 3 only
    s = states(plan["workflow_id"])
    model1 = s["choice_model#1"]
    assert model1["status"] == "completed" and model1["reused_from"].startswith(f"{parent}/")
    assert s["route#1"]["replay_decision"].startswith("checked-ran")       # routing ran - its input changed
    assert s["choice_request#1"]["replay_decision"] == "checked-reused"
    assert "reused_from" not in s["choice_model#2"] and "reused_from" not in s["choice_model#3"]
    report = summary(plan["workflow_id"])
    assert report["satisfied"] is True and report["finished"] is True
    assert report["tasks"]["choice_model#1"]["outcome"] == "reused"
    assert report["tasks"]["choice_model#1"]["reused_from"] == model1["reused_from"]
    attempts = {k: v.get("attempts") for k, v in s.items() if k.startswith("choice_model#")}
    print(f"PROTECTED {route_name}: requests 2, run counts {report['run_counts']}, model attempts {attempts}")


@pytest.mark.parametrize("route_name", sorted(ROUTES))
def test_under_a_change_that_reaches_the_protected_step_an_ordinary_replay_calls_the_model(ollama, route_name):
    selector, dialect = ROUTES[route_name]
    parent = run_original(ollama, selector, dialect)
    before = len(ollama.inference())
    ollama.queue(dialect, *[answer(dialect, False) for _ in range(3)])
    plan, status = replay(parent, definition(selector, "A>B@1"))
    assert status == "completed"
    assert requests_since(ollama, before) == 3                  # moment 1 is asked again
    assert "reused_from" not in states(plan["workflow_id"])["choice_model#1"]


@pytest.mark.parametrize("route_name", sorted(ROUTES))
def test_the_same_change_with_the_step_protected_is_refused_with_no_request(ollama, route_name):
    selector, dialect = ROUTES[route_name]
    parent = run_original(ollama, selector, dialect)
    before = len(ollama.inference())
    ollama.queue(dialect, *[answer(dialect, False) for _ in range(3)])
    plan, status = replay(parent, definition(selector, "A>B@1"), require_reuse=["choice_model#1"])
    assert status == "failed"
    assert requests_since(ollama, before) == 0
    s = states(plan["workflow_id"])
    assert s["choice_model#1"]["status"] == "failed"
    assert s["choice_model#1"]["replay_decision"].startswith("refused: input differs")
    report = summary(plan["workflow_id"])
    assert report["satisfied"] is False
    assert report["tasks"]["choice_model#1"]["outcome"] == "refused"
    assert "input differs" in report["tasks"]["choice_model#1"]["reason"]


def test_naming_only_the_decisions_final_step_lets_the_model_run_first(ollama):
    parent = run_original(ollama, LOCAL, "ollama")
    before = len(ollama.inference())
    ollama.queue("ollama", *[answer("ollama", False) for _ in range(3)])
    plan, status = replay(parent, definition(LOCAL, "A>B@1"), require_reuse=["choice#1"])
    assert status == "failed"
    assert requests_since(ollama, before) == 1                  # the inference happened before the refusal
    s = states(plan["workflow_id"])
    assert "reused_from" not in s["choice_model#1"] and s["choice#1"]["status"] == "failed"


def test_the_first_moment_of_the_next_run_is_already_after_the_cut(ollama):
    """1+1+2 split, branch after global moment 2: run 3's first moment is the first one changed -
    nothing of its loop can be required; a task before the loop can."""
    parent = run_original(ollama, LOCAL, "ollama", iterations=2)
    before = len(ollama.inference())
    ollama.queue("ollama", answer("ollama", False), answer("ollama", False))
    plan, status = replay(parent, definition(LOCAL, "A>B@1", iterations=2), require_reuse=["setup"])
    assert status == "completed" and requests_since(ollama, before) == 2
    assert states(plan["workflow_id"])["setup"]["replay_decision"] == "reused"
    assert summary(plan["workflow_id"])["satisfied"] is True


# --------------------------------------------------------------------------- evidence lost after the request

def _drop_result_soon(run_id, key):
    async def go():
        r = aioredis.from_url(REDIS_URL)
        try:
            async with GleitzeitClient(API_URL) as c:
                tasks = [t if isinstance(t, dict) else t.__dict__ for t in await c.get_workflow_tasks(run_id)]
            (task,) = [t for t in tasks if t["name"] == key]
            await r.hdel(sh.get_task_key(task["task_id"], run_id).encode(), b"result")
        finally:
            await r.aclose()
    asyncio.run(go())


@pytest.mark.parametrize("protected", [False, True])
def test_evidence_lost_after_the_request_is_run_by_an_ordinary_replay_and_refused_by_a_protected_one(
        ollama, protected):
    parent = run_original(ollama, LOCAL, "ollama")
    before = len(ollama.inference())
    ollama.queue("ollama", *[answer("ollama", False) for _ in range(3)])

    async def go():
        async with GleitzeitClient(API_URL) as c:
            kwargs = {"require_reuse": ["choice_model#1"]} if protected else {}
            plan = await c.replay_workflow(parent, workflow=definition(LOCAL, "A>B@2", router=route_slowly),
                                           **kwargs)
            return plan
    plan = asyncio.run(go())
    _drop_result_soon(parent, "choice_model#1")                # while route#1 still sleeps
    async def wait():
        async with GleitzeitClient(API_URL) as c:
            return (await c.wait_for_workflow(plan["workflow_id"], timeout=180)).status
    status = asyncio.run(wait())
    s = states(plan["workflow_id"])
    if protected:
        assert status == "failed" and requests_since(ollama, before) == 0
        assert s["choice_model#1"]["replay_decision"] == "refused: the original did not complete"
    else:
        assert status == "completed" and requests_since(ollama, before) == 3   # moment 1 ran again
        assert "reused_from" not in s["choice_model#1"]


# --------------------------------------------------------------------------- archive, chains, pause, early stop

def test_an_archived_original_is_reused_and_its_summary_survives_archiving(ollama):
    from gleitzeit.core.archive import archive_now, get_archive
    parent = run_original(ollama, LOCAL, "ollama")

    async def archive(run_id):
        r = aioredis.from_url(REDIS_URL)
        try:
            assert (await archive_now(r, get_archive(), [run_id]))["archived"] == [run_id]
        finally:
            await r.aclose()
    asyncio.run(archive(parent))
    before = len(ollama.inference())
    ollama.queue("ollama", answer("ollama", False), answer("ollama", False))
    plan, status = replay(parent, definition(LOCAL, "A>B@2"), require_reuse=["choice_model#1"])
    assert status == "completed" and requests_since(ollama, before) == 2
    live = summary(plan["workflow_id"])
    assert live["satisfied"] is True and live["tasks"]["choice_model#1"]["reused_from"].startswith(f"{parent}/")
    asyncio.run(archive(plan["workflow_id"]))
    archived = summary(plan["workflow_id"])
    assert archived["tasks"] == live["tasks"] and archived["satisfied"] is True


def test_a_replay_of_a_replay_names_the_producer_and_the_run_it_came_through(ollama):
    parent = run_original(ollama, LOCAL, "ollama")
    ollama.queue("ollama", answer("ollama", False), answer("ollama", False))
    child, status = replay(parent, definition(LOCAL, "A>B@2"), require_reuse=["choice_model#1"])
    assert status == "completed"
    before = len(ollama.inference())
    ollama.queue("ollama", answer("ollama", False))
    grandchild, status = replay(child["workflow_id"], definition(LOCAL, "A>B@2>C@3"),     # moment 3 only
                                require_reuse=["choice_model#1", "choice_model#2"])
    assert status == "completed" and requests_since(ollama, before) == 1
    report = summary(grandchild["workflow_id"])["tasks"]
    assert report["choice_model#1"]["reused_from"].startswith(f"{parent}/")              # the producer
    assert report["choice_model#1"]["reused_via"].startswith(f"{child['workflow_id']}/")  # the run it came through
    assert report["choice_model#2"]["reused_from"].startswith(f"{child['workflow_id']}/")


def test_a_pause_during_the_branch_keeps_the_protected_step_unsent_until_the_resume(ollama):
    parent = run_original(ollama, LOCAL, "ollama")
    before = len(ollama.inference())
    ollama.queue("ollama", answer("ollama", False), answer("ollama", False))

    async def go():
        async with GleitzeitClient(API_URL) as c:
            plan = await c.replay_workflow(parent, workflow=definition(LOCAL, "A>B@2", router=route_slowly),
                                           require_reuse=["choice_model#1"])
            wf = plan["workflow_id"]
            try:
                await until_pausable_with(c, wf, "route#1", "running")     # started, still running
                await c.pause_workflow(wf, reason="required reuse test")
                await completed_while_paused(c, wf, "route#1")             # route#1 finishes while paused
                await asyncio.sleep(2)                     # its completion is handled while paused
                paused = await _states(wf)
            except BaseException:
                await cancel_after_failure(c, wf)
                raise
            await c.resume_workflow(wf, by="required reuse test")
            return wf, paused, (await c.wait_for_workflow(wf, timeout=180)).status
    wf, paused, status = asyncio.run(go())
    assert paused.get("choice_model#1", {}).get("status") in (None, "pending")
    assert status == "completed" and requests_since(ollama, before) == 2
    assert summary(wf)["tasks"]["choice_model#1"]["outcome"] == "reused"


def test_an_instance_the_branch_never_reaches_is_reported_not_dropped(ollama):
    parent = run_original(ollama, LOCAL, "ollama")
    ollama.queue("ollama", answer("ollama", False))
    plan, status = replay(parent, definition(LOCAL, "A>B@2", iterations=2),
                          require_reuse=["choice_model#1", "choice_model#3"])
    assert status == "completed"
    report = summary(plan["workflow_id"])
    assert report["tasks"]["choice_model#1"]["outcome"] == "reused"
    assert report["tasks"]["choice_model#3"]["outcome"] == "not reached"
    assert report["satisfied"] is False


# --------------------------------------------------------------------------- refused at the request

def _post(parent, body, endpoint="replay/protected"):
    async def go():
        async with aiohttp.ClientSession(headers=_auth()) as s:
            async with s.post(f"{API_URL}/workflows/{parent}/{endpoint}", json=body) as resp:
                return resp.status, await resp.json()
    return asyncio.run(go())


def _replays_of(parent):
    async def go():
        async with GleitzeitClient(API_URL) as c:
            return len((await c.get_lineage(parent))["replays"])
    return asyncio.run(go())


@pytest.mark.parametrize("value", ["choice_model#1", [], [1], [""], ["a", "a"], {"choice_model#1": True}])
def test_malformed_requirements_are_refused_at_the_request(ollama, value):
    parent = run_original(ollama, LOCAL, "ollama")
    status, body = _post(parent, {"workflow": definition(LOCAL, "A>B@2"), "require_reuse": value})
    assert status == 422, body
    assert _replays_of(parent) == 0


@pytest.mark.parametrize("names, fragment", [
    (["moments"], "map or loop"),
    (["choice_model"], "body"),
    (["choice_model#4"], "no instance of that name"),
    (["nowhere"], "no task or instance"),
])
def test_names_that_cannot_be_reused_are_refused_before_anything_is_submitted(ollama, names, fragment):
    parent = run_original(ollama, LOCAL, "ollama")
    status, body = _post(parent, {"workflow": definition(LOCAL, "A>B@2"), "require_reuse": names})
    assert status == 422, body
    assert fragment in json.dumps(body)
    assert _replays_of(parent) == 0


def test_a_forced_loops_instances_need_reuse_items(ollama):
    parent = run_original(ollama, LOCAL, "ollama")
    status, body = _post(parent, {"require_reuse": ["choice_model#1"]})       # a plain replay runs everything
    assert status == 422 and "reuse_items" in json.dumps(body)
    before = len(ollama.inference())
    plan, status = replay(parent, None, require_reuse=["choice_model#1"], reuse_items=True)
    assert status == "completed" and requests_since(ollama, before) == 0


@pytest.mark.parametrize("features", [None, "something.else"], ids=["older", "unrecognised"])
def test_a_dependency_worker_without_the_feature_refuses_the_request(ollama, features):
    parent = run_original(ollama, LOCAL, "ollama")

    async def go():
        r = aioredis.from_url(REDIS_URL)
        try:
            entry = {"worker_type": "dependency", "worker_id": "dependency-9@old-node", "status": "running"}
            if features is not None:
                entry["features"] = features
            await register(r, "dependency", "dependency-9@old-node", entry)
            try:
                async with aiohttp.ClientSession(headers=_auth()) as s:
                    async with s.post(f"{API_URL}/workflows/{parent}/replay/protected",
                                      json={"workflow": definition(LOCAL, "A>B@2"),
                                            "require_reuse": ["choice_model#1"]}) as resp:
                        return resp.status, await resp.json()
            finally:
                await unregister(r, "dependency", "dependency-9@old-node")
                assert not await r.exists(registry_key("dependency", "dependency-9@old-node").encode())
        finally:
            await r.aclose()
    status, body = asyncio.run(go())
    assert status == 409 and "dependency-9@old-node" in json.dumps(body)
    assert _replays_of(parent) == 0


def test_an_ordinary_replay_answers_as_before(ollama):
    parent = run_original(ollama, LOCAL, "ollama")
    ollama.queue("ollama", answer("ollama", False), answer("ollama", False))
    plan, status = replay(parent, definition(LOCAL, "A>B@2"))
    assert status == "completed"
    assert "require_reuse" not in plan
    async def go():
        async with aiohttp.ClientSession(headers=_auth()) as s:
            async with s.get(f"{API_URL}/workflows/{plan['workflow_id']}/required-reuse") as resp:
                return resp.status
    assert asyncio.run(go()) == 404


# --------------------------------------------------------------------------- map instances

@gz.workflow
def actors(items):
    gz.map(lambda it: gz.model_decision(LOCAL, it.prompt, FLAG, options={"temperature": 0}, name="pick"),
           items, name="cast")


ITEMS = [{"prompt": "actor one"}, {"prompt": "actor two"}]
CHANGED = [{"prompt": "actor one"}, {"prompt": "actor two, revised"}]


def _mapped_original(fake):
    fake.queue("ollama", answer("ollama", True), answer("ollama", True))
    run = actors.run(ITEMS, api_url=API_URL, timeout=180)
    assert run.ok, run.errors
    return run.workflow_id


def test_a_map_item_whose_input_is_unchanged_is_reused_when_protected(ollama):
    parent = _mapped_original(ollama)
    before = len(ollama.inference())
    ollama.queue("ollama", answer("ollama", False))
    plan, status = replay(parent, actors.to_dict(CHANGED), require_reuse=["pick_model[0]"])
    assert status == "completed" and requests_since(ollama, before) == 1      # item 1 only
    report = summary(plan["workflow_id"])
    assert report["satisfied"] is True
    assert report["tasks"]["pick_model[0]"]["reused_from"].startswith(f"{parent}/")
    assert "reused_from" not in states(plan["workflow_id"])["pick_model[1]"]


def test_a_protected_map_item_whose_input_changed_is_refused_with_no_request(ollama):
    parent = _mapped_original(ollama)
    before = len(ollama.inference())
    ollama.queue("ollama", answer("ollama", False))
    plan, status = replay(parent, actors.to_dict(CHANGED), require_reuse=["pick_model[1]"])
    assert status == "failed" and requests_since(ollama, before) == 0
    report = summary(plan["workflow_id"])
    assert report["tasks"]["pick_model[1]"]["outcome"] == "refused"
    assert "input differs" in report["tasks"]["pick_model[1]"]["reason"]



# --------------------------------------------------------------------------- the ordinary endpoint

def test_the_ordinary_replay_endpoint_refuses_require_reuse_and_points_to_the_protected_one(ollama):
    parent = run_original(ollama, LOCAL, "ollama")
    status, body = _post(parent, {"workflow": definition(LOCAL, "A>B@2"), "require_reuse": ["choice_model#1"]},
                         endpoint="replay")
    assert status == 422 and "replay/protected" in json.dumps(body)
    assert _replays_of(parent) == 0


def test_the_protected_endpoint_needs_names(ollama):
    parent = run_original(ollama, LOCAL, "ollama")
    status, body = _post(parent, {"workflow": definition(LOCAL, "A>B@2")})
    assert status == 422
    assert _replays_of(parent) == 0


# --------------------------------------------------------------------------- protection lost in flight

def _plan_field(run_id, value):
    """Remove (None) or overwrite the stored names on this replay's own plan."""
    async def go():
        from gleitzeit.core.replay import plan_key
        r = aioredis.from_url(REDIS_URL)
        try:
            if value is None:
                await r.hdel(plan_key(run_id), b"require_reuse")
            else:
                await r.hset(plan_key(run_id), b"require_reuse", value)
        finally:
            await r.aclose()
    asyncio.run(go())


@pytest.mark.parametrize("fault", [None, b"\xff not json"], ids=["removed", "unreadable"])
def test_protection_lost_while_the_replay_runs_fails_closed(ollama, fault):
    parent = run_original(ollama, LOCAL, "ollama")
    before = len(ollama.inference())
    ollama.queue("ollama", *[answer("ollama", False) for _ in range(3)])

    async def go():
        async with GleitzeitClient(API_URL) as c:
            return await c.replay_workflow(parent, workflow=definition(LOCAL, "A>B@1", router=route_slowly),
                                           require_reuse=["choice_model#1"])
    plan = asyncio.run(go())
    _plan_field(plan["workflow_id"], fault)                    # while route#1 still sleeps

    async def wait():
        async with GleitzeitClient(API_URL) as c:
            return (await c.wait_for_workflow(plan["workflow_id"], timeout=180)).status
    assert asyncio.run(wait()) == "failed"
    assert requests_since(ollama, before) == 0
    s = states(plan["workflow_id"])
    refused = [k for k, v in s.items() if v.get("required_reuse") == "refused"]
    assert refused and all(s[k]["replay_decision"].startswith("refused: the replay's required reuse cannot be "
                                                              "verified") for k in refused)
    assert "reused_from" not in s.get("choice_model#1", {}) and s.get("choice_model#1", {}).get("status") != "completed"


# --------------------------------------------------------------------------- single-task maps

@gz.task
def values():
    return [1, 2]


@gz.task
def values_again():
    """Other code, the same values."""
    out = []
    for v in (1, 2):
        out.append(v)
    return out


@gz.task
def score(item):
    return item * 10


def scored(producer):
    @gz.workflow
    def flow():
        gz.map(score, producer(name="values"), name="score")
    return flow


def test_an_instance_of_a_single_task_map_can_be_required(ollama):
    run = scored(values).run(api_url=API_URL, timeout=120)
    assert run.ok, run.errors
    plan, status = replay(run.workflow_id, scored(values_again).to_dict(), require_reuse=["score[0]"])
    assert status == "completed"
    report = summary(plan["workflow_id"])
    assert report["satisfied"] is True
    assert report["tasks"]["score[0]"]["reused_from"].startswith(f"{run.workflow_id}/")


# --------------------------------------------------------------------------- the stored requirement, read back

def _lookup(run_id):
    async def go():
        async with aiohttp.ClientSession(headers=_auth()) as s:
            async with s.get(f"{API_URL}/workflows/{run_id}/required-reuse") as resp:
                text = await resp.text()
                try:
                    return resp.status, json.loads(text)
                except ValueError:
                    return resp.status, text                  # a 500 answers plain text
    return asyncio.run(go())


def _set_plan(run_id, **fields):
    async def go():
        from gleitzeit.core.replay import plan_key
        r = aioredis.from_url(REDIS_URL)
        try:
            await r.hset(plan_key(run_id), mapping={k.encode(): v for k, v in fields.items()})
        finally:
            await r.aclose()
    asyncio.run(go())


def test_a_digest_that_is_no_text_in_flight_refuses_and_the_lookup_reports_it(ollama):
    parent = run_original(ollama, LOCAL, "ollama")
    before = len(ollama.inference())
    ollama.queue("ollama", *[answer("ollama", False) for _ in range(3)])

    async def go():
        async with GleitzeitClient(API_URL) as c:
            return await c.replay_workflow(parent, workflow=definition(LOCAL, "A>B@1", router=route_slowly),
                                           require_reuse=["choice_model#1"])
    plan = asyncio.run(go())
    _set_plan(plan["workflow_id"], require_reuse_sha256=bytes([255, 0, 234]))     # while route#1 sleeps

    async def wait():
        async with GleitzeitClient(API_URL) as c:
            return (await c.wait_for_workflow(plan["workflow_id"], timeout=180)).status
    assert asyncio.run(wait()) == "failed"
    assert requests_since(ollama, before) == 0
    status, body = _lookup(plan["workflow_id"])
    assert status == 409 and "cannot be verified" in json.dumps(body)


def _reused_one_refused_two(fake):
    """#1 reused, #2 refused: the branch changes moment 2."""
    parent = run_original(fake, LOCAL, "ollama")
    fake.queue("ollama", *[answer("ollama", False) for _ in range(2)])
    plan, status = replay(parent, definition(LOCAL, "A>B@2"), require_reuse=["choice_model#1", "choice_model#2"])
    assert status == "failed"
    report = summary(plan["workflow_id"])
    assert report["tasks"]["choice_model#1"]["outcome"] == "reused"
    assert report["tasks"]["choice_model#2"]["outcome"] == "refused" and report["satisfied"] is False
    return plan["workflow_id"]


def _archive(run_id):
    from gleitzeit.core.archive import archive_now, get_archive

    async def go():
        r = aioredis.from_url(REDIS_URL)
        try:
            assert (await archive_now(r, get_archive(), [run_id]))["archived"] == [run_id]
        finally:
            await r.aclose()
    asyncio.run(go())


@pytest.mark.parametrize("where", ["live", "archived"])
def test_changing_only_the_stored_names_is_reported_never_satisfied(ollama, where):
    run_id = _reused_one_refused_two(ollama)
    _set_plan(run_id, require_reuse=json.dumps(["choice_model#1"], separators=(",", ":")).encode())
    if where == "archived":
        _archive(run_id)
    status, body = _lookup(run_id)
    assert status == 409, body
    assert "cannot be verified" in json.dumps(body)


@pytest.mark.parametrize("where", ["live", "archived"])
def test_names_rewritten_consistently_still_cannot_hide_a_refused_task(ollama, where):
    from gleitzeit.core.required_reuse import marker_key, stored
    run_id = _reused_one_refused_two(ollama)
    names, digest, marker = stored(["choice_model#1"])
    _set_plan(run_id, require_reuse=names, require_reuse_sha256=digest)

    async def rewrite():
        r = aioredis.from_url(REDIS_URL)
        try:
            await r.set(marker_key(run_id), marker)
        finally:
            await r.aclose()
    asyncio.run(rewrite())
    if where == "archived":
        _archive(run_id)
    status, body = _lookup(run_id)
    assert status == 409 and "choice_model#2" in json.dumps(body), body


def test_an_intact_archived_lookup_still_verifies(ollama):
    run_id = _reused_one_refused_two(ollama)
    _archive(run_id)
    status, body = _lookup(run_id)
    assert status == 200 and body["tasks"]["choice_model#2"]["outcome"] == "refused"


# --------------------------------------------------------------------------- the lookup: inconsistent storage vs absence

def _satisfied_protected(fake):
    parent = run_original(fake, LOCAL, "ollama")
    fake.queue("ollama", answer("ollama", False), answer("ollama", False))
    plan, status = replay(parent, definition(LOCAL, "A>B@2"), require_reuse=["choice_model#1"])
    assert status == "completed"
    return plan["workflow_id"]


def _storage(run_id, fault):
    async def go():
        from gleitzeit.core.replay import plan_key
        from gleitzeit.core.required_reuse import marker_key
        r = aioredis.from_url(REDIS_URL)
        try:
            if fault == "record of another type":
                await r.delete(marker_key(run_id))
                await r.hset(marker_key(run_id), b"x", b"y")
            elif fault == "plan of another type":
                await r.delete(plan_key(run_id))
                await r.set(plan_key(run_id), b"not a hash")
            elif fault == "plan gone, record kept":
                await r.delete(plan_key(run_id))
        finally:
            await r.aclose()
    asyncio.run(go())


@pytest.mark.parametrize("fault", ["record of another type", "plan of another type", "plan gone, record kept"])
def test_the_lookup_answers_409_for_inconsistent_storage_not_500_or_404(ollama, fault):
    run_id = _satisfied_protected(ollama)
    assert _lookup(run_id)[0] == 200
    _storage(run_id, fault)
    status, body = _lookup(run_id)
    assert status == 409, (status, body)
    assert "cannot be verified" in json.dumps(body)


def test_the_lookup_answers_404_for_genuine_absence(ollama):
    parent = run_original(ollama, LOCAL, "ollama")
    assert _lookup(parent)[0] == 404                                     # no replay at all
    ollama.queue("ollama", answer("ollama", False), answer("ollama", False))
    plan, status = replay(parent, definition(LOCAL, "A>B@2"))
    assert _lookup(plan["workflow_id"])[0] == 404                        # an ordinary replay
    assert _lookup("workflow-00000000-0000-0000-0000-000000000000")[0] == 404   # no such run


def test_a_valid_archived_lookup_still_reports(ollama):
    run_id = _satisfied_protected(ollama)
    _archive(run_id)
    status, body = _lookup(run_id)
    assert status == 200 and body["satisfied"] is True
