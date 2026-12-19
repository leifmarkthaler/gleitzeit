"""
Historical playback compares each of an earlier decision's five steps as a whole task - the same
work identity the replay planner uses: method, protocol, parameters, dependencies by key, and the
task's execution settings (map, item limit, join rule, optional, cancel_remaining, replay) with any
map or loop body. Parameters alone are not enough: an empty `map` on the validation step completes
with `[]`, which the final step takes as no validation and rejects - an accepted earlier decision
decided again, as rejected, with no provider request.

Uses the genuine earlier archive tests/data/decision_contract1_typed_archive.json (made by the
builder before the decision contract was versioned; synthetic model only): `by_int` recorded
accepted with proposal {"rank": 1}, `by_bool` recorded rejected. Replays go through the real replay
API against a counting synthetic service, with fresh answers queued so that any dispatch would show:

- a step given an empty map (validation, reading or final), or another execution setting, is
  declined at the replay request, naming that step: no provider request, no new run of the parent,
  no consumer output;
- unchanged playback, a change confined to a consumer and reordered task fields keep the recorded
  decisions with zero requests.
"""

import asyncio
import copy

import pytest
import redis.asyncio as aioredis

from gleitzeit.core import decision_contract, replay as replay_plan
from gleitzeit.core.archive import get_archive
from gleitzeit.core.replay import submittable
from conftest import REDIS_URL

from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic model on localhost:11434
from test_decision_check import _manifest
from test_decision_playback_steps import _replay, _result, _task
from test_decision_playback_types import _fresh_answers, _typed, archived  # noqa: F401

DECISIONS = ("by_int", "by_bool")
STEP = {"validation": "_check", "reading": "_read", "final": ""}


def _children(parent):
    """Replays registered under the parent - in the archive's lineage for an archived parent, under
    the live run otherwise."""
    async def go():
        r = aioredis.from_url(REDIS_URL)
        try:
            return len(await get_archive().replays_of(parent)) + await r.zcard(replay_plan.replays_key(parent))
        finally:
            await r.aclose()
    return asyncio.run(go())


def _replay_counted(ollama, source, from_task, definition):
    """(outcome, new provider requests, new replays of the parent)."""
    requests, children = len(ollama.inference()), _children(source["workflow_id"])
    outcome = _replay(source["workflow_id"], from_task, definition)
    return outcome, len(ollama.inference()) - requests, _children(source["workflow_id"]) - children


def _observed(outcome, decision):
    if outcome[0] != "ran":
        return outcome
    m = asyncio.run(_manifest(outcome[1]))
    return ("ran", outcome[2], _result(m, decision), _result(m, f"{decision}_consumer"))


# --------------------------------------------------------------------------- the comparison itself

@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize("where", ["validation", "reading", "final"])
def test_an_empty_map_is_a_difference_in_the_step(decision, where):
    source = _typed()["definition"]
    changed = copy.deepcopy(source)
    _task(changed, f"{decision}{STEP[where]}")["map"] = []
    reused = {f"{d}{s}" for d in DECISIONS for s in ("_request", "_model", "_read")} - {f"{decision}{STEP[where]}"}
    found = decision_contract.historical_replay_problems(source, changed, reused, reused)
    assert found and found[0].startswith(f"decision {decision}: its "), found
    assert f"{decision}{STEP[where]}" in found[0] or where == "final", found
    assert "differs from the source run's" in found[0], found


@pytest.mark.parametrize("field,value", [("optional", True), ("replay", "always"), ("cancel_remaining", True)])
def test_another_execution_setting_on_the_validation_step_is_a_difference(field, value):
    source = _typed()["definition"]
    changed = copy.deepcopy(source)
    _task(changed, "by_int_check")[field] = value
    reused = {f"{d}{s}" for d in DECISIONS for s in ("_request", "_model", "_read")}
    found = decision_contract.historical_replay_problems(source, changed, reused, reused)
    assert found == ["decision by_int: its validation step by_int_check differs from the source run's"], found


def test_reordered_task_fields_and_run_ids_are_not_a_difference():
    source = _typed()["definition"]
    changed = copy.deepcopy(source)
    changed["tasks"] = [dict(reversed(list(t.items()))) for t in changed["tasks"]]
    reused = {f"{d}{s}" for d in DECISIONS for s in ("_request", "_model", "_read")}
    assert decision_contract.historical_replay_problems(source, changed, reused, reused) == []
    # generated identifiers differ in every load: a fresh id per task, dependencies following it
    ids = {t["id"]: f"fresh-{i}" for i, t in enumerate(changed["tasks"])}
    for t in changed["tasks"]:
        t["id"] = ids[t["id"]]
        t["dependencies"] = [ids[d] for d in t.get("dependencies") or []]
    assert decision_contract.historical_replay_problems(source, changed, reused, reused) == []


# --------------------------------------------------------------------------- through the replay API

@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize("where", ["validation", "reading", "final"])
def test_an_empty_map_on_a_step_is_declined_before_dispatch(ollama, archived, decision, where):
    _fresh_answers(ollama)
    definition = submittable(copy.deepcopy(archived["definition"]))
    step = f"{decision}{STEP[where]}"
    _task(definition, step)["map"] = []
    start = f"{decision}_check" if where == "validation" else (f"{decision}_read" if where == "reading" else decision)
    outcome, requests, children = _replay_counted(ollama, archived, start, definition)
    print(f"EMPTY-MAP {decision} {where}: {_observed(outcome, decision)!r}; requests {requests}; new runs {children}")
    assert outcome[0] == "refused", _observed(outcome, decision)
    assert f"decision {decision}: its " in outcome[1] and "differs from the source run's" in outcome[1], outcome[1]
    assert step in outcome[1], outcome[1]
    assert (requests, children) == (0, 0)


@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize("start", ["_check", "", "_consumer"])
def test_unchanged_playback_keeps_the_recorded_decision(ollama, archived, decision, start):
    outcome, requests, children = _replay_counted(ollama, archived, f"{decision}{start}",
                                                  submittable(copy.deepcopy(archived["definition"])))
    assert outcome[0] == "ran" and outcome[2] == "completed", outcome
    assert (requests, children) == (0, 1)
    m = asyncio.run(_manifest(outcome[1]))
    recorded, now = _result(archived, decision), _result(m, decision)
    assert (now["status"], now.get("proposal")) == (recorded["status"], recorded.get("proposal"))
    assert _result(m, f"{decision}_consumer") == _result(archived, f"{decision}_consumer")


def test_a_consumer_given_a_map_is_still_allowed(ollama, archived):
    """A change confined to tasks after the decision - here an execution setting - is allowed."""
    definition = submittable(copy.deepcopy(archived["definition"]))
    _task(definition, "by_int_consumer")["optional"] = True
    outcome, requests, children = _replay_counted(ollama, archived, None, definition)
    assert outcome[0] == "ran" and outcome[2] == "completed", outcome
    assert (requests, children) == (0, 1)
    m = asyncio.run(_manifest(outcome[1]))
    assert _result(m, "by_int")["status"] == "accepted" and _result(m, "by_int_consumer") == {"rank": 1}
    assert _result(m, "by_bool")["status"] == "rejected"
