"""
The offline check of structured decisions (gz.model_decision, 0.5.10).

check(manifest) takes a run's manifest - its primary records: the graph, each task's state and
attempts (core/archive.build_manifest, also an archived run) - and recomputes every decision from
them, with no model call:

- the decision's inputs are reconstructed as replay does (task_record.get_input): the request,
  the model task's result (the full delivered text and the completion), the reading, the
  validation;
- the prompt is the model task's own reconstructed input;
- recomputed: the SHA-256 of prompt, answer, original and wire schema; both readings; the
  validation against the original schema; the status and the proposal; the settings and the
  constraint actually in the model task's input; the completion evidence;
- joined to the model task's attempts: a completed attempt whose recorded input fingerprint is
  the model task's input.

Verdict per decision: "verified" (every recomputation matches), "inconsistent" (a mismatch -
each named in `problems`), "incomplete" (a record it needs is missing - never verified), or
"missing" (the decision was never made: its model call or another step failed; the failed step
is named). The decision's own status - accepted or rejected - is reported apart: a legitimate
rejection verifies like an acceptance.

What it rests on: the run's records as stored (Redis or the archive). It cannot establish what
the provider billed, that a request reached the provider exactly once, or that a wholly replaced
set of records is authentic - internal consistency only; seals and the archive (core/evidence.py)
are the integrity layer for that.
"""

import json
from typing import Any, Dict, List, Optional

from . import decision_reader, fingerprint, json_answer, model_request, run_graph
from .task_record import get_input

MODEL_METHODS = ("ollama/generate", "openai/chat")


def _sha(value: Any) -> Optional[str]:
    from ..handlers.json_handler import _sha256
    return _sha256(value)


def _result(entry: Optional[Dict[str, Any]]) -> Any:
    raw = ((entry or {}).get("state") or {}).get("result")
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


async def check(manifest: Dict[str, Any]) -> Dict[str, Any]:
    from .archive import ManifestRedis
    wf = manifest["workflow_id"]
    reader = ManifestRedis(manifest)
    graph = await run_graph.load(reader, wf, cached=False)
    entries: Dict[str, Dict[str, Any]] = {}
    run_problems: List[str] = []
    for entry in manifest.get("tasks") or []:
        tid = entry.get("task_id")
        if tid in entries:
            run_problems.append(f"task {tid} is recorded twice")
        entries[tid] = entry
    nodes = {n["id"]: n for n in (graph.tasks if graph else [])}
    for tid in entries:
        if tid not in nodes:
            run_problems.append(f"task {tid} is recorded but not in the run's graph")
    decisions = []
    for node in nodes.values():
        if node.get("method") != "json/decision":
            continue
        decisions.append(await _check_one(reader, wf, node, nodes, entries))
    verdicts = [d["verdict"] for d in decisions]
    return {"run": wf, "decisions": decisions, "problems": run_problems,
            "verified": not run_problems and all(v == "verified" for v in verdicts),
            "counts": {v: verdicts.count(v) for v in sorted(set(verdicts))}}


def _step(node: Dict[str, Any], nodes: Dict[str, Dict[str, Any]], methods) -> Optional[str]:
    for dep in node.get("dependencies") or []:
        if (nodes.get(dep) or {}).get("method") in methods:
            return dep
    return None


async def _check_one(reader, wf: str, node, nodes, entries) -> Dict[str, Any]:
    did = node["id"]
    model_id = _step(node, nodes, MODEL_METHODS)
    steps = {"request": _step(node, nodes, ("json/model_request",)), "model": model_id,
             "read": _step(node, nodes, ("json/read",)), "check": _step(node, nodes, ("json/validate",))}
    out: Dict[str, Any] = {"decision_id": f"{wf}/{did}", "task": did, "steps": steps,
                           "verdict": "verified", "status": None, "problems": []}
    problems: List[str] = out["problems"]

    def finish(verdict: str) -> Dict[str, Any]:
        out["verdict"] = verdict
        return out

    if any(v is None for v in steps.values()):
        problems.append("the decision's steps are not all in the graph: "
                        + ", ".join(k for k, v in steps.items() if v is None))
        return finish("incomplete")
    entry = entries.get(did)
    state = (entry or {}).get("state") or {}
    if state.get("status") != "completed":
        failed = [f"{k} {steps[k]} {((entries.get(steps[k]) or {}).get('state') or {}).get('status') or 'not recorded'}"
                  for k in ("request", "model", "read", "check")
                  if ((entries.get(steps[k]) or {}).get("state") or {}).get("status") != "completed"]
        problems.append("no decision was made" + (f": {'; '.join(failed)}" if failed else
                                                  f" (decision task {state.get('status') or 'not recorded'})"))
        return finish("missing")
    recorded = _result(entry)
    if not isinstance(recorded, dict):
        problems.append("the decision's record is not readable")
        return finish("incomplete")
    out["status"] = recorded.get("status")

    params, missing = await get_input(reader, wf, did)
    if params is None or missing:
        problems.append("the decision's inputs cannot be reconstructed"
                        + (f" (missing results: {', '.join(missing)})" if missing else ""))
        return finish("incomplete")
    request, answer, reading, validation = (params.get(k) for k in ("request", "answer", "read", "validation"))
    if not all(isinstance(v, dict) for v in (request, answer, reading, validation)):
        problems.append("a step's record is missing or unreadable")
        return finish("incomplete")
    model_input, model_missing = await get_input(reader, wf, model_id)
    if model_input is None or model_missing:
        problems.append("the model task's input cannot be reconstructed")
        return finish("incomplete")

    # identity
    if recorded.get("decision_id") != out["decision_id"]:
        problems.append(f"decision_id {recorded.get('decision_id')!r} is not this run's task {did}")
    primary = params.get("reader")
    if recorded.get("reader") != primary:
        problems.append("the recorded reader is not the one the task was given")

    # the request and what the model task was actually given
    target = model_request.parse_selector(((request.get("target") or {}).get("identity")) or "")
    try:
        again = model_request.prepare(target["identity"], request.get("schema"), request.get("options"),
                                      request.get("constraints") or "require")
    except model_request.RequestError as e:
        problems.append(f"the recorded request is not one the decision would send: {e}")
        again = None
    if again is not None and again != request:
        problems.append("the recorded request differs from the one its own inputs give")
    if (model_input.get("options") or {}) != (request.get("options") or {}):
        problems.append("the settings the model task was given differ from the decision's request")
    if target["provider"] == "ollama":
        if model_input.get("format") != request.get("format"):
            problems.append("the constraint the model task was given differs from the request")
    elif model_input.get("response_format") != request.get("response_format") or \
            model_input.get("endpoint") != target["endpoint"]:
        problems.append("the constraint or endpoint the model task was given differs from the request")
    if model_input.get("model") != target["model"]:
        problems.append("the model the task asked for is not the decision's")

    # hashes from the primary records
    text = answer.get("response")
    expected = {"prompt_sha256": _sha(model_input.get("prompt")), "answer_sha256": _sha(text),
                "schema_sha256": _sha(request.get("schema")), "wire_schema_sha256": _sha(request.get("wire_schema"))}
    for key, value in expected.items():
        if (recorded.get("hashes") or {}).get(key) != value:
            problems.append(f"{key} does not match the recorded {key.split('_')[0]}")
    if recorded.get("answer_chars") != (len(text) if isinstance(text, str) else None):
        problems.append("answer_chars does not match the recorded answer")
    if recorded.get("completion") != answer.get("completion"):
        problems.append("the completion evidence differs from the model task's result")

    # readings, validation, status and proposal - recomputed
    read_again = decision_reader.read_both(text, primary, answer.get("completion"))
    if read_again != reading:
        problems.append("the stored reading differs from a reading of the recorded answer")
    if read_again["readings"] != recorded.get("readings"):
        problems.append("the decision's readings differ from a reading of the recorded answer")
    reached = read_again["accepted"]
    errors = json_answer.validate(read_again["value"], request.get("schema")) if reached else []
    if reached and bool(validation.get("valid")) != (not errors):
        problems.append("the stored validation differs from a validation against the original schema")
    status = "accepted" if reached and not errors else "rejected"
    if recorded.get("status") != status:
        problems.append(f"status {recorded.get('status')!r} - the recorded answer gives {status!r}")
    if recorded.get("proposal") != (read_again["value"] if status == "accepted" else None):
        problems.append("the proposal is not the recorded answer's")
    if (recorded.get("validation") or {}).get("reached") != reached:
        problems.append("validation.reached does not match the reading")

    # the model task's attempts
    attempts = (entries.get(model_id) or {}).get("attempts") or []
    done = [a for a in attempts if a.get("status") == "completed"]
    out["attempts"] = {"observed": len(attempts), "completed": len(done)}
    if not done:
        problems.append("the model task has no completed attempt")
    else:
        fp = fingerprint.fingerprint(model_input, "ollama/v1" if target["provider"] == "ollama" else "openai/v1")
        recorded_fp = done[-1].get("input_fingerprint")
        if recorded_fp and recorded_fp != fp:
            problems.append("the model task's completed attempt was given another input (attempt record mismatch)")
    if (_result(entries.get(model_id)) or {}).get("response") != text:
        problems.append("the model task's stored result is not the answer the decision read")
    return finish("inconsistent" if problems else "verified")


async def check_run(redis, workflow_id: str) -> Dict[str, Any]:
    """check() on a live run's records (or use check() on an archived manifest)."""
    from .archive import build_manifest
    return await check(await build_manifest(redis, workflow_id, events=False))
