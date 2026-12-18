"""
The versioned whole-message readers of a structured decision (gz.model_decision, 0.5.10).

Decision contract 2 (every decision gz.model_decision defines): read_visible(). Both readers read
the original visible content as delivered (core/decision_answer.py) and apply their syntax rule
only. The completion rule is a step of its own, independent of either reader: an explicit
completion failure the provider reported - a non-empty refusal, a length stop, a content filter,
an answer reported not done, a stream without its end - prevents a proposal whichever reader
governs (stage `completion`); both readings stay recorded. An unknown completion fact stays
unknown and does not reject. Nothing is repaired, and no reader stands in for the other.

The earlier form (a decision defined before the contract was versioned - no contract): read() and
read_both() below, unchanged, so such records verify under the rules they were made with.

A reader gets the complete handler-delivered answer (after the handler's documented
transformations, before any extraction or repair) and the completion's evidence, and returns a
reading: accepted or not, the value, the reason. Readers never repair; one reading is primary
(frozen before execution) and the other is recorded for comparison only - it never rescues a
rejected primary reading.

strict-v1
    One complete JSON object with only JSON whitespace (space, tab, line feed, carriage return)
    around it. Rejected: duplicate keys at any depth; NaN, Infinity, -Infinity; a number that
    overflows (a float beyond the double range, an integer beyond signed 64 bits); a top-level
    array or scalar; fences, prose, a trailing value; incomplete input. A visible refusal, a
    length stop, a content filter or an incomplete stream prevents acceptance even when the JSON
    is valid. Unknown completion metadata does not reject; it is reported (completion_known).

compat-v0
    The historical declared-action reading, for comparison: the span from the first `{` through
    the last `}`, decoded once with Python's json (duplicate keys: the last wins). A span that
    decodes to no object keeps the original text (value None). Non-finite numbers are kept as
    None in the value, each listed in `nonfinite` with its path (a list of keys and array
    indexes) and spelling - JSON-safe and unambiguous;
    quoted strings are never rewritten.
"""

import json
import math
from typing import Any, Dict, List, Optional

READERS = ("strict-v1", "compat-v0")
_WS = " \t\n\r"
_INT_LIMIT = 2 ** 63


class _Reject(ValueError):
    pass


def _strict_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise _Reject(f"duplicate key {key!r}")
        out[key] = value
    return out


def _strict_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise _Reject(f"numeric overflow ({text})")
    return value


def _strict_int(text: str) -> int:
    value = int(text)
    if not -_INT_LIMIT <= value < _INT_LIMIT:
        raise _Reject(f"numeric overflow ({text[:24]}...)" if len(text) > 24 else f"numeric overflow ({text})")
    return value


def _no_constant(name: str):
    raise _Reject(f"non-finite number {name}")


def _completion_problem(completion: Optional[Dict[str, Any]]) -> Optional[str]:
    c = completion or {}
    if c.get("refusal"):
        return "the answer is a refusal"
    if c.get("terminal_frame") is False:
        return "incomplete: the stream ended without its terminal frame"
    for key in ("finish_reason", "done_reason"):
        if c.get(key) == "length":
            return "length stop: the answer was cut at the token limit"
        if c.get(key) == "content_filter":
            return "content_filter: the provider withheld or cut the answer"
    if c.get("done") is False:                   # said so explicitly (unknown is None)
        return "incomplete: the service reported the answer not done"
    return None


def _completion_known(completion: Optional[Dict[str, Any]]) -> bool:
    """The service said why the answer ended (hosted finish_reason, Ollama done_reason)."""
    c = completion or {}
    return c.get("finish_reason") is not None or c.get("done_reason") is not None


def _strict(text: Any, completion: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"reader": "strict-v1", "accepted": False, "value": None, "reason": None,
                           "stage": None, "completion_known": _completion_known(completion)}
    # the provider's own cause comes first: a refusal, a length stop or an incomplete answer is
    # why there is no proposal - also when the text is empty or not JSON as well
    problem = _completion_problem(completion)
    if problem:
        out.update(reason=problem, stage="completion")
        return out
    return _strict_syntax(text, out)


def _strict_syntax(text: Any, out: Dict[str, Any]) -> Dict[str, Any]:
    """The syntax rule of strict-v1 alone, written into `out`."""
    out["stage"] = "syntax"
    if not isinstance(text, str):
        out["reason"] = f"not JSON: no text ({type(text).__name__})"
        return out
    if text.strip(_WS) == "":
        out["reason"] = "empty answer"
        return out
    try:
        value = json.loads(text, object_pairs_hook=_strict_pairs, parse_float=_strict_float,
                           parse_int=_strict_int, parse_constant=_no_constant)
    except _Reject as e:
        out["reason"] = str(e)
        return out
    except ValueError as e:                           # json.JSONDecodeError: syntax, trailing data
        out["reason"] = f"not JSON: {e}"
        return out
    if not isinstance(value, dict):
        out["reason"] = f"not an object: the answer is {type(value).__name__}"
        return out
    out.update(accepted=True, value=value, stage=None)
    return out


def _safe(value: Any, path: List[Any], nonfinite: List[Dict[str, Any]]) -> Any:
    """The value with non-finite numbers as None; each recorded with its path as a list of keys
    and array indexes - so "a.b" (one key) and a -> b (two levels) never collide."""
    if isinstance(value, float) and not math.isfinite(value):
        nonfinite.append({"path": list(path),
                          "value": "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")})
        return None
    if isinstance(value, dict):
        return {k: _safe(v, path + [k], nonfinite) for k, v in value.items()}
    if isinstance(value, list):
        return [_safe(v, path + [i], nonfinite) for i, v in enumerate(value)]
    return value


def _compat(text: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"reader": "compat-v0", "accepted": False, "value": None, "reason": None,
                           "stage": "syntax", "text": text, "nonfinite": []}
    if not isinstance(text, str):
        out["reason"] = "no text"
        return out
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        out["reason"] = "no object span"
        return out
    try:
        value = json.loads(text[start:end + 1])
    except ValueError as e:
        out["reason"] = f"the span is not JSON: {e}"
        return out
    if not isinstance(value, dict):
        out["reason"] = "the span is not an object"
        return out
    nonfinite: List[Dict[str, Any]] = []
    out.update(accepted=True, value=_safe(value, [], nonfinite), nonfinite=nonfinite, stage=None)
    out.pop("text")                                   # kept only when nothing was read
    return out


def read(text: Any, reader: str, completion: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if reader == "strict-v1":
        return _strict(text, completion)
    if reader == "compat-v0":
        return _compat(text)
    raise ValueError(f"unknown reader {reader!r} (known: {', '.join(READERS)})")


def read_both(text: Any, primary: str, completion: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Both readings; only the primary decides - the other is recorded for comparison."""
    if primary not in READERS:
        raise ValueError(f"unknown reader {primary!r} (known: {', '.join(READERS)})")
    readings = {name: read(text, name, completion) for name in READERS}
    chosen = readings[primary]
    return {"primary": primary, "accepted": chosen["accepted"], "value": chosen["value"],
            "reason": chosen["reason"], "stage": chosen.get("stage") if not chosen["accepted"] else None,
            "readings": readings,
            "agree": readings["strict-v1"]["value"] == readings["compat-v0"]["value"]}


# --------------------------------------------------------------------------- decision contract 2

def completion_gate(completion: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """{failed, kind, reason, known}: an explicit completion failure (kind: refusal, incomplete,
    length, content_filter) or none; `known`: the service said why the answer ended."""
    c = completion if isinstance(completion, dict) else {}
    kind = None
    if c.get("refusal"):
        kind = "refusal"
    elif c.get("terminal_frame") is False:
        kind = "incomplete"
    elif any(c.get(k) == "length" for k in ("finish_reason", "done_reason")):
        kind = "length"
    elif any(c.get(k) == "content_filter" for k in ("finish_reason", "done_reason")):
        kind = "content_filter"
    elif c.get("done") is False:
        kind = "incomplete"
    reason = _completion_problem(c) if kind else None
    return {"failed": kind is not None, "kind": kind, "reason": reason, "known": _completion_known(c)}


def _no_text(state: str, visible: Dict[str, Any]) -> str:
    if state == "not_text":
        return f"no text: the content is not text ({visible.get('kind') or 'unknown'})"
    return f"no text: the content is {state}"


def _strict_v2(text: Any, state: str, visible: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"reader": "strict-v1", "accepted": False, "value": None, "reason": None, "stage": "syntax"}
    if text is None:
        out["reason"] = _no_text(state, visible)
        return out
    return _strict_syntax(text, out)


def _compat_v2(text: Any, state: str, visible: Dict[str, Any]) -> Dict[str, Any]:
    out = _compat(text)
    if text is None:
        out["reason"] = _no_text(state, visible)
    return out


def read_visible(visible: Any, primary: str, completion: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Both readings of the original visible content; the completion rule; one reader governs."""
    from .decision_answer import STATES, is_text
    from .decision_record import same
    if primary not in READERS:
        raise ValueError(f"unknown reader {primary!r} (known: {', '.join(READERS)})")
    state = visible.get("state") if isinstance(visible, dict) else None
    if state not in STATES:
        raise ValueError("the visible content has no valid state - it is not a decision's answer evidence")
    text = visible.get("text") if is_text(visible) else None
    if is_text(visible) and not isinstance(text, str):
        raise ValueError(f"the visible content is {state} but has no text")
    readings = {"strict-v1": _strict_v2(text, state, visible), "compat-v0": _compat_v2(text, state, visible)}
    gate = completion_gate(completion)
    chosen = readings[primary]
    out: Dict[str, Any] = {"contract": 2, "primary": primary, "answer": {"state": state}, "completion": gate,
                           "readings": readings,
                           "agree": same(readings["strict-v1"]["value"], readings["compat-v0"]["value"])}
    if gate["failed"]:
        out.update(accepted=False, value=None, reason=gate["reason"], stage="completion")
    elif chosen["accepted"]:
        out.update(accepted=True, value=chosen["value"], reason=None, stage=None)
    else:
        out.update(accepted=False, value=None, reason=chosen["reason"], stage=chosen.get("stage") or "syntax")
    return out
