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

The way forward is a new decision: build the workflow again with gz.model_decision, which defines
it under the current contract. Nothing rewrites an earlier graph or reinterprets a recorded one.
"""

from typing import Any, Dict, Iterable, List, Optional

MODEL_METHODS = ("ollama/generate", "openai/chat")

MIGRATION = ("is a decision defined before the decision contract was versioned (no contract): it is "
             "not made again. Its recorded runs stay verifiable, and a replay from its reading step "
             "or later reuses its recorded answer. To make a new decision, rebuild the workflow with "
             "gz.model_decision, which defines it under the current contract")


def is_earlier_form(task: Dict[str, Any]) -> bool:
    """A decision task without a contract in its definition."""
    return isinstance(task, dict) and task.get("method") == "json/decision" \
        and "contract" not in (task.get("params") or {})


def earlier_form_decisions(tasks: Optional[Iterable[Dict[str, Any]]], prefix: str = "") -> List[str]:
    """The names of the earlier-form decisions in a (loaded) definition's tasks - also those in map
    and loop bodies, at any depth."""
    found: List[str] = []
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        name = prefix + str(t.get("key") or t.get("name") or t.get("id"))
        if is_earlier_form(t):
            found.append(name)
        if isinstance(t.get("tasks"), list):                   # a map's body
            found += earlier_form_decisions(t["tasks"], name + "/")
        loop = t.get("loop")
        if isinstance(loop, dict):
            found += earlier_form_decisions(loop.get("tasks"), name + "/")
    return found


def submission_refusal(names: List[str]) -> str:
    shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
    return f"decision {shown} {MIGRATION}"


def earlier_form_decision_of(graph_tasks: Iterable[Dict[str, Any]], task_id: str) -> Optional[str]:
    """The earlier-form decision whose model step `task_id` is, or None (an ordinary model task, or a
    model step of a current decision)."""
    for t in graph_tasks or []:
        if is_earlier_form(t) and task_id in (t.get("dependencies") or []):
            return str(t.get("key") or t.get("name") or t.get("id"))
    return None


def model_step_refusal(decision: str) -> str:
    return f"[TASK_PARAMETER_ERROR] this model call belongs to decision {decision}, which {MIGRATION}"


# the structured failure the refused attempt records (core/decision_answer.failure)
REFUSED = {"kind": "worker_refused", "code": "TASK_PARAMETER_ERROR", "status": None,
           "exception": "EarlierDecisionForm"}
