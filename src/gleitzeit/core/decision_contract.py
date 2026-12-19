"""
Decisions recorded before the decision contract was versioned (the earlier form): kept, not made
again.

A decision task (`json/decision`) whose definition names no contract is of the earlier form: it
reads the model's display text and applies the completion rule only under strict-v1. Such
decisions stay what they were - their records verify offline under their own rules
(core/decision_check.py), and a replay may reuse their recorded model answers (from the reading
step or later: zero provider requests, the source named). What is refused, before inference:

- a new submission whose definition holds an earlier-form decision - also in a map or loop body
  (the loader, for a run that is not a replay);
- running an earlier-form decision's model step again - a replay from its request or model step,
  a map or loop around it that runs again, any other way it would be executed (the task execution
  worker, just before the handler: only what actually runs is refused, never what is reused).

More generally, before a fresh model request a decision's three contract-bearing steps must agree
on the current contract (disagreements()): the final step names contract 2 - not none, not null,
not another value - the reading step reads the visible content under contract 2, and the model
step carries the current marker. A definition whose decisions do not agree (an earlier definition
with an explicit null contract, a current definition with the earlier reading step, an earlier
definition whose model step carries the current marker, an unsupported contract) is refused the
same two ways: at submission, and before its model step would run.

A replay is checked once more before anything is dispatched (historical_replay_problems): a
decision defined before the current contract that the replay would run again is allowed only on
the playback path - its final, reading and model steps unchanged from the source, the reading
reading its own model step's answer, and that model step reused from the source run with a
recorded result. Anything else - an intermediate task between model and reading, another model
method, a changed step, a map or loop of such decisions that runs again - declines the replay at
the request, with the reason. Checking later (at the reading, the final step or offline) would be
too late: a provider request could already have been made.

The way forward is a new decision: build the workflow again with gz.model_decision, which defines
it under the current contract. Nothing rewrites an earlier graph or reinterprets a recorded one.
"""

import json
import re
from typing import Any, Dict, Iterable, List, Optional

from . import decision_record, replay
from .decision_answer import EVIDENCE

MODEL_METHODS = ("ollama/generate", "openai/chat")

MIGRATION = ("is a decision defined before the decision contract was versioned (no contract): it is "
             "not made again. Its recorded runs stay verifiable, and a replay from its reading step "
             "or later reuses its recorded answer. To make a new decision, rebuild the workflow with "
             "gz.model_decision, which defines it under the current contract")


# the structured failure the refused attempt records (core/decision_answer.failure)
REFUSED = {"kind": "worker_refused", "code": "TASK_PARAMETER_ERROR", "status": None,
           "exception": "DecisionStepsDisagree"}


# --------------------------------------------------------------------------- the steps agree

CURRENT = 2


def _ref(task: Dict[str, Any]) -> str:
    return str(task.get("key") or task.get("name") or task.get("id"))


def steps_of(decision: Dict[str, Any], tasks: Iterable[Dict[str, Any]]) -> Dict[str, Optional[Dict[str, Any]]]:
    """A decision task's reading and model steps among `tasks` (by id, key or name)."""
    index: Dict[str, Dict[str, Any]] = {}
    for t in tasks or []:
        if isinstance(t, dict):
            for k in (t.get("id"), t.get("key"), t.get("name")):
                if k:
                    index.setdefault(str(k), t)
    deps = [index.get(str(d)) for d in (decision.get("dependencies") or decision.get("depends_on") or [])]
    deps = [d for d in deps if d]
    return {"read": next((d for d in deps if d.get("method") == "json/read"), None),
            "model": next((d for d in deps if d.get("method") in MODEL_METHODS), None)}


def disagreements(decision: Dict[str, Any], read: Optional[Dict[str, Any]],
                  model: Optional[Dict[str, Any]]) -> List[str]:
    """What keeps a decision's final, reading and model steps from agreeing on the current contract
    (empty: they agree)."""
    found: List[str] = []
    params = decision.get("params") or {}
    if "contract" not in params:
        found.append("its final step names no contract (the earlier form)")
    elif params["contract"] != CURRENT:
        found.append(f"its final step names contract {json.dumps(params['contract'])}, which is not "
                     f"supported (the current contract is {CURRENT})")
    rp = (read or {}).get("params") or {}
    if read is None:
        found.append("it has no reading step")
    elif rp.get("contract") != CURRENT or "visible" not in rp or "text" in rp:
        found.append("its reading step is not the current contract's (it must read the visible content, "
                     f"contract {CURRENT})")
    if model is None:
        found.append("it has no model step")
    elif ((model.get("params") or {}).get("answer_evidence")) != EVIDENCE:
        found.append(f"its model step is not marked as the current contract's (answer_evidence: {EVIDENCE})")
    return found


def refusal(decision: str, found: List[str]) -> str:
    """The refusal of a decision whose steps do not agree - and how to go on."""
    earlier = found and found[0].startswith("its final step names no contract")
    if earlier and len(found) == 3:                     # wholly of the earlier form
        return f"decision {decision} {MIGRATION}"
    return (f"decision {decision} does not agree on the current decision contract: {'; '.join(found)}. "
            "It is not run, so no provider request is made. To make the decision, build the workflow "
            "with gz.model_decision, which defines all five steps under the current contract; a recorded "
            "earlier decision can be replayed from its reading step or later to reuse its answer")


def definition_problems(tasks: Optional[Iterable[Dict[str, Any]]], prefix: str = "") -> List[str]:
    """The refusals for every decision of a definition - also in map and loop bodies - whose steps
    do not agree on the current contract."""
    tasks = [t for t in (tasks or []) if isinstance(t, dict)]
    found: List[str] = []
    for t in tasks:
        name = prefix + _ref(t)
        if t.get("method") == "json/decision":
            steps = steps_of(t, tasks)
            problems = disagreements(t, steps["read"], steps["model"])
            if problems:
                found.append(refusal(name, problems))
        if isinstance(t.get("tasks"), list):                   # a map's body
            found += definition_problems(t["tasks"], name + "/")
        loop = t.get("loop")
        if isinstance(loop, dict):
            found += definition_problems(loop.get("tasks"), name + "/")
    return found


def model_step_problems(graph_tasks: Iterable[Dict[str, Any]], task_id: str) -> Optional[str]:
    """The refusal for model task `task_id` when it is the model step of a decision whose steps do not
    agree on the current contract; None for a model task of no decision, or of an agreeing one."""
    tasks = [t for t in (graph_tasks or []) if isinstance(t, dict)]
    for t in tasks:
        if t.get("method") == "json/decision" and task_id in (t.get("dependencies") or []):
            steps = steps_of(t, tasks)
            problems = disagreements(t, steps["read"], steps["model"])
            if problems:
                return "[TASK_PARAMETER_ERROR] this model call belongs to " + refusal(_ref(t), problems)
    return None


# --------------------------------------------------------------------------- historical playback

_ANSWER_OF = re.compile(r"^\$\{([^.{}]+)\.response\}$")


def _shape(task: Dict[str, Any], key_of: Dict[str, str]) -> Dict[str, Any]:
    """The step's work identity - the one the replay plan compares (core/replay.work_shape): not
    only method, protocol, params and dependencies but its execution settings too (an empty `map`
    on the validation step, say, would turn its result into `[]` and reverse an accepted decision)."""
    return replay.work_shape(task, key_of)


def _same_shape(a: Dict[str, Any], a_key: Dict[str, str], b: Dict[str, Any], b_key: Dict[str, str]) -> bool:
    """Equal work identity (`_shape`), by JSON type at any depth: an integer 1 is not true, 0 is not
    false (Python's == takes them as equal); key order is not a difference."""
    return decision_record.same(_shape(a, a_key), _shape(b, b_key))


def _holds_disagreeing(tasks: Optional[Iterable[Dict[str, Any]]]) -> bool:
    """Whether a body (at any depth) holds a decision whose steps do not agree on the current contract."""
    tasks = [t for t in (tasks or []) if isinstance(t, dict)]
    for t in tasks:
        if t.get("method") == "json/decision":
            steps = steps_of(t, tasks)
            if disagreements(t, steps["read"], steps["model"]):
                return True
        if isinstance(t.get("tasks"), list) and _holds_disagreeing(t["tasks"]):
            return True
        if isinstance(t.get("loop"), dict) and _holds_disagreeing(t["loop"].get("tasks")):
            return True
    return False


def historical_replay_problems(original: Dict[str, Any], new: Dict[str, Any], reused: Iterable[str],
                               recorded: Iterable[str]) -> List[str]:
    """Why a replay cannot establish, before anything is dispatched, that every decision defined
    before the current contract which it would run again reuses its recorded answer (empty: it can).

    `original`, `new`: the source run's and the replay's definitions (loaded form); `reused`: the
    keys the replay plan reuses from the source run; `recorded`: the keys of source tasks whose
    result the source run holds. Such a decision may run again only on the playback path: its final,
    reading and model steps unchanged from the source, the reading reading its own model step's
    answer (`${<model>.response}`), and that model step reused with a recorded result - so its answer
    is the source run's, and no provider request can be made for it. All five steps (request,
    model, reading, validation, final) must equal the source's as whole tasks - the work identity
    the replay plan compares, execution settings such as `map` included - by JSON type at any depth
    (1 is not true, 0 is not false): a recomputed earlier decision comes out as it was recorded - a
    changed validation schema, say, would reverse it. A map or loop holding such
    decisions is reused whole or not at all: its items cannot be established one by one. Nothing is
    transformed; any other change to such a decision is declined."""
    reused, recorded = set(reused), set(recorded)
    o_key = {t["id"]: t.get("key", t["id"]) for t in original.get("tasks", []) if isinstance(t, dict) and "id" in t}
    n_key = {t["id"]: t.get("key", t["id"]) for t in new.get("tasks", []) if isinstance(t, dict) and "id" in t}
    o_by = {o_key[t["id"]]: t for t in original.get("tasks", []) if isinstance(t, dict) and "id" in t}
    n_by = {n_key[t["id"]]: t for t in new.get("tasks", []) if isinstance(t, dict) and "id" in t}
    found: List[str] = []
    for key, task in n_by.items():
        if key in reused:
            continue                                   # reused whole: nothing of it runs
        if task.get("method") == "json/decision":
            steps = steps_of(task, list(n_by.values()))
            if disagreements(task, steps["read"], steps["model"]):
                why = _playback_problem(key, task, steps["read"], n_by, n_key, o_by, o_key, reused, recorded)
                if why:
                    found.append(f"decision {key}: {why}")
        elif (isinstance(task.get("tasks"), list) and _holds_disagreeing(task["tasks"])) or \
                (isinstance(task.get("loop"), dict) and _holds_disagreeing(task["loop"].get("tasks"))):
            found.append(f"{key} holds decisions defined before the current contract and would run again - "
                         "its items' answers cannot be established as reused (a map or loop of such decisions "
                         "is replayed only from a later task, which reuses it whole)")
    return found


def _playback_problem(key, task, read, n_by, n_key, o_by, o_key, reused, recorded) -> Optional[str]:
    if key not in o_by:
        return "it is not a decision of the source run"
    if read is None:
        return "it has no reading step"
    match = _ANSWER_OF.match(str((read.get("params") or {}).get("text") or ""))
    if not match:
        return "its reading step does not read a model step's answer directly"
    model = match.group(1)
    old, old_model = o_by[key], o_by.get(model)
    old_steps = [o_key.get(d, d) for d in old.get("dependencies") or []]
    if old_model is None or old_model.get("method") not in MODEL_METHODS or model not in old_steps:
        return "its reading step does not read the source decision's own model step"
    # all five steps, each the same as the source's and of the same decision - preparation,
    # model call, reading, validation and the final assembly: a recomputed earlier decision must
    # come out as it was recorded
    roles = sorted(_role(o_by.get(k)) for k in old_steps)
    if roles != sorted(["request step", "model step", "reading step", "validation step"]):
        return "its steps in the source run are not those of one decision"
    if not _same_shape(task, n_key, old, o_key):
        return "its final step differs from the source run's"
    for step in old_steps:
        if n_by.get(step) is None or not _same_shape(n_by[step], n_key, o_by[step], o_key):
            return f"its {_role(o_by[step])} {step} differs from the source run's"
    if model not in reused:
        return f"its model step {model} would run again - its answer would not be the source run's"
    if model not in recorded:
        return f"the source run holds no recorded answer of its model step {model}"
    return None


def _role(task: Optional[Dict[str, Any]]) -> str:
    method = (task or {}).get("method")
    if method in MODEL_METHODS:
        return "model step"
    return {"json/model_request": "request step", "json/read": "reading step",
            "json/validate": "validation step"}.get(method, "step")


def replay_refusal(found: List[str]) -> str:
    return ("Replay declined: reuse of a recorded answer cannot be established before dispatch - "
            + "; ".join(found) + ". A decision defined before the current decision contract is not made "
            "again: replay it from its reading step or later, with its definition unchanged, to reuse its "
            "recorded answer; to make a new decision, rebuild the workflow with gz.model_decision")
