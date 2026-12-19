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

The way forward is a new decision: build the workflow again with gz.model_decision, which defines
it under the current contract. Nothing rewrites an earlier graph or reinterprets a recorded one.
"""

import json
from typing import Any, Dict, Iterable, List, Optional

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
