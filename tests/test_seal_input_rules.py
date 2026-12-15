"""
M91-12 (GPT-125): a seal is verified with the input-fingerprint rules it was made with.

v0.5.9's seals record no rules and are checked with rules 2 (its own): the unchanged historical
manifest tests/old-blob.json verifies (tests/test_m91_reader.py). Here the negative controls: a
genuine change to that historical data still fails verification. And new seals record rules 3,
while an ordinary input keeps v0.5.9's fingerprint byte for byte.
"""

import copy
import json
from pathlib import Path

import pytest

from gleitzeit.core import evidence, fingerprint

MANIFEST = Path(__file__).with_name("old-blob.json")


def _manifest():
    return json.loads(MANIFEST.read_bytes())


def _task(manifest, *, literal: bool):
    """The task whose result is the literal `{"$blob": ...}` object, or the other one."""
    for entry in manifest["tasks"]:
        result = str(entry.get("state", {}).get("result", ""))
        if ("$blob" in result) == literal:
            return entry
    raise AssertionError("fixture changed")


def _set_result(entry, value):
    state = entry["state"]
    state["result"] = json.dumps(value) if isinstance(state["result"], str) else value


@pytest.mark.redis
async def test_the_unchanged_historical_seal_verifies_with_its_own_rules():
    check = await evidence.verify(_manifest())
    assert check["chain_verified"] and check["verified"], check.get("problems")


@pytest.mark.redis
@pytest.mark.parametrize("change", ["literal-document", "dependent-result"])
async def test_a_changed_historical_record_still_fails(change):
    manifest = _manifest()
    if change == "literal-document":
        # the document the upgrade regression was about: change its data next to `$blob`
        entry = _task(manifest, literal=True)
        _set_result(entry, {"$blob": "sample", "revision": 7})
    else:
        entry = _task(manifest, literal=False)
        _set_result(entry, 3)
    check = await evidence.verify(manifest)
    assert check["chain_verified"]                     # the seals themselves are intact
    assert not check["verified"], "a change to historical data passed verification"
    assert check.get("changed")


def test_a_v059_seal_names_no_rules_and_is_checked_with_rules_2():
    envelope = _manifest()["seals"][-1]["envelope"]
    assert "input_fingerprint" not in envelope
    assert evidence.input_rules(envelope) == fingerprint.FORMAT_V2_RULES


def test_new_seals_record_rules_3():
    assert evidence.RULES["input_fingerprint"] == fingerprint.FORMAT
    assert evidence.input_rules(dict(evidence.RULES)) == fingerprint.CURRENT_RULES


@pytest.mark.parametrize("params", [
    {"prompt": "hello", "n": 3},
    {"schema": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}},
    {"doc": {"$blob": "sha256:" + "a" * 64, "run": "workflow-x"}},          # a real reference
])
def test_an_ordinary_input_keeps_its_v059_fingerprint(params):
    assert fingerprint.fingerprint(params, "llm/v1") == fingerprint.fingerprint(params, "llm/v1", rules=2)


def test_an_input_the_rules_treat_differently_gets_the_rules_3_format():
    params = {"doc": {"$blob": "sample", "revision": 1}}
    old, new = (fingerprint.fingerprint(params, "llm/v1", rules=r) for r in (2, 3))
    changed = copy.deepcopy(params)
    changed["doc"]["revision"] = 2
    assert fingerprint.fingerprint(changed, "llm/v1", rules=2) == old      # v0.5.9 could not tell
    assert fingerprint.fingerprint(changed, "llm/v1") != new                # rules 3 can
