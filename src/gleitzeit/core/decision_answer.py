"""
The answer a structured decision reads: the visible content exactly as the provider delivered it
(gz.model_decision, decision contract 2).

A decision's model call is marked in its task's parameters (`answer_evidence: visible-v1`, set by
gz.model_decision); only such a call records this evidence - an ordinary model task's result is
unchanged. The handler records, beside its usual result:

    visible: {state, text, sha256, chars}
        state   present | empty | null | missing | not_text
                (the content field absent - missing; JSON null - null; "" - empty; a text -
                present; anything else, content parts included, or a text that is not valid
                Unicode - not_text, with `kind` naming what it was; parts are never joined)
        text    the decoded content string, unchanged; None unless present or empty
        sha256  SHA-256 of the text's exact UTF-8 bytes; None unless present or empty
        chars   its length in characters; None unless present or empty
    withheld: the names of separate reasoning fields the reply carried (their values are not kept)

Both readers read `visible`. The display text a hosted handler still makes (its `response`, with
`completion.transformations`) is a derived view: display() derives it again from the original, so
the offline check can confirm it independently of what the handler stored.
"""

import hashlib
import re
from typing import Any, Dict, List, Tuple

EVIDENCE = "visible-v1"
STATES = ("present", "empty", "null", "missing", "not_text")
# provider fields that carry a model's reasoning apart from its answer - never part of the answer
REASONING_FIELDS = ("reasoning", "reasoning_content", "reasoning_details", "thinking", "thoughts")

# the hosted handler's display view (unchanged from the ordinary openai/chat result)
THOUGHT = re.compile(r"<thought>.*?</thought>\s*", re.S)
REMOVED_THOUGHTS = "removed <thought> blocks"
STRIPPED = "stripped surrounding whitespace"

_JSON_KIND = {dict: "object", list: "array", bool: "boolean", int: "number", float: "number"}


def _none(state: str, **more) -> Dict[str, Any]:
    return {"state": state, "text": None, "sha256": None, "chars": None, **more}


def visible(container: Any, field: str) -> Dict[str, Any]:
    """The visible content `container[field]` as delivered (see the module doc)."""
    if not isinstance(container, dict) or field not in container:
        return _none("missing")
    value = container[field]
    if value is None:
        return _none("null")
    if not isinstance(value, str):
        return _none("not_text", kind=_JSON_KIND.get(type(value), type(value).__name__))
    try:
        data = value.encode("utf-8")
    except UnicodeEncodeError:                         # a lone surrogate: not valid Unicode text
        return _none("not_text", kind="invalid text")
    return {"state": "present" if value else "empty", "text": value,
            "sha256": hashlib.sha256(data).hexdigest(), "chars": len(value)}


def is_text(v: Dict[str, Any]) -> bool:
    return isinstance(v, dict) and v.get("state") in ("present", "empty")


def problems(v: Any) -> List[str]:
    """What is inconsistent within a recorded `visible` (its state, text, hash and length)."""
    if not isinstance(v, dict):
        return ["the visible content is not recorded"]
    state, text = v.get("state"), v.get("text")
    if state not in STATES:
        return [f"the visible content's state {state!r} is not one of {', '.join(STATES)}"]
    found: List[str] = []
    if state in ("present", "empty"):
        if not isinstance(text, str) or (state == "empty") != (text == ""):
            return [f"the visible content is {state} but its text does not say so"]
        try:
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        except UnicodeEncodeError:
            return ["the visible text is not valid Unicode"]
        if v.get("sha256") != digest:
            found.append("the visible content's hash is not the SHA-256 of its UTF-8 bytes")
        if type(v.get("chars")) is not int or v.get("chars") != len(text):
            found.append("the visible content's length is not its text's")
    else:
        if any(v.get(k) is not None for k in ("text", "sha256", "chars")):
            found.append(f"the visible content is {state} but carries a text, hash or length")
    extra = set(v) - {"state", "text", "sha256", "chars", "kind"}
    if extra or ("kind" in v) != (state == "not_text"):
        found.append("the visible content has fields it should not have")
    return found


def withheld(container: Any) -> List[str]:
    """The reasoning fields present in a reply (names only)."""
    if not isinstance(container, dict):
        return []
    return sorted(k for k in REASONING_FIELDS if k in container)


def display(text: str, keep_thoughts: bool = False) -> Tuple[str, List[str]]:
    """The hosted handler's display text of a delivered text and the transformations made: <thought>
    blocks removed, then surrounding whitespace stripped (Python's str.strip; U+FEFF is not
    whitespace to it and stays)."""
    transformations: List[str] = []
    if keep_thoughts:
        return text, transformations
    without = THOUGHT.sub("", text)
    if without != text:
        transformations.append(REMOVED_THOUGHTS)
    content = without.strip()
    if content != without:
        transformations.append(STRIPPED)
    return content, transformations
