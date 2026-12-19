"""
Historical playback compares an earlier decision's steps by JSON type: an integer 1 is not the
boolean true, and 0 is not false, at any depth of a step's parameters - as the JSON validators see
them.

tests/data/decision_contract1_typed_archive.json is one run made and archived before the decision
contract was versioned (synthetic model only): two decisions, each answered `{"rank": 1}` with a
length stop and read with compat-v0 - `by_int` (the schema enumerates rank as [1, 2]: accepted)
and `by_bool` (the same integer type, enumerated as [true, 2]: rejected) - each with a consumer of
its proposal. Put back into the stack's archive and replayed through the real replay API from the
validation step, against a counting synthetic service:

- changing only the first enumeration member of the validation step to the other JSON type
  (1 to true, true to 1) is declined at the replay request, naming the validation step: no new run,
  no provider request, no consumer output;
- an ordinary integer change of that member is declined the same way;
- unchanged playback and a change confined to a consumer keep the recorded decisions;
- both archived originals still verify offline.

The comparison itself is also checked directly: true against 1 and false against 0, nested in a
step's parameters, are differences; the same values with the same types are not.
"""

import asyncio
import copy
import json
from pathlib import Path

import pytest

from gleitzeit import decisions
from gleitzeit.core import decision_contract
from gleitzeit.core.archive import get_archive
from gleitzeit.core.replay import submittable

from model_fakes import generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434
from test_decision_check import _manifest
from test_decision_playback_steps import _declined, _replay, _result, _task

DATA = Path(__file__).parent / "data"
DECISIONS = ("by_int", "by_bool")


def _typed():
    return json.loads((DATA / "decision_contract1_typed_archive.json").read_text())[0]


def _enum(task):
    return task["params"]["schema"]["properties"]["rank"]["enum"]


# --------------------------------------------------------------------------- the comparison itself

def _plan_from_check(definition, decision):
    """The replay plan's reuse of a replay starting at `decision`'s validation step."""
    later = {f"{decision}_check", decision, f"{decision}_consumer"}
    reused = {t["key"] for t in definition["tasks"] if t["key"] not in later}
    return reused, reused


def _problems(original, new, decision):
    reused, recorded = _plan_from_check(original, decision)
    return decision_contract.historical_replay_problems(original, new, reused, recorded)


def test_the_unchanged_definition_has_no_problem():
    source = _typed()["definition"]
    for decision in DECISIONS:
        assert _problems(source, copy.deepcopy(source), decision) == []


@pytest.mark.parametrize("decision,old,new", [("by_int", 1, True), ("by_bool", True, 1)])
def test_true_and_one_differ_in_the_validation_step(decision, old, new):
    source = _typed()["definition"]
    changed = copy.deepcopy(source)
    assert json.dumps(_enum(_task(changed, f"{decision}_check"))[0]) == json.dumps(old)
    _enum(_task(changed, f"{decision}_check"))[0] = new
    found = _problems(source, changed, decision)
    assert found == [f"decision {decision}: its validation step {decision}_check differs from the source run's"], found


@pytest.mark.parametrize("old,new,differs", [(0, False, True), (False, 0, True), (1, True, True),
                                            (0, 0, False), (False, False, False), (True, True, False)])
def test_false_and_zero_differ_at_any_depth(old, new, differs):
    """A nested parameter added to both definitions, set to `old` in the source and `new` in the replay."""
    source = copy.deepcopy(_typed()["definition"])
    _task(source, "by_int_check")["params"]["schema"]["properties"]["rank"]["x-depth"] = {"inner": [old]}
    changed = copy.deepcopy(source)
    _task(changed, "by_int_check")["params"]["schema"]["properties"]["rank"]["x-depth"] = {"inner": [new]}
    found = _problems(source, changed, "by_int")
    assert bool(found) is differs, found
    if differs:
        assert "its validation step by_int_check differs" in found[0], found


def test_key_order_is_not_a_difference():
    source = _typed()["definition"]
    changed = copy.deepcopy(source)
    schema = _task(changed, "by_int_check")["params"]["schema"]
    _task(changed, "by_int_check")["params"]["schema"] = dict(reversed(list(schema.items())))
    assert _problems(source, changed, "by_int") == []


# --------------------------------------------------------------------------- through the replay API

@pytest.fixture
def archived():
    source = _typed()

    async def put():
        await get_archive().put_run(source)
    asyncio.run(put())
    return source


def _fresh_answers(ollama):
    for _ in range(4):
        ollama.queue("ollama", generate_reply('{"rank": 1}', done_reason="length"))


@pytest.mark.parametrize("decision,new", [("by_int", True), ("by_bool", 1)])
def test_a_type_only_change_of_the_validation_enumeration_is_declined(ollama, archived, decision, new):
    _fresh_answers(ollama)
    definition = submittable(copy.deepcopy(archived["definition"]))
    _enum(_task(definition, f"{decision}_check"))[0] = new
    outcome = _replay(archived["workflow_id"], f"{decision}_check", definition)
    _declined(ollama, outcome, f"{decision}_consumer")
    assert f"decision {decision}: its validation step {decision}_check differs" in outcome[1], outcome[1]


@pytest.mark.parametrize("decision", DECISIONS)
def test_an_ordinary_integer_change_of_the_validation_enumeration_is_declined(ollama, archived, decision):
    _fresh_answers(ollama)
    definition = submittable(copy.deepcopy(archived["definition"]))
    _enum(_task(definition, f"{decision}_check"))[0] = 3
    outcome = _replay(archived["workflow_id"], f"{decision}_check", definition)
    _declined(ollama, outcome, f"{decision}_consumer")
    assert f"its validation step {decision}_check differs" in outcome[1], outcome[1]


@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize("explicit", [False, True])
def test_unchanged_playback_from_validation_keeps_the_recorded_decision(ollama, archived, decision, explicit):
    definition = submittable(copy.deepcopy(archived["definition"])) if explicit else None
    outcome = _replay(archived["workflow_id"], f"{decision}_check", definition)
    assert outcome[0] == "ran" and outcome[2] == "completed", outcome
    assert len(ollama.inference()) == 0
    replayed = asyncio.run(_manifest(outcome[1]))
    recorded, now = _result(archived, decision), _result(replayed, decision)
    assert (now["status"], now["proposal"]) == (recorded["status"], recorded["proposal"])
    assert _result(replayed, f"{decision}_consumer") == _result(archived, f"{decision}_consumer")


def test_a_change_confined_to_a_consumer_is_allowed(ollama, archived):
    definition = submittable(copy.deepcopy(archived["definition"]))
    _task(definition, "by_bool_consumer")["params"]["code"] = "result = {'seen': inputs['d'].get('proposal')}"
    outcome = _replay(archived["workflow_id"], workflow=definition)
    assert outcome[0] == "ran" and outcome[2] == "completed", outcome
    assert len(ollama.inference()) == 0
    replayed = asyncio.run(_manifest(outcome[1]))
    assert _result(replayed, "by_bool_consumer") == {"seen": None}
    assert _result(replayed, "by_int_consumer") == {"rank": 1}
    for decision in DECISIONS:
        assert _result(replayed, decision)["status"] == _result(archived, decision)["status"]


def test_the_archived_originals_record_both_outcomes_and_verify_offline():
    source = _typed()
    assert (_result(source, "by_int")["status"], _result(source, "by_int")["proposal"]) == ("accepted", {"rank": 1})
    assert _result(source, "by_bool")["status"] == "rejected" and _result(source, "by_bool").get("proposal") is None
    assert _result(source, "by_int_consumer") == {"rank": 1} and _result(source, "by_bool_consumer") is None
    before = json.dumps(source, sort_keys=True)
    report = asyncio.run(decisions.check(copy.deepcopy(source)))
    assert report["verified"] is True, report
    keys = {e["task_id"]: e.get("key") for e in source["tasks"]}
    assert {keys[d["task"]]: (d["contract"], d["verdict"]) for d in report["decisions"]} == \
        {"by_int": (1, "verified"), "by_bool": (1, "verified")}, report
    assert json.dumps(source, sort_keys=True) == before
