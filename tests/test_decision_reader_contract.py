"""
An earlier record's reading step names no contract; a named null is not the same as an absent one.

Offline, on scratch copies of the genuine earlier archive `contract1_single`
(tests/data/decision_contract1_archives.json, made before the decision contract was versioned).
In a copy, one reading step - `choice_read` or `hosted_read`, separately - is given a named
`contract` in every stored copy of its definition, while its final decision step stays unversioned
as recorded. The resolved input of that reading step contains the named value. Then:

- a named null and a named unsupported number (3) are each a reading-specific inconsistency of
  that decision; the run is not verified; the neighbouring decision still verifies;
- the original, whose reading names no contract, verifies;
- no model request is made, and the archive data's bytes stay unchanged.
"""

import asyncio
import copy
import hashlib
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


def _name_contract(manifest, key, value):
    """Write `contract: value` into every stored copy of task `key`'s definition."""
    copies = []
    for obj in manifest["graph"]["objects"].values():
        if isinstance(obj, dict) and "params" in obj and key in (obj.get("key"), obj.get("name")):
            copies.append(obj)
        for t in (obj.get("tasks") or []) if isinstance(obj, dict) else []:
            if isinstance(t, dict) and key in (t.get("key"), t.get("name")):
                copies.append(t)
    copies += [t for t in manifest["definition"]["tasks"] if t.get("key") == key]
    assert copies
    for t in copies:
        t["params"]["contract"] = value


def _task_id(manifest, key):
    return next(e["task_id"] for e in manifest["tasks"] if e["key"] == key)


def _by_key(manifest, report):
    keys = {e["task_id"]: e.get("key") for e in manifest["tasks"]}
    return {keys[d["task"]]: d for d in report["decisions"]}


def test_the_genuine_record_with_no_reader_contract_verifies():
    before = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    report = asyncio.run(decisions.check(_genuine()))
    assert report["verified"], report
    assert {d["contract"] for d in report["decisions"]} == {1}
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("value", [None, 3])
@pytest.mark.parametrize("read_key,decision,neighbour", [("choice_read", "choice", "hosted"),
                                                         ("hosted_read", "hosted", "choice")])
def test_a_named_reader_contract_is_not_an_earlier_record(read_key, decision, neighbour, value):
    before = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    original = _genuine()
    altered = copy.deepcopy(original)
    _name_contract(altered, read_key, value)

    # the resolved reader input names the contract; the final decision step stays unversioned
    params, missing = asyncio.run(get_input(ManifestRedis(altered), altered["workflow_id"], _task_id(altered, read_key)))
    assert missing == [] and "contract" in params and params["contract"] == value
    final, _ = asyncio.run(get_input(ManifestRedis(altered), altered["workflow_id"], _task_id(altered, decision)))
    assert "contract" not in final

    report = asyncio.run(decisions.check(altered))
    assert report["verified"] is False
    by_key = _by_key(altered, report)
    bad = by_key[decision]
    print(f"READER CONTRACT {read_key}={value!r}: {bad['verdict']} - {bad['problems']}")
    assert bad["verdict"] == "inconsistent"
    assert any("reading" in p and "contract" in p for p in bad["problems"]), bad["problems"]
    assert by_key[neighbour]["verdict"] == "verified", by_key[neighbour]
    assert json.dumps(original, sort_keys=True) == json.dumps(_genuine(), sort_keys=True)
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == before
