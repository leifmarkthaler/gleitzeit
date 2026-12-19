"""
The offline check of structured decisions (gz.model_decision).

check(manifest) takes a run's manifest - its primary records: the graph, each task's state and
attempts (core/archive.build_manifest, also an archived run) - and rebuilds every decision from
them, with no model call, comparing by JSON type (true is never 1, false never 0):

- the request: re-prepared from the request task's own reconstructed input, compared whole;
- the model call: the model, endpoint, settings, think, constraint the model task was actually
  given (its reconstructed input) against the request;
- the reading: both readers rerun on the model task's stored answer and completion, compared
  whole with the read task's result;
- the validation: the parsed proposal validated again against the original schema, compared whole
  with the check task's result;
- the decision record: assembled again from those parts (core/decision_record.py) and compared
  whole with the stored record - every published field;
- the attempts of all five steps: each completed step has its attempts, numbered 1..n without a
  gap, n equal to the task's attempt counter, each with its execution id (unique in the run),
  exactly one completed attempt - the last one, the task's own recorded execution; earlier ones
  ended without a result (failed, interrupted, lost, discarded). The model task's completed
  attempt carries the input fingerprint of its reconstructed input.

- the execution facts recorded twice: the model task's result against its completion record and
  the request - Ollama's recorded effective options and model; the hosted endpoint, finish reason,
  delivered message content and reported model (the requested and the reported model are kept
  apart; a fact the provider did not send stays unknown; documented transformations are part of
  the record) - and each step's own run id.

The contract: a decision names its contract in its own definition (`contract: 2`, every decision
gz.model_decision defines) - the source decides which rules apply, never the record. Contract 2:
the model task is marked as the decision's call, the reading reads its visible content, and the
record says `format: 2`; the visible content is checked within itself (state, text, the SHA-256 of
its UTF-8 bytes, length), the display text and its transformations are derived again from it
(core/decision_answer.display), no separate reasoning field is in the stored result, and both
readings and the completion rule are recomputed from the visible content. A decision without a
contract is the earlier form (recorded before the contract was versioned): it is checked under the
rules it was made with - its display text read, no format field - and never rewritten. Any part of
one form in a decision of the other (a marked model call, a visible reading, a format field where
the source names no contract; a record without its format, or a model result without its visible
content, where it names contract 2) is a contradiction. `contract` in the report: 2, or 1 for the
earlier form.

A replay can reuse some of a decision's steps from its source run. Each step is classified from
its own record: `reused_steps` names the reused ones with their source; `model_execution` says
whether the model call ran in this run (`fresh`, with its attempts), was reused (`reused`: the
answer is the source run's) or did not complete (`missing`). Everything recorded in this run is
still recomputed; a reused step's attempts are the source run's and are not looked for here.

Contradictions the check also names: a hosted message's refusal that is not its completion
record's; an attempt whose status contradicts the structured failure record it carries
(_failure_record_problems) - on decided decisions and on missing ones, whose verdict is then
`inconsistent`; a decision record whose field set is not its contract's (compared before the
values, so a deleted null field is not mistaken for an unchanged one).

A decision that was not made says why (`failure`, see _failure_of): the first step that did not
complete and, for the model call, what each failed attempt recorded - a refusal by the worker
before sending, a connection that could not be made, delivery uncertain, an HTTP failure, an
unusable reply - from the attempt records, live or archived.

Verdicts per decision:
  verified      every recomputation matches; the model call, if any, ran in this run
  inconsistent  a contradiction (each named in `problems`)
  incomplete    a record the check needs is missing or malformed (never verified)
  missing       the decision was never made - its model call or another step failed (named)
  reused        consistent, but the model answer was reused from another run (replay): not a
                fresh model call here - its evidence is the source run's; check that run
                (cross-run verification is not done here)

The run is verified only when it has evidence (a graph and its task records), every graph task is
recorded, no task is recorded twice, and every decision is verified. A run whose map had no items
has no decisions and verifies; a run id without records does not. A malformed decision is reported
on its own; the others are still checked.

Limits: internal consistency of the stored records. It cannot establish what a provider billed,
that a request reached the provider exactly once, or that a wholly replaced, self-consistent set of
records is authentic - seals and the archive (core/evidence.py) are the integrity layer for that.
Fixture-level request counts (what a provider saw) are not in the records; the attempt counts are
what Gleitzeit observed.
"""

import json
from typing import Any, Dict, List, Optional

from . import decision_answer, decision_reader, decision_record, fingerprint, json_answer, model_request, run_graph
from .task_record import get_input

MODEL_METHODS = ("ollama/generate", "openai/chat")
STEP_METHODS = {"request": ("json/model_request",), "model": MODEL_METHODS, "read": ("json/read",),
                "check": ("json/validate",)}
ENDED_WITHOUT_RESULT = ("failed", "interrupted", "lost", "discarded", "cancelled", "invalid_json")
same = decision_record.same


def _result(entry: Optional[Dict[str, Any]]) -> Any:
    import json
    raw = ((entry or {}).get("state") or {}).get("result")
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


async def check(manifest: Dict[str, Any]) -> Dict[str, Any]:
    from .archive import ManifestRedis
    wf = manifest.get("workflow_id")
    out: Dict[str, Any] = {"run": wf, "decisions": [], "problems": [], "verified": False, "counts": {}}
    problems: List[str] = out["problems"]
    if not wf:
        problems.append("the manifest names no run")
        return out
    reader = ManifestRedis(manifest)
    try:
        graph = await run_graph.load(reader, wf, cached=False)
    except Exception as e:                                      # malformed graph records
        graph = None
        problems.append(f"the run's graph cannot be read: {type(e).__name__}: {e}")
    tasks = manifest.get("tasks")
    if graph is None or not isinstance(tasks, list) or not tasks:
        problems.append("no evidence for this run: no graph or no task records")
        return out
    entries: Dict[str, Dict[str, Any]] = {}
    for entry in tasks:
        tid = (entry or {}).get("task_id")
        if tid in entries:
            problems.append(f"task {tid} is recorded twice")
        entries[tid] = entry
    nodes = {n["id"]: n for n in graph.tasks}
    for tid in entries:
        if tid not in nodes:
            problems.append(f"task {tid} is recorded but not in the run's graph")
    for tid in nodes:
        if tid not in entries:
            problems.append(f"task {tid} is in the graph but has no record")
    executions = _execution_owners(entries)
    for tid, owners in executions.items():
        if len(owners) > 1:
            problems.append(f"execution {tid} is recorded for several tasks: {', '.join(sorted(owners))}")
    for node in nodes.values():
        if node.get("method") != "json/decision":
            continue
        try:
            result = await _check_one(reader, wf, node, nodes, entries)
        except Exception as e:                                  # malformed evidence: diagnose, go on
            result = {"decision_id": f"{wf}/{node['id']}", "task": node["id"], "steps": {}, "status": None,
                      "contract": None, "failure": None,
                      "verdict": "incomplete", "problems": [f"the decision's records are malformed: "
                                                            f"{type(e).__name__}: {e}"]}
        out["decisions"].append(result)
    verdicts = [d["verdict"] for d in out["decisions"]]
    out["counts"] = {v: verdicts.count(v) for v in sorted(set(verdicts))}
    out["verified"] = not problems and all(v == "verified" for v in verdicts)
    return out


def _execution_owners(entries: Dict[str, Dict[str, Any]]) -> Dict[str, set]:
    """Which tasks record each execution id - well-formed ids only; a malformed attempt or id is
    diagnosed with its own decision (_attempt_problems), never here."""
    owners: Dict[str, set] = {}
    for tid, entry in entries.items():
        attempts = (entry or {}).get("attempts") if isinstance(entry, dict) else None
        for attempt in attempts if isinstance(attempts, list) else []:
            ex = attempt.get("execution_id") if isinstance(attempt, dict) else None
            if isinstance(ex, str) and ex:
                owners.setdefault(ex, set()).add(tid)
    return owners


FAILURE_FIELDS = ("kind", "code", "status", "exception")


def _failure_record_problems(name: str, attempts: Any) -> List[str]:
    """Each attempt's status against the structured failure record it carries
    (core/decision_answer.failure): only a decision's model call records one, only on a failed
    attempt, with exactly its fields, a known kind, and an HTTP status exactly when the provider
    answered with an error. An attempt without such a record (recorded before it existed, or ended
    by its worker) is unclassified - not a contradiction."""
    found: List[str] = []
    for n, a in enumerate(attempts if isinstance(attempts, list) else [], start=1):
        if not isinstance(a, dict) or "failure" not in a:
            continue
        f = a["failure"]
        where = f"{name}: attempt {n}'s failure record"
        if name != "model":
            found.append(f"{where}: only a decision's model call records one")
        if not isinstance(f, dict) or set(f) != set(FAILURE_FIELDS):
            found.append(f"{where} does not have exactly the fields {', '.join(FAILURE_FIELDS)}")
            continue
        if a.get("status") != "failed":
            found.append(f"{where}: the attempt is {a.get('status')!r}, but it records how it failed")
        kind, status = f.get("kind"), f.get("status")
        if kind not in decision_answer.FAILURE_KINDS:
            found.append(f"{where}: unknown kind {kind!r}")
        elif kind == "http_error":
            if type(status) is not int or not 100 <= status <= 599 or status == 200:
                found.append(f"{where}: an HTTP failure needs the provider's error status, not {status!r}")
        elif status is not None:
            found.append(f"{where}: {kind} has no HTTP status, but {status!r} is recorded")
        if f.get("code") is not None and not isinstance(f.get("code"), str):
            found.append(f"{where}: the code is not a text")
        if not isinstance(f.get("exception"), str):
            found.append(f"{where}: the exception is not named")
    return found


def _source(reused_from: Any) -> Dict[str, Any]:
    """`reused_from` is "<run>/<task>"."""
    run, _, task = str(reused_from).partition("/")
    return {"run": run, "task": task or None}


def _step(node: Dict[str, Any], nodes: Dict[str, Dict[str, Any]], methods) -> Optional[str]:
    for dep in node.get("dependencies") or []:
        if (nodes.get(dep) or {}).get("method") in methods:
            return dep
    return None


def _attempt_problems(name: str, entry: Dict[str, Any], fingerprint_of: Optional[str] = None) -> List[str]:
    """The task's attempts bound to its own winning execution (see the module doc)."""
    state = entry.get("state") or {}
    attempts = entry.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        return [f"{name}: no attempt is recorded"]
    found: List[str] = []
    if not all(isinstance(a, dict) for a in attempts):
        return [f"{name}: an attempt record is malformed"]
    numbers = [a.get("attempt") for a in attempts]
    if not same(numbers, list(range(1, len(attempts) + 1))):          # true is not 1
        found.append(f"{name}: attempts are numbered {numbers}, not 1..{len(attempts)}")
    counter = state.get("attempts")
    if counter is None or str(counter) != str(len(attempts)):
        found.append(f"{name}: the task counted {counter} attempts, {len(attempts)} are recorded")
    ids = [a.get("execution_id") for a in attempts]
    if any(not isinstance(i, str) or not i for i in ids):
        found.append(f"{name}: an attempt has no well-formed execution id: {[i for i in ids if not isinstance(i, str) or not i]}")
    good = [i for i in ids if isinstance(i, str) and i]
    if len(set(good)) != len(good):
        found.append(f"{name}: one execution is recorded as several attempts")
    completed = [a for a in attempts if a.get("status") == "completed"]
    if len(completed) != 1:
        found.append(f"{name}: {len(completed)} completed attempts - exactly one is required")
    elif completed[0] is not attempts[-1]:
        found.append(f"{name}: the completed attempt is not the last one")
    others = [a.get("status") for a in attempts[:-1]]
    if any(s not in ENDED_WITHOUT_RESULT for s in others):
        found.append(f"{name}: an earlier attempt ended {others} - not without a result")
    if completed and not same(state.get("execution_id"), completed[-1].get("execution_id")):
        found.append(f"{name}: the completed attempt is not the task's recorded execution")
    found.extend(_failure_record_problems(name, attempts))
    if fingerprint_of is not None and completed:
        recorded = completed[-1].get("input_fingerprint")
        if not recorded:
            found.append(f"{name}: the completed attempt has no input fingerprint")
        elif recorded != fingerprint_of:
            found.append(f"{name}: the completed attempt was given another input")
    return found


async def _check_one(reader, wf: str, node, nodes, entries) -> Dict[str, Any]:
    did = node["id"]
    steps = {name: _step(node, nodes, methods) for name, methods in STEP_METHODS.items()}
    out: Dict[str, Any] = {"decision_id": f"{wf}/{did}", "task": did, "steps": steps,
                           "verdict": "verified", "status": None, "contract": None, "problems": [], "attempts": {},
                           "model_execution": None, "reused_steps": {}, "failure": None}
    problems: List[str] = out["problems"]

    def finish(verdict: str) -> Dict[str, Any]:
        out["verdict"] = verdict
        return out

    if any(v is None for v in steps.values()):
        problems.append("the decision's steps are not all in the graph: "
                        + ", ".join(k for k, v in steps.items() if v is None))
        return finish("incomplete")
    all_steps = dict(steps, decision=did)
    states = {k: ((entries.get(t) or {}).get("state") or {}) for k, t in all_steps.items()}

    # each step from its own record: reused from a source run, or run here
    reused = {k: _source(s["reused_from"]) for k, s in states.items() if s.get("reused_from")}
    out["reused_steps"] = reused
    if "model" in reused:
        out["model_execution"] = "reused"
    elif states["model"].get("status") == "completed":
        out["model_execution"] = "fresh"
    else:
        out["model_execution"] = "missing"
    for k, tid in all_steps.items():
        own = states[k].get("workflow_id")
        if own is not None and own != wf:
            problems.append(f"{k}: the task's record belongs to run {own}, not {wf}")

    if states["decision"].get("status") != "completed":
        failed = [f"{k} {all_steps[k]} {states[k].get('status') or 'not recorded'}"
                  for k in ("request", "model", "read", "check") if states[k].get("status") != "completed"]
        problems.append("no decision was made" + (f": {'; '.join(failed)}" if failed else
                                                  f" (decision task {states['decision'].get('status') or 'not recorded'})"))
        out["failure"] = _failure_of(all_steps, states, entries)
        contradictions = [p for k, tid in all_steps.items()
                          for p in _failure_record_problems(k, (entries.get(tid) or {}).get("attempts"))]
        problems.extend(contradictions)
        return finish("inconsistent" if contradictions else "missing")
    for k in ("request", "model", "read", "check"):
        if states[k].get("status") != "completed":
            problems.append(f"the decision completed but its {k} step is {states[k].get('status') or 'not recorded'}")

    recorded = _result(entries.get(did))
    if not isinstance(recorded, dict):
        problems.append("the decision's record is not readable")
        return finish("incomplete")
    out["status"] = recorded.get("status")

    params, missing = await get_input(reader, wf, did)
    request_input, missing_r = await get_input(reader, wf, steps["request"])
    model_input, missing_m = await get_input(reader, wf, steps["model"])
    read_input, missing_d = await get_input(reader, wf, steps["read"])
    if params is None or missing or request_input is None or missing_r or model_input is None or missing_m \
            or read_input is None or missing_d:
        gone = missing + missing_r + missing_m + missing_d
        problems.append("the decision's inputs cannot be reconstructed"
                        + (f" (missing results: {', '.join(gone)})" if gone else ""))
        return finish("incomplete")
    request, answer, reading, validation = (params.get(k) for k in ("request", "answer", "read", "validation"))
    if not all(isinstance(v, dict) for v in (request, answer, reading, validation)):
        problems.append("a step's record is missing or unreadable")
        return finish("incomplete")
    primary = params.get("reader")

    # the contract, from the decision's own definition (its source) - never from its record
    contract = params.get("contract")
    if "contract" in params and contract != 2:
        # an explicit null or another value is no record format: neither current nor earlier evidence
        problems.append(f"the decision names an unsupported contract {contract!r} - neither the current "
                        "contract nor an earlier record (which names none)")
        return finish("inconsistent")
    out["contract"] = 2 if contract == 2 else 1
    problems.extend(_contract_problems(contract, model_input, read_input, recorded))

    # the request, re-prepared from the request task's own input
    try:
        again = model_request.prepare(request_input.get("model"), request_input.get("schema"),
                                      request_input.get("options"), request_input.get("constraints") or "require")
    except model_request.RequestError as e:
        problems.append(f"the request task's input is not one a decision would send: {e}")
        return finish("inconsistent")
    if not same(again, request):
        problems.append("the stored request differs from the one its own input gives")
    target = again["target"]

    # what the model task was actually given
    if model_input.get("model") != target["model"]:
        problems.append("the model task asked for another model than the decision's")
    if not same(model_input.get("options") or {}, again["options"]):
        problems.append("the settings the model task was given differ from the request")
    if target["provider"] == "ollama":
        if not same(model_input.get("format"), again["format"]):
            problems.append("the constraint the model task was given differs from the request")
        if not same(model_input.get("think"), again["think"]):
            problems.append("the think setting the model task was given differs from the request")
    else:
        if not same(model_input.get("response_format"), again["response_format"]):
            problems.append("the constraint the model task was given differs from the request")
        if model_input.get("endpoint") != target["endpoint"]:
            problems.append("the model task was sent to another endpoint than the decision's")

    # the reading and the validation, recomputed from the model task's stored answer
    model_result = _result(entries.get(steps["model"]))
    if not isinstance(model_result, dict):
        problems.append("the model task's result is not readable")
        return finish("incomplete")
    if contract == 2:
        if not same(model_result, answer):
            problems.append("the answer the decision read is not the model task's stored result")
        visible = model_result.get("visible")
        found = decision_answer.problems(visible)
        if found:
            problems.extend(f"model: {p}" for p in found)
        if not isinstance(visible, dict):
            return finish("inconsistent")
        if not same(read_input.get("visible"), visible):
            problems.append("the reading was given other content than the model task's visible content")
        problems.extend(_derived_problems(target, model_input, model_result, visible))
        try:
            read_again = decision_reader.read_visible(visible, primary, model_result.get("completion"))
        except ValueError as e:
            problems.append(f"the visible content cannot be read: {e}")
            return finish("inconsistent")
    else:
        # fields only the current contract records: an earlier model result has none of them
        for field in ("visible", "withheld"):
            if field in model_result:
                problems.append(f"model: an earlier decision's model result has the field {field!r}, which "
                                "only the current contract records")
        if not same(model_result.get("response"), answer.get("response")) or \
                not same(model_result.get("completion"), answer.get("completion")):
            problems.append("the answer the decision read is not the model task's stored result")
        read_again = decision_reader.read_both(model_result.get("response"), primary, model_result.get("completion"))
    if not same(read_again, reading):
        problems.append("the stored reading differs from a reading of the stored answer")
    errors = json_answer.validate(read_again["value"], again["schema"])
    check_again = {"valid": not errors, "json": read_again["value"], "errors": errors}
    if not same(check_again, validation):
        problems.append("the stored validation differs from a validation against the original schema")

    # the execution facts the model task's result records twice
    problems.extend(_handler_problems(target, again, model_result))

    # the decision record, assembled again and compared field by field
    # a reused decision task keeps its source's identity: "<source run>/<source task>"
    origin = reused.get("decision")
    run_of, task_of = (origin["run"], origin["task"]) if origin else (wf, did)
    assemble = decision_record.assemble_v2 if contract == 2 else decision_record.assemble
    expected = assemble(run_of, task_of, again, model_result, read_again, check_again,
                        model_input.get("prompt"), primary)
    absent, extra = sorted(set(expected) - set(recorded)), sorted(set(recorded) - set(expected))
    if absent or extra:
        problems.append(f"the decision's fields are not those of its contract ({out['contract']}): "
                        + "; ".join(([f"missing {', '.join(absent)}"] if absent else [])
                                    + ([f"unexpected {', '.join(extra)}"] if extra else [])))
    for key in sorted(set(expected) & set(recorded)):
        if not same(expected.get(key), recorded.get(key)):
            problems.append(f"the decision's {key} does not match its recomputation")
    if recorded.get("status") == "accepted":
        if json_answer.validate(recorded.get("proposal"), again["schema"]):
            problems.append("the recorded proposal does not satisfy the original schema")

    # the attempts of every step, bound to the task's own execution
    model_fp = fingerprint.fingerprint(model_input, "ollama/v1" if target["provider"] == "ollama" else "openai/v1")
    for k, tid in all_steps.items():
        entry = entries.get(tid) or {}
        atts = entry.get("attempts") if isinstance(entry.get("attempts"), list) else []
        counts: Dict[str, Any] = {"observed": len(atts),
                                  "completed": sum(1 for a in atts if isinstance(a, dict) and a.get("status") == "completed")}
        if k in reused:
            # its execution is the source run's: none of its own is expected here
            counts["reused_from"] = reused[k]["run"]
            if atts:
                problems.append(f"{k}: reused from run {reused[k]['run']} but records attempts in this run")
        else:
            problems.extend(_attempt_problems(k, entry, model_fp if k == "model" else None))
        out["attempts"][k] = counts
    if problems:
        return finish("inconsistent")
    if out["model_execution"] == "reused":
        problems.append(f"the model answer was reused from run {reused['model']['run']} - not a fresh model "
                        "call in this run; its execution evidence is that run's: verify it there")
        return finish("reused")
    return finish("verified")


def _failure_of(all_steps: Dict[str, str], states: Dict[str, Dict[str, Any]],
                entries: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Why a decision was not made: its first step that did not complete, and - for the model call -
    what its attempts recorded (core/decision_answer.failure), never read from an error text.

    request_refused   the request step refused before any model task: no provider request
    worker_refused, connection_failed, delivery_uncertain, http_error, reply_unusable
                      the model call's last attempt (`kinds`: every attempt's, in order)
    unclassified      the model call failed without structured evidence (an attempt ended by
                      its worker, or recorded before such evidence existed)
    step_failed       the reading, the check or the decision task itself failed
    not_run           the step has no attempt"""
    for step in ("request", "model", "read", "check", "decision"):
        if states[step].get("status") == "completed":
            continue
        entry = entries.get(all_steps[step]) or {}
        attempts = [a for a in (entry.get("attempts") or []) if isinstance(a, dict)]
        found: Dict[str, Any] = {"step": step, "task_status": states[step].get("status"), "attempts": len(attempts)}
        if not attempts:
            return {**found, "kind": "not_run"}
        if step == "request":
            return {**found, "kind": "request_refused"}
        if step != "model":
            return {**found, "kind": "step_failed"}
        recorded = [a.get("failure") if isinstance(a.get("failure"), dict) else {} for a in attempts]
        kinds = [r.get("kind") if r.get("kind") in decision_answer.FAILURE_KINDS else "unclassified" for r in recorded]
        last = recorded[-1]
        return {**found, "kind": kinds[-1], "kinds": kinds, "code": last.get("code"), "status": last.get("status")}
    return {"step": None, "kind": "not_run", "task_status": None, "attempts": 0}


def _contract_problems(contract, model_input: Dict[str, Any], read_input: Dict[str, Any],
                       recorded: Dict[str, Any]) -> List[str]:
    """Every part of the decision is of the contract its definition names."""
    found: List[str] = []
    marked = model_input.get("answer_evidence")
    if contract == 2:
        if marked != decision_answer.EVIDENCE:
            found.append("contract 2: the model task is not marked as the decision's model call")
        if read_input.get("contract") != 2 or "visible" not in read_input or "text" in read_input:
            found.append("contract 2: the reading does not read the visible content")
        if recorded.get("format") != 2:
            found.append(f"contract 2: the record's format is {recorded.get('format')!r}, not 2")
    else:
        if marked is not None:
            found.append("no contract (the earlier form), but the model task is marked as a decision's call")
        if "contract" in read_input:
            # by presence, as the reading task decides: an earlier reading names no contract at all
            found.append(f"no contract (the earlier form), but the reading names contract "
                         f"{json.dumps(read_input.get('contract'))} - an earlier record's reading names none")
        if "visible" in read_input:
            found.append("no contract (the earlier form), but the reading reads the visible content")
        if "format" in recorded:
            found.append("no contract (the earlier form), but the record has a format field")
    return found


def _derived_problems(target: Dict[str, Any], model_input: Dict[str, Any], result: Dict[str, Any],
                      visible: Dict[str, Any]) -> List[str]:
    """Contract 2: the display view derived again from the original, independently of what the
    handler stored; no separate reasoning field in the stored result; the withheld names well-formed."""
    found: List[str] = []
    text = visible.get("text") if decision_answer.is_text(visible) and isinstance(visible.get("text"), str) else None
    if target["provider"] == "openai":
        shown, transformations = decision_answer.display(text if text is not None else "",
                                                         bool(model_input.get("keep_thoughts")))
        if not same(result.get("response"), shown):
            found.append("model: the display text is not the one the original content gives")
        completion = result.get("completion") if isinstance(result.get("completion"), dict) else {}
        if not same(completion.get("transformations"), transformations):
            found.append("model: the recorded transformations are not those the original content gives")
        message = result.get("message") if isinstance(result.get("message"), dict) else {}
        if any(k in message for k in decision_answer.REASONING_FIELDS):
            found.append("model: a separate reasoning field is in the stored result")
    else:
        if not same(result.get("response"), text):
            found.append("model: the response is not the visible content")
    if any(k in result for k in decision_answer.REASONING_FIELDS):
        found.append("model: a separate reasoning field is in the stored result")
    held = result.get("withheld")
    if not isinstance(held, list) or not all(isinstance(h, str) and h in decision_answer.REASONING_FIELDS for h in held) \
            or held != sorted(set(held)):
        found.append("model: the withheld field names are not well-formed")
    return found


def _handler_problems(target: Dict[str, Any], request: Dict[str, Any], result: Dict[str, Any]) -> List[str]:
    """The model task's result against its own completion record and the request: each fact the
    result records twice must agree. Requested and reported model stay apart; a fact the provider
    did not send stays unknown (None) and is not compared."""
    found: List[str] = []
    completion = result.get("completion")
    if not isinstance(completion, dict):
        return ["model: the result has no completion record"]
    if completion.get("requested_model") != target["model"]:
        found.append("model: the completion's requested model is not the decision's model")
    reported = completion.get("reported_model")
    if target["provider"] == "ollama":
        if result.get("model") != target["model"]:
            found.append("model: the result names another model than the request")
        if "options" in result and not same(result.get("options"), request["options"]):
            found.append("model: the effective options the result records differ from the request")
        return found
    if not same(result.get("endpoint"), target["endpoint"]) or not same(completion.get("endpoint"), target["endpoint"]):
        found.append("model: the recorded endpoint is not the decision's endpoint")
    if not same(result.get("finish_reason"), completion.get("finish_reason")):
        found.append("model: the result's finish reason differs from its completion record")
    message_refusal = result.get("message").get("refusal") if isinstance(result.get("message"), dict) else None
    if not same(message_refusal, completion.get("refusal")):
        found.append("model: the message's refusal differs from its completion record's")
    message = result.get("message")
    if not isinstance(message, dict) or not same(message.get("content"), result.get("response")):
        found.append("model: the delivered message content differs from the recorded response")
    if not same(result.get("model"), reported if reported is not None else target["model"]):
        found.append("model: the result's model is neither the reported nor, unreported, the requested model")
    return found


async def check_run(redis, workflow_id: str) -> Dict[str, Any]:
    """check() on a live run's records (or use check() on an archived manifest)."""
    from .archive import build_manifest
    return await check(await build_manifest(redis, workflow_id, events=False))
