"""
Replay input comparison: a real blob reference and a literal object with the same `$blob` digest compare
unequal for replay, nested inputs included; equal real references in different runs stay equal.
"""

import pytest

from gleitzeit.core import fingerprint

DIGEST = "sha256:" + "a" * 64
REAL = {"$blob": DIGEST, "run": "workflow-one"}
REAL_ELSEWHERE = {"$blob": DIGEST, "run": "workflow-two"}
LITERAL = {"$blob": DIGEST}


@pytest.mark.parametrize("wrap", [lambda v: v, lambda v: {"nested": {"deeper": v}}, lambda v: [1, v]])
def test_a_literal_never_equals_a_real_reference(wrap):
    assert fingerprint.same_input({"x": wrap(REAL)}) != fingerprint.same_input({"x": wrap(LITERAL)})
    assert fingerprint.fingerprint({"x": wrap(REAL)}, "llm/v1") != fingerprint.fingerprint({"x": wrap(LITERAL)}, "llm/v1")


@pytest.mark.parametrize("wrap", [lambda v: v, lambda v: {"nested": [v]}])
def test_equal_real_references_in_different_runs_stay_equal(wrap):
    assert fingerprint.same_input({"x": wrap(REAL)}) == fingerprint.same_input({"x": wrap(REAL_ELSEWHERE)})


def test_the_escape_is_one_to_one():
    a, b = {"$blob": DIGEST}, {"$$blob": DIGEST}
    assert fingerprint.same_input(a) != fingerprint.same_input(b) != fingerprint.same_input(REAL)
    assert fingerprint.same_input({"$schema": "s"}) == '{"$schema":"s"}'      # other `$` keys unchanged
