"""
The record of one structured decision (gz.model_decision) - built by the json/decision task and
rebuilt, from the primary records, by the offline check (core/decision_check.py). One function, so
the published record and its recomputation cannot drift apart.
"""

import hashlib
import json
from typing import Any, Dict, Optional


def canonical(value: Any) -> str:
    """JSON text with sorted keys: equal text, equal JSON - true is never 1, false never 0."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def same(a: Any, b: Any) -> bool:
    """JSON equality by type (Python's == takes True for 1 and False for 0)."""
    try:
        return canonical(a) == canonical(b)
    except (TypeError, ValueError):
        return False


def sha256(value: Any) -> Optional[str]:
    """SHA-256 of the exact UTF-8 bytes of a text; of the canonical JSON of anything else; None for None."""
    if value is None:
        return None
    data = value if isinstance(value, str) else canonical(value)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def assemble(run: str, task_id: str, request: Dict[str, Any], answer: Dict[str, Any], reading: Dict[str, Any],
             validation: Dict[str, Any], prompt: Any, reader: str) -> Dict[str, Any]:
    """The decision: accepted (with the proposal) or rejected (with the stage and the reason) - never
    a proposal made up from a rejected answer - and the evidence to check it offline."""
    text = answer.get("response")
    completion = answer.get("completion")
    reached = bool(reading.get("accepted"))
    valid = bool(validation.get("valid")) if reached else None
    if not reached:
        status = "rejected"
        rejection = {"stage": reading.get("stage") or "syntax", "reason": reading.get("reason")}
    elif not valid:
        status = "rejected"
        rejection = {"stage": "schema", "reason": "; ".join(validation.get("errors") or []) or "not valid"}
    else:
        status, rejection = "accepted", None
    return {
        "decision_id": f"{run}/{task_id}",
        "status": status,
        "proposal": reading.get("value") if status == "accepted" else None,
        "rejection": rejection,
        "reader": reader,
        "readings": reading.get("readings"),
        "readers_agree": reading.get("agree"),
        "validation": {"reached": reached, "valid": valid,
                       "errors": (validation.get("errors") or []) if reached else []},
        "model": {**(request.get("target") or {}),
                  "reported_model": (completion or {}).get("reported_model"),
                  "response_id": (completion or {}).get("response_id")},
        "completion": completion,
        "request": {"options": request.get("options"), "think": request.get("think"),
                    "omitted": request.get("omitted"), "constraints": request.get("constraints"),
                    "schema": request.get("schema"), "wire_schema": request.get("wire_schema"),
                    "translations": request.get("translations")},
        "hashes": {"prompt_sha256": sha256(prompt), "answer_sha256": sha256(text),
                   "schema_sha256": sha256(request.get("schema")),
                   "wire_schema_sha256": sha256(request.get("wire_schema"))},
        "answer_chars": len(text) if isinstance(text, str) else None,
    }
