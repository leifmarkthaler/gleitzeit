"""core/run_graph.py - the one way to read a run's tasks (Redis db 15, and live)."""

import json

import pytest
import redis.asyncio as aioredis

from conftest import API_URL, REDIS_URL, TEST_DB, open_run
from gleitzeit.client import GleitzeitClient
from gleitzeit.core import run_graph
from gleitzeit.core.sharding import default_sharding as sh

DEFINITION = {"name": "g", "tasks": [
    {"id": "id-a", "key": "a", "name": "a"},
    {"id": "id-b", "key": "b", "name": "Step B", "dependencies": ["id-a"]},
    {"id": "id-c", "key": "c", "name": "c", "dependencies": ["id-a", "id-b"]},
]}


def test_graph_from_definition():
    g = run_graph.from_definition("wf", DEFINITION)
    assert g.task_ids == ["id-a", "id-b", "id-c"]
    assert g.deps("id-c") == ["id-a", "id-b"] and g.deps("id-a") == []
    assert g.dependents("id-a") == ["id-b", "id-c"]
    assert g.keys == {"a": "id-a", "b": "id-b", "c": "id-c"}
    assert g.id_of("b") == "id-b" and g.id_of("id-b") == "id-b" and g.id_of("nope") is None
    assert g.key_of("id-b") == "b" and g.key_of("unknown") == "unknown"
    assert g.dependency_map == {"id-a": [], "id-b": ["id-a"], "id-c": ["id-a", "id-b"]}


@pytest.fixture
async def r():
    client = aioredis.from_url(REDIS_URL, db=TEST_DB)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.mark.redis
async def test_reading_through_redis(r):
    wf = "workflow-graph-test"
    assert await run_graph.load(r, wf) is None and await run_graph.task_ids(r, wf) == []
    await open_run(r, wf)                            # indexes are written for runs that exist
    await r.hset(sh.get_workflow_key("data", wf), "workflow", json.dumps(DEFINITION))
    # no index yet: everything comes from the definition
    assert await run_graph.task_ids(r, wf) == ["id-a", "id-b", "id-c"]
    assert await run_graph.dependency_map(r, wf) == {"id-a": [], "id-b": ["id-a"], "id-c": ["id-a", "id-b"]}
    assert (await run_graph.task(r, wf, "id-b"))["name"] == "Step B"
    assert await run_graph.task_keys(r, wf) == {"a": "id-a", "b": "id-b", "c": "id-c"}
    # with the indexes
    await run_graph.index_tasks(r, wf, ["id-a", "id-b", "id-c"])
    await run_graph.write_dependency_index(r, wf, {"id-a": [], "id-b": ["id-a"], "id-c": ["id-a", "id-b"]})
    assert await run_graph.task_ids(r, wf) == ["id-a", "id-b", "id-c"]
    assert await run_graph.workflow_of(r, "id-c") == wf
    assert await run_graph.dependency_map(r, wf) == {"id-a": [], "id-b": ["id-a"], "id-c": ["id-a", "id-b"]}


@pytest.mark.api
async def test_the_loader_fills_the_per_run_task_index():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "graph-index", "tasks": [
            {"name": "a", "type": "python", "params": {"code": "result = 1"}},
            {"name": "b", "type": "python", "depends_on": ["a"], "params": {"code": "result = 2"}}]})).workflow_id
        await c.wait_for_workflow(wf, timeout=30)
        dependents = await c.get_task_dependents("a", wf)        # by name
        dependencies = await c.get_task_dependencies("b", wf)
    r = aioredis.from_url(REDIS_URL)
    members = await r.smembers(sh.get_workflow_key("tasks", wf).encode())
    graph = await run_graph.load(r, wf)
    await r.aclose()
    assert len(members) == 2                       # it used to be read but never written
    assert {m.decode() for m in members} == set(graph.task_ids)
    assert dependents == ["b"]                     # by name it used to find nothing
    assert dependencies == [graph.id_of("a")]
