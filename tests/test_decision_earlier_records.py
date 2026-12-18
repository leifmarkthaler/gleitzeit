"""
Decisions recorded before the decision contract was versioned: kept verifiable, never made again.

tests/data/decision_contract1_archives.json holds three runs made and archived by the code before
the contract was versioned (synthetic models only): a standalone local decision and a hosted one
read with the compatibility reader (a legal object with a length stop - accepted under the earlier
rules), a consumer, an ordinary model task and an unrelated JSON validation; decisions in a map
body; decisions in a loop body.

- Offline, each archive verifies under its original contract, unchanged.
- Put back into the stack's archive and replayed through the real replay API:
  - from the reading step, or after the decision: the recorded model answer is reused - zero
    provider requests - and the check names its source run;
  - from the request or the model step, or from a map or loop whose items would run again: the
    model step is refused before inference with a migration diagnostic - zero provider
    requests; the run fails, and the check says why;
  - an ordinary model task and an unrelated JSON task of such a run still run.
- A new submission of a definition in the earlier form is refused before anything runs, also when
  its decisions sit in a map or loop body.
- The archives themselves are never changed.
"""

import asyncio
import copy
import json
from pathlib import Path

import pytest

from gleitzeit import decisions
from gleitzeit.client import GleitzeitClient
from gleitzeit.core.archive import get_archive
from gleitzeit.core.replay import submittable
from conftest import API_URL

from model_fakes import generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434
from test_decision_check import _manifest

pytestmark = pytest.mark.api

FIXTURE = Path(__file__).parent / "data" / "decision_contract1_archives.json"
DIAGNOSTIC = "rebuild"            # the refusal tells how to migrate


def _archives():
    return {m["name"]: m for m in json.loads(FIXTURE.read_text())}


def _check(manifest):
    return asyncio.run(decisions.check(copy.deepcopy(manifest)))


def _by_key(manifest, report):
    keys = {e["task_id"]: e.get("key") for e in manifest["tasks"]}
    return {keys[d["task"]]: d for d in report["decisions"]}


# --------------------------------------------------------------------------- offline

@pytest.mark.parametrize("name", ["contract1_single", "contract1_mapped", "contract1_looped"])
def test_a_genuine_earlier_archive_verifies_under_its_own_contract_unchanged(name):
    manifest = _archives()[name]
    before = json.dumps(manifest, sort_keys=True)
    report = _check(manifest)
    assert report["verified"], report
    assert report["decisions"] and {d["contract"] for d in report["decisions"]} == {1}
    assert all(d["model_execution"] == "fresh" for d in report["decisions"])
    assert json.dumps(manifest, sort_keys=True) == before


def test_the_earlier_hosted_compatibility_decision_keeps_its_recorded_outcome():
    single = _archives()["contract1_single"]
    entry = next(e for e in single["tasks"] if e["key"] == "hosted")
    raw = entry["state"]["result"]
    record = json.loads(raw) if isinstance(raw, str) else raw
    assert record["status"] == "accepted" and "format" not in record        # as it was recorded


# --------------------------------------------------------------------------- replays

@pytest.fixture
def archived():
    """The three runs in the stack's archive, as the earlier code left them."""
    archives = _archives()

    async def put():
        archive = get_archive()
        for m in archives.values():
            await archive.put_run(m)
    asyncio.run(put())
    return archives


def _replay(parent, from_task):
    async def go():
        async with GleitzeitClient(API_URL) as c:
            plan = await c.replay_workflow(parent, from_task=from_task)
            done = await c.wait_for_workflow(plan["workflow_id"], timeout=120)
            return plan["workflow_id"], done
    return asyncio.run(go())


def _unchanged(archives):
    async def read():
        return {name: await get_archive().get_run(m["workflow_id"]) for name, m in archives.items()}
    now = asyncio.run(read())
    for name, m in archives.items():
        assert json.dumps(now[name], sort_keys=True) == json.dumps(m, sort_keys=True), name


@pytest.mark.parametrize("start", ["choice_read", "consumer"])
def test_a_recorded_model_answer_is_reused_with_zero_calls_and_its_source_named(ollama, archived, start):
    parent = archived["contract1_single"]["workflow_id"]
    child, done = _replay(parent, start)
    assert done.status == "completed", done
    assert len(ollama.inference()) == 0
    manifest = asyncio.run(_manifest(child))
    choice = _by_key(manifest, _check(manifest))["choice"]
    assert choice["contract"] == 1 and choice["verdict"] == "reused" and choice["model_execution"] == "reused"
    assert choice["reused_steps"]["model"]["run"] == parent
    model = next(e for e in manifest["tasks"] if e["key"] == "choice_model")
    assert model["attempts"] == [] and model["state"].get("reused_from", "").startswith(parent + "/")
    _unchanged(archived)


@pytest.mark.parametrize("start", ["choice_request", "choice_model"])
def test_making_an_earlier_decision_again_is_refused_before_inference(ollama, archived, start):
    parent = archived["contract1_single"]["workflow_id"]
    ollama.queue("ollama", generate_reply('{"ok": false}'))
    child, done = _replay(parent, start)
    assert done.status == "failed", done
    assert len(ollama.inference()) == 0
    manifest = asyncio.run(_manifest(child))
    model = next(e for e in manifest["tasks"] if e["key"] == "choice_model")
    (attempt,) = model["attempts"]
    assert attempt["status"] == "failed" and DIAGNOSTIC in attempt["error"] and "gz.model_decision" in attempt["error"]
    assert attempt["failure"]["kind"] == "worker_refused"
    choice = _by_key(manifest, _check(manifest))["choice"]
    assert choice["verdict"] == "missing" and choice["failure"]["kind"] == "worker_refused"
    _unchanged(archived)


@pytest.mark.parametrize("name,start", [("contract1_mapped", "actors"), ("contract1_looped", "rounds")])
def test_a_map_or_loop_of_earlier_decisions_is_not_run_again(ollama, archived, name, start):
    parent = archived[name]["workflow_id"]
    ollama.queue("ollama", generate_reply('{"ok": false}'), generate_reply('{"ok": false}'))
    child, done = _replay(parent, start)
    assert done.status == "failed", done
    assert len(ollama.inference()) == 0
    manifest = asyncio.run(_manifest(child))
    refused = [a for e in manifest["tasks"] if "_model" in (e.get("key") or "") for a in e["attempts"]]
    assert refused and all(a["status"] == "failed" and DIAGNOSTIC in a["error"] for a in refused)


@pytest.mark.parametrize("name", ["contract1_mapped", "contract1_looped"])
def test_after_a_map_or_loop_of_earlier_decisions_everything_is_reused(ollama, archived, name):
    parent = archived[name]["workflow_id"]
    child, done = _replay(parent, "after")
    assert done.status == "completed", done
    assert len(ollama.inference()) == 0
    report = _check(asyncio.run(_manifest(child)))
    # a map or loop reused whole keeps no instances in the new run; any that are there are reused
    assert all(d["verdict"] == "reused" and d["contract"] == 1 for d in report["decisions"])


@pytest.mark.parametrize("start,requests", [("ordinary", 1), ("unrelated_json", 0)])
def test_ordinary_model_tasks_and_unrelated_json_tasks_still_run(ollama, archived, start, requests):
    parent = archived["contract1_single"]["workflow_id"]
    ollama.queue("ollama", generate_reply("plain text again"))
    child, done = _replay(parent, start)
    assert done.status == "completed", done
    assert len(ollama.inference()) == requests
    manifest = asyncio.run(_manifest(child))
    entry = next(e for e in manifest["tasks"] if e["key"] == start)
    assert entry["state"]["status"] == "completed" and len(entry["attempts"]) == 1


# --------------------------------------------------------------------------- new submissions

@pytest.mark.parametrize("name", ["contract1_single", "contract1_mapped", "contract1_looped"])
def test_a_new_submission_in_the_earlier_form_is_refused_before_anything_runs(ollama, name):
    definition = submittable(_archives()[name]["definition"])

    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow(definition)).workflow_id
            return await c.wait_for_workflow(wf, timeout=60)
    done = asyncio.run(go())
    assert done.status == "failed" and DIAGNOSTIC in (done.error or "") and "gz.model_decision" in done.error
    assert len(ollama.inference()) == 0
