"""Replay's input comparison and the input fingerprint, at the rules level.

Only a genuine blob reference stands for its content by its digest. Any other mapping with a
`$blob` key is data and is compared in full: a change beside such a key is a different input. An
ordinary input keeps exactly the fingerprint it had before, so the fingerprints in earlier records
stay valid. The earlier fingerprint is computed here independently, from its documented form.
"""

import copy
import hashlib
import json

import pytest

from gleitzeit.core import evidence, fingerprint

REAL_REF = {"$blob": "sha256:" + "a" * 64, "run": "workflow-x"}
EARLIER_FORMAT = "gleitzeit-input-fingerprint/2"


def _earlier_fingerprint(params, files=()):
    """The earlier fingerprint: any mapping with a `$blob` key reduced to that key alone."""
    def plain(value):
        if isinstance(value, dict):
            if "$blob" in value:
                return {"$blob": value["$blob"]}
            return {k: plain(v) for k, v in value.items()}
        if isinstance(value, list):
            return [plain(v) for v in value]
        return value
    body = {"format": EARLIER_FORMAT, "params": plain(params), "files": sorted(list(f) for f in files)}
    data = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()
    return "sha256:" + hashlib.sha256(data).hexdigest()


ORDINARY = pytest.mark.parametrize("params", [
    {"prompt": "hello", "n": 3},
    {"schema": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}},
    {"doc": REAL_REF},
    {"messages": [{"role": "user", "content": "decide"}], "options": {"temperature": 0}},
], ids=["plain", "schema", "real-reference", "model-request"])


@ORDINARY
def test_an_ordinary_input_keeps_its_earlier_fingerprint(params):
    assert fingerprint.fingerprint(params, "llm/v1") == _earlier_fingerprint(params)
    assert fingerprint.same_input(params, "llm/v1") == fingerprint.same_input(copy.deepcopy(params), "llm/v1")


@ORDINARY
def test_the_earlier_rules_reproduce_the_earlier_fingerprint(params):
    assert fingerprint.fingerprint(params, "llm/v1", rules=fingerprint.FORMAT_V2_RULES) == _earlier_fingerprint(params)


def test_a_change_beside_a_literal_blob_key_is_a_different_input():
    before = {"doc": {"$blob": "sample", "revision": 1}}
    after = {"doc": {"$blob": "sample", "revision": 2}}
    assert fingerprint.same_input(before, "llm/v1") != fingerprint.same_input(after, "llm/v1")
    assert fingerprint.fingerprint(before, "llm/v1") != fingerprint.fingerprint(after, "llm/v1")


def test_a_changed_literal_schema_is_a_different_input():
    """A JSON schema that declares a property named `$blob`: its other properties count too."""
    def schema(ranks):
        return {"schema": {"type": "object", "properties": {"rank": {"enum": ranks}, "$blob": {"type": "string"}}}}
    assert fingerprint.same_input(schema([1, 2]), "llm/v1") != fingerprint.same_input(schema([1, 3]), "llm/v1")


def test_a_literal_blob_object_never_equals_a_real_reference():
    literal = {"doc": {"$blob": REAL_REF["$blob"]}}
    assert fingerprint.same_input(literal, "llm/v1") != fingerprint.same_input({"doc": REAL_REF}, "llm/v1")


def test_a_real_reference_still_stands_for_its_content_by_digest():
    other = dict(REAL_REF, run="workflow-y")
    assert fingerprint.same_input({"doc": REAL_REF}, "llm/v1") == fingerprint.same_input({"doc": other}, "llm/v1")


def test_an_input_the_rules_treat_differently_gets_the_new_format():
    """The documented limit: such an input's current fingerprint differs from its earlier one."""
    params = {"doc": {"$blob": "sample", "revision": 1}}
    assert fingerprint.fingerprint(params, "llm/v1") != _earlier_fingerprint(params)
    assert fingerprint.fingerprint(params, "llm/v1", rules=fingerprint.FORMAT_V2_RULES) == _earlier_fingerprint(params)


def test_a_seal_is_checked_under_the_input_rules_it_names():
    assert evidence.input_rules({"seal_schema": 2}) == fingerprint.FORMAT_V2_RULES        # an earlier seal
    assert evidence.input_rules(dict(evidence.RULES)) == fingerprint.CURRENT_RULES        # a seal made now
    assert evidence.RULES["input_fingerprint"] == fingerprint.FORMAT
