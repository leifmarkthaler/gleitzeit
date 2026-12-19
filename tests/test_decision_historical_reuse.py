"""
A replay may run an earlier decision again only when its recorded answer is reused - established
from the replay plan and the source run's records before anything is dispatched.

The genuine earlier archives (tests/data/decision_contract1_archives.json, made before the decision
contract was versioned) are put into the stack's archive and replayed with a definition of their
own, through the real replay API, against a counting synthetic service (generate, chat and hosted
chat completions). An earlier decision that would run again is allowed only on the playback path:
its final, reading and model steps unchanged from the source, the reading reading its own model
step's answer, and that model step reused from the source run with its recorded result. A map or
loop holding earlier decisions must be reused whole. Anything else is declined at the replay
request - before dispatch - with the reason; nothing runs, so no provider request is made and no
proposal reaches the decision's consumer:

- the model answer passed to the reading and the decision through an intermediate task (also with
  an explicit null contract on the decision);
- the model step changed to Ollama's chat method;
- both inside a map;
- the direct controls: a replay from the decision's request or model step, of the map, of the loop.

The playback path itself still works: from the reading step or later, zero provider requests.
"""

import asyncio
import copy
import json
from pathlib import Path

import pytest

from gleitzeit.client import GleitzeitClient
from gleitzeit.core.archive import get_archive
from gleitzeit.core.replay import submittable
from conftest import API_URL

from model_fakes import chat_reply, generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434
from test_decision_check import _manifest

pytestmark = pytest.mark.api

FIXTURE = Path(__file__).parent / "data" / "decision_contract1_archives.json"
LEGAL_LENGTH_STOP = '{"ok": false}'                 # legal object; the reply carries a length stop
REASON = "reuse"                                     # the refusal says reuse could not be established


def _archives():
    return {m["name"]: m for m in json.loads(FIXTURE.read_text())}


@pytest.fixture
def archived():
    archives = _archives()

    async def put():
        for m in archives.values():
            await get_archive().put_run(m)
    asyncio.run(put())
    return archives


def _queue_fresh_answers(ollama):
    for _ in range(4):
        ollama.queue("ollama", generate_reply(LEGAL_LENGTH_STOP, done_reason="length"))
        ollama.queue("openai", chat_reply(LEGAL_LENGTH_STOP, finish_reason="length"))


def _task(tasks, name):
    return next(t for t in tasks if t["name"] == name)


def _consumer(name, decision):
    return {"name": name, "type": "python", "depends_on": [decision],
            "params": {"code": "result = inputs['d'].get('proposal')", "inputs": {"d": "${" + decision + "}"}}}


def _relay(tasks, decision, *, null_contract=False):
    """The decision's model answer passed to its reading and final steps through an intermediate task."""
    model = f"{decision}_model"
    tasks.append({"name": f"{decision}_relay", "type": "python", "depends_on": [model],
                  "params": {"code": "result = inputs['m']", "inputs": {"m": "${" + model + "}"}}})
    read = _task(tasks, f"{decision}_read")
    read["params"].update(text="${%s_relay.response}" % decision, completion="${%s_relay.completion}" % decision)
    read["depends_on"] = [f"{decision}_relay"]
    final = _task(tasks, decision)
    final["params"]["answer"] = "${%s_relay}" % decision
    final["depends_on"] = [f"{decision}_relay" if d == model else d for d in final["depends_on"]]
    if null_contract:
        final["params"]["contract"] = None


def _chat(tasks, decision, prompt):
    """The decision's model step changed to Ollama's chat method."""
    model = _task(tasks, f"{decision}_model")
    model["method"] = "ollama/chat"
    model["params"].pop("prompt")
    model["params"]["messages"] = [{"role": "user", "content": prompt}]


def _replay(parent, from_task, workflow=None):
    """("refused", reason) or ("ran", run id, status)."""
    async def go():
        async with GleitzeitClient(API_URL) as c:
            try:
                plan = await c.replay_workflow(parent, from_task=from_task, workflow=workflow)
            except Exception as e:                     # declined at the request
                return ("refused", str(e))
            done = await c.wait_for_workflow(plan["workflow_id"], timeout=120)
            return ("ran", plan["workflow_id"], done.status)
    return asyncio.run(go())


def _delivered(run_id, consumer):
    """What the affected decision's own consumer received in a run that ran (None: nothing)."""
    manifest = asyncio.run(_manifest(run_id))
    entry = next((e for e in manifest["tasks"] if e.get("key") == consumer), None)
    if not entry or entry["state"].get("status") != "completed":
        return None
    raw = entry["state"].get("result")
    return json.loads(raw) if isinstance(raw, str) else raw


def _unchanged(archives):
    async def read():
        return {n: await get_archive().get_run(m["workflow_id"]) for n, m in archives.items()}
    now = asyncio.run(read())
    for n, m in archives.items():
        assert json.dumps(now[n], sort_keys=True) == json.dumps(m, sort_keys=True), n


def _expect_declined(ollama, archives, outcome, consumer):
    if outcome[0] == "ran":
        print(f"RAN {outcome[2]}: requests {len(ollama.inference())}, "
              f"consumer {consumer} received {_delivered(outcome[1], consumer)!r}")
    assert outcome[0] == "refused", outcome
    assert REASON in outcome[1] and "gz.model_decision" in outcome[1], outcome[1]
    assert len(ollama.inference()) == 0                # no provider request for the decision
    _unchanged(archives)


# --------------------------------------------------------------------------- the reported routes

@pytest.mark.parametrize("null_contract", [False, True])
def test_an_indirect_model_answer_in_a_replay_is_declined_before_dispatch(ollama, archived, null_contract):
    _queue_fresh_answers(ollama)
    definition = submittable(copy.deepcopy(archived["contract1_single"]["definition"]))
    _relay(definition["tasks"], "hosted", null_contract=null_contract)
    definition["tasks"].append(_consumer("hosted_consumer", "hosted"))
    outcome = _replay(archived["contract1_single"]["workflow_id"], "hosted_model", definition)
    _expect_declined(ollama, archived, outcome, "hosted_consumer")


def test_a_model_step_changed_to_the_chat_method_is_declined_before_dispatch(ollama, archived):
    _queue_fresh_answers(ollama)
    definition = submittable(copy.deepcopy(archived["contract1_single"]["definition"]))
    _chat(definition["tasks"], "choice", "single local")
    definition["tasks"].append(_consumer("choice_consumer", "choice"))
    outcome = _replay(archived["contract1_single"]["workflow_id"], "choice_model", definition)
    _expect_declined(ollama, archived, outcome, "choice_consumer")


@pytest.mark.parametrize("change", ["indirect", "chat"])
def test_the_same_routes_inside_a_map_are_declined_before_dispatch(ollama, archived, change):
    _queue_fresh_answers(ollama)
    definition = submittable(copy.deepcopy(archived["contract1_mapped"]["definition"]))
    body = _task(definition["tasks"], "actors")["tasks"]
    if change == "indirect":
        _relay(body, "decide")
    else:
        _chat(body, "decide", "${item.prompt}")
    outcome = _replay(archived["contract1_mapped"]["workflow_id"], "actors", definition)
    _expect_declined(ollama, archived, outcome, "after")


# --------------------------------------------------------------------------- direct controls

@pytest.mark.parametrize("name,start", [("contract1_single", "choice_request"), ("contract1_single", "choice_model"),
                                        ("contract1_mapped", "actors"), ("contract1_looped", "rounds")])
def test_the_direct_routes_are_declined_before_dispatch(ollama, archived, name, start):
    _queue_fresh_answers(ollama)
    outcome = _replay(archived[name]["workflow_id"], start)
    _expect_declined(ollama, archived, outcome, "consumer" if name == "contract1_single" else "after")


# --------------------------------------------------------------------------- playback still works

@pytest.mark.parametrize("name,start", [("contract1_single", "choice_read"), ("contract1_single", "consumer"),
                                        ("contract1_mapped", "after"), ("contract1_looped", "after")])
def test_playback_from_the_reading_step_or_later_still_reuses_with_zero_requests(ollama, archived, name, start):
    outcome = _replay(archived[name]["workflow_id"], start)
    assert outcome[0] == "ran" and outcome[2] == "completed", outcome
    assert len(ollama.inference()) == 0
    _unchanged(archived)


def test_an_unrelated_ordinary_call_in_a_replay_still_runs(ollama, archived):
    ollama.queue("ollama", generate_reply("plain text again"))
    outcome = _replay(archived["contract1_single"]["workflow_id"], "ordinary")
    assert outcome[0] == "ran" and outcome[2] == "completed", outcome
    assert len(ollama.inference()) == 1
