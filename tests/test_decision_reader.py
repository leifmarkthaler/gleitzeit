"""
The versioned whole-message readers of a decision.

strict-v1 accepts one complete JSON object with only JSON whitespace around it; compat-v0
reproduces the historical declared-action reading (first `{` to last `}`, decoded once) for
comparison. Neither repairs, and a comparison reading never rescues a rejected primary one.
"""



import pytest

from gleitzeit.core import decision_reader as dr

DONE = {"finish_reason": "stop", "refusal": None}


def strict(text, completion=DONE):
    return dr.read(text, "strict-v1", completion)


def compat(text):
    return dr.read(text, "compat-v0", DONE)


# --------------------------------------------------------------------------- strict-v1

@pytest.mark.parametrize("text", ['{"choice": "open"}', ' \n\t{"choice": "stop"}\r\n ',
                                  '{"choice": "stop", "note": "prose ```json [1] NaN Infinity"}'])
def test_strict_accepts_one_object_and_strings_containing_special_words(text):
    r = strict(text)
    assert r["accepted"] is True and isinstance(r["value"], dict) and r["reason"] is None


def test_a_valid_stop_is_a_proposal():
    assert strict('{"choice": "stop"}')["value"] == {"choice": "stop"}


@pytest.mark.parametrize("text,why", [
    ('{"a": 1, "a": 2}', "duplicate"),
    ('{"a": {"b": 1, "b": 1}}', "duplicate"),
    ('{"a": NaN}', "non-finite"),
    ('{"a": Infinity}', "non-finite"),
    ('{"a": -Infinity}', "non-finite"),
    ('{"a": 1e400}', "overflow"),
    ('{"a": -1e400}', "overflow"),
    ('{"a": 123456789012345678901234567890}', "overflow"),
    ('[{"choice": "open"}]', "not an object"),
    ('```json\n{"choice": "open"}\n```', "not JSON"),
    ('Here it is: {"choice": "open"}', "not JSON"),
    ('{"choice": "open"} {"choice": "stop"}', "not JSON"),
    ('{"choice": "open"}\nthanks', "not JSON"),
    ('{"choice": "op', "not JSON"),
    ('', "empty"),
    (' {"choice": "open"}', "not JSON"),            # a non-JSON whitespace character
])
def test_strict_rejections(text, why):
    r = strict(text)
    assert r["accepted"] is False and r["value"] is None and why in r["reason"]


@pytest.mark.parametrize("completion,why", [
    ({"finish_reason": "length"}, "length"),
    ({"done": True, "done_reason": "length"}, "length"),
    ({"finish_reason": "stop", "refusal": "I can't."}, "refusal"),
    ({"terminal_frame": False, "done": False}, "incomplete"),
    ({"finish_reason": "content_filter"}, "content_filter"),
])
def test_strict_rejects_valid_json_with_an_incomplete_or_refused_completion(completion, why):
    r = strict('{"choice": "open"}', completion)
    assert r["accepted"] is False and r["value"] is None and why in r["reason"]


def test_unknown_completion_metadata_is_kept_distinct_from_a_known_incomplete_one():
    r = strict('{"choice": "open"}', {"finish_reason": None, "missing": ["finish_reason"]})
    assert r["accepted"] is True and r["completion_known"] is False


def test_strict_never_gets_a_non_text():
    assert strict(None)["accepted"] is False


# --------------------------------------------------------------------------- compat-v0

def test_compat_takes_the_first_brace_to_the_last():
    r = compat('Sure! {"choice": "open"} hope this helps')
    assert r["accepted"] is True and r["value"] == {"choice": "open"}


def test_compat_embedded_object_and_duplicate_keys_last_wins():
    r = compat('x {"choice": "open", "inner": {"a": 1}, "choice": "stop"} y')
    assert r["value"] == {"choice": "stop", "inner": {"a": 1}}


@pytest.mark.parametrize("text", ['{"choice": "open"} and {"choice": "stop"}', "no object here", '[1, 2]'])
def test_compat_keeps_the_original_text_when_the_span_is_no_object(text):
    r = compat(text)
    assert r["accepted"] is False and r["value"] is None and r["text"] == text


def test_compat_reads_the_object_inside_an_array_span():
    assert compat('[{"choice": "defer"}]')["value"] == {"choice": "defer"}


def test_compat_keeps_non_finite_values_unambiguously_without_touching_strings():
    r = compat('{"a": NaN, "b": [Infinity, -Infinity], "c": "NaN"}')
    assert r["accepted"] is True
    assert r["value"]["c"] == "NaN"                                   # the quoted string untouched
    assert r["nonfinite"] == [{"path": ["a"], "value": "NaN"}, {"path": ["b", 0], "value": "Infinity"},
                              {"path": ["b", 1], "value": "-Infinity"}]
    assert all(v is None for v in (r["value"]["a"], r["value"]["b"][0], r["value"]["b"][1]))
    import json
    json.dumps(r, allow_nan=False)                                    # JSON-safe


# --------------------------------------------------------------------------- disagreement

def test_strict_and_compat_disagree_and_compat_never_rescues():
    text = 'Answer: {"choice": "open"}'
    s, c = strict(text), compat(text)
    assert s["accepted"] is False and c["accepted"] is True
    both = dr.read_both(text, "strict-v1", DONE)
    assert both["primary"] == "strict-v1" and both["accepted"] is False and both["value"] is None
    assert both["readings"]["compat-v0"]["accepted"] is True


def test_unknown_reader_is_refused():
    with pytest.raises(ValueError):
        dr.read("{}", "lenient", DONE)
