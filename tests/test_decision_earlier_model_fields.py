"""
An earlier decision's model result has no `visible` and no `withheld` field.

Offline, on copies of the genuine earlier archive `contract1_single` (made before the decision
contract was versioned). In a copy, one top-level field is added to one stored model result -
`visible: null` or `withheld: null`, on the local (`choice_model`) or the hosted (`hosted_model`)
record, separately. The field reaches the decision's resolved answer. Such a decision is then
inconsistent, for a reason naming the field; the run is not verified; the neighbouring decision
still verifies. The untouched original verifies. No model request is made.
"""

import asyncio
import copy
import json
import socket
from pathlib import Path

import pytest

from gleitzeit import decisions
from gleitzeit.core.archive import ManifestRedis
from gleitzeit.core.task_record import get_input

FIXTURE = Path(__file__).parent / "data" / "decision_contract1_archives.json"


def _genuine():
    return next(m for m in json.loads(FIXTURE.read_text()) if m["name"] == "contract1_single")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("the offline check opened a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)


def _entry(manifest, key):
    return next(e for e in manifest["tasks"] if e["key"] == key)


def _add_field(entry, field):
    raw = entry["state"]["result"]
    value = json.loads(raw) if isinstance(raw, str) else raw
    assert field not in value                       # an earlier model result has none of them
    value[field] = None
    entry["state"]["result"] = json.dumps(value, ensure_ascii=False) if isinstance(raw, str) else value


def _by_key(manifest, report):
    keys = {e["task_id"]: e.get("key") for e in manifest["tasks"]}
    return {keys[d["task"]]: d for d in report["decisions"]}


def test_the_untouched_earlier_record_verifies():
    report = asyncio.run(decisions.check(_genuine()))
    assert report["verified"] and {d["contract"] for d in report["decisions"]} == {1}


@pytest.mark.parametrize("field", ["visible", "withheld"])
@pytest.mark.parametrize("decision,neighbour", [("choice", "hosted"), ("hosted", "choice")])
def test_a_current_only_field_on_an_earlier_model_result_is_named(field, decision, neighbour):
    original = _genuine()
    altered = copy.deepcopy(original)
    _add_field(_entry(altered, f"{decision}_model"), field)

    # the field reaches the decision's resolved answer
    params, missing = asyncio.run(get_input(ManifestRedis(altered), altered["workflow_id"],
                                            _entry(altered, decision)["task_id"]))
    assert missing == [] and field in params["answer"] and params["answer"][field] is None

    report = asyncio.run(decisions.check(altered))
    assert report["verified"] is False
    by_key = _by_key(altered, report)
    bad = by_key[decision]
    print(f"EARLIER MODEL FIELD {decision}.{field}: {bad['verdict']} - {bad['problems']}")
    assert bad["verdict"] == "inconsistent" and any(field in p for p in bad["problems"]), bad
    assert by_key[neighbour]["verdict"] == "verified", by_key[neighbour]
    assert json.dumps(original, sort_keys=True) == json.dumps(_genuine(), sort_keys=True)
