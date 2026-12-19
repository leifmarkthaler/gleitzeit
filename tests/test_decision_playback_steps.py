"""
Historical playback keeps the recorded decision: all five steps of an earlier decision are compared
with the source before it may be recomputed.

tests/data/decision_contract1_rank_archive.json is one run made and archived before the decision
contract was versioned (synthetic models only): three decisions, each answered `{"rank": 7}` with
a length stop and read with compat-v0 - `admits` (local; the schema admits rank 7: accepted),
`caps` (local; the schema caps rank at 6: rejected) and `hosted_admits` (hosted; admits: accepted) -
each with a consumer of its proposal. Put back into the stack's archive and replayed through the
real replay API against a counting synthetic service:

- changing only a decision's validation schema - in either direction, local and hosted - is
  declined at the replay request with the reason: no new run, no provider request, no consumer
  output; changing both copies of the schema (request and validation) is declined too;
- unchanged playback from the validation step, the decision or its consumer keeps the recorded
  status and proposal, with zero provider requests;
- a change confined to a downstream consumer is allowed;
- replays of `contract1_single`: with no starting task (a full rerun) the earlier decision is
  declined, with or without the explicit unchanged definition; from its reading step it is played
  back, with or without that definition.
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

DATA = Path(__file__).parent / "data"


def _rank():
    return json.loads((DATA / "decision_contract1_rank_archive.json").read_text())[0]


def _single():
    return next(m for m in json.loads((DATA / "decision_contract1_archives.json").read_text())
                if m["name"] == "contract1_single")


@pytest.fixture
def archived():
    runs = {"rank": _rank(), "single": _single()}

    async def put():
        for m in runs.values():
            await get_archive().put_run(m)
    asyncio.run(put())
    return runs


def _fresh_answers(ollama):
    for _ in range(4):
        ollama.queue("ollama", generate_reply('{"rank": 7}', done_reason="length"))
        ollama.queue("openai", chat_reply('{"rank": 7}', finish_reason="length"))


def _task(definition, name):
    return next(t for t in definition["tasks"] if t["name"] == name)


def _replay(parent, from_task=None, workflow=None):
    """("refused", reason) or ("ran", run id, status)."""
    async def go():
        async with GleitzeitClient(API_URL) as c:
            try:
                plan = await c.replay_workflow(parent, from_task=from_task, workflow=workflow)
            except Exception as e:
                return ("refused", str(e))
            done = await c.wait_for_workflow(plan["workflow_id"], timeout=120)
            return ("ran", plan["workflow_id"], done.status)
    return asyncio.run(go())


def _result(manifest, key):
    entry = next(e for e in manifest["tasks"] if e.get("key") == key)
    raw = entry["state"].get("result")
    return json.loads(raw) if isinstance(raw, str) else raw


def _declined(ollama, outcome, consumer):
    if outcome[0] == "ran":
        delivered = _result(asyncio.run(_manifest(outcome[1])), consumer)
        print(f"RAN {outcome[2]}: requests {len(ollama.inference())}, {consumer} received {delivered!r}")
    assert outcome[0] == "refused", outcome
    assert "differs from the source run's" in outcome[1] and "gz.model_decision" in outcome[1], outcome[1]
    assert len(ollama.inference()) == 0


# --------------------------------------------------------------------------- changed steps

@pytest.mark.parametrize("decision,maximum", [("admits", 6), ("caps", 7), ("hosted_admits", 6)])
def test_a_validator_only_change_is_declined_before_dispatch(ollama, archived, decision, maximum):
    _fresh_answers(ollama)
    definition = submittable(copy.deepcopy(archived["rank"]["definition"]))
    _task(definition, f"{decision}_check")["params"]["schema"]["properties"]["rank"]["maximum"] = maximum
    outcome = _replay(archived["rank"]["workflow_id"], workflow=definition)
    _declined(ollama, outcome, f"{decision}_consumer")
    assert f"decision {decision}" in outcome[1] and "validation" in outcome[1], outcome[1]


@pytest.mark.parametrize("decision,maximum", [("admits", 6), ("caps", 7)])
def test_changing_both_schema_copies_is_declined_before_dispatch(ollama, archived, decision, maximum):
    _fresh_answers(ollama)
    definition = submittable(copy.deepcopy(archived["rank"]["definition"]))
    for step in (f"{decision}_request", f"{decision}_check"):
        _task(definition, step)["params"]["schema"]["properties"]["rank"]["maximum"] = maximum
    outcome = _replay(archived["rank"]["workflow_id"], workflow=definition)
    _declined(ollama, outcome, f"{decision}_consumer")


# --------------------------------------------------------------------------- unchanged playback

@pytest.mark.parametrize("decision", ["admits", "caps", "hosted_admits"])
@pytest.mark.parametrize("step", ["_check", "", "_consumer"])
def test_unchanged_playback_from_validation_or_later_keeps_the_recorded_decision(ollama, archived, decision, step):
    source = archived["rank"]
    outcome = _replay(source["workflow_id"], f"{decision}{step}")
    assert outcome[0] == "ran" and outcome[2] == "completed", outcome
    assert len(ollama.inference()) == 0
    replayed = asyncio.run(_manifest(outcome[1]))
    recorded, now = _result(source, decision), _result(replayed, decision)
    assert (now["status"], now["proposal"]) == (recorded["status"], recorded["proposal"])
    assert _result(replayed, f"{decision}_consumer") == _result(source, f"{decision}_consumer")


def test_a_change_confined_to_a_downstream_consumer_is_allowed(ollama, archived):
    source = archived["rank"]
    definition = submittable(copy.deepcopy(source["definition"]))
    _task(definition, "admits_consumer")["params"]["code"] = "result = {'seen': inputs['d'].get('proposal')}"
    outcome = _replay(source["workflow_id"], workflow=definition)
    assert outcome[0] == "ran" and outcome[2] == "completed", outcome
    assert len(ollama.inference()) == 0
    replayed = asyncio.run(_manifest(outcome[1]))
    assert _result(replayed, "admits_consumer") == {"seen": {"rank": 7}}
    for decision in ("admits", "caps", "hosted_admits"):
        assert _result(replayed, decision)["status"] == _result(source, decision)["status"]


# --------------------------------------------------------------------------- the four replay forms

@pytest.mark.parametrize("explicit", [False, True])
def test_a_full_rerun_of_an_earlier_decision_is_declined(ollama, archived, explicit):
    """No starting task: the replay schedules everything again - declined at the request."""
    _fresh_answers(ollama)
    source = archived["single"]
    definition = submittable(copy.deepcopy(source["definition"])) if explicit else None
    outcome = _replay(source["workflow_id"], workflow=definition)
    assert outcome[0] == "refused" and "would run again" in outcome[1], outcome
    assert len(ollama.inference()) == 0


@pytest.mark.parametrize("explicit", [False, True])
def test_playback_from_the_reading_step_reuses_with_or_without_the_unchanged_definition(ollama, archived, explicit):
    source = archived["single"]
    definition = submittable(copy.deepcopy(source["definition"])) if explicit else None
    outcome = _replay(source["workflow_id"], "choice_read", definition)
    assert outcome[0] == "ran" and outcome[2] == "completed", outcome
    assert len(ollama.inference()) == 0
    replayed = asyncio.run(_manifest(outcome[1]))
    assert _result(replayed, "choice")["status"] == _result(source, "choice")["status"]
