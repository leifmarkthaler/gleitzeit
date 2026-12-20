"""
Required reuse in a replay (docs/features/replay.md, "Required reuse").

A replay may name tasks - or concrete instances of a map or loop body, `choice_model#1`,
`fetch[0]`, `critique[0]#2` - that must take the original's result. Each one is reused, or it is
refused: failed with the reason, before it can reach a handler. It never runs. Without the option a
replay is unchanged: what cannot be reused runs ("missing evidence is not equality").

Two places decide:
- the request (api/routes/workflows.py, `refusals` here): names that this replay's plan already
  runs, that are no task or instance of the original, or whose evidence cannot be read now - the
  request is refused (422), nothing is submitted;
- the dispatch (workers/dependency_worker.py `_send`): a protected task is reused by its recorded
  input, or refused with the first reason it could not be (input, handler defaults, files, a value
  not readable, the original gone) - one Lua script claims, counts and fails it.

What it protects: exactly the names given. Other tasks run or are reused as in any replay - a routing
task whose input changed runs; nothing requires a task after a branch point to run. Protect the
task that does the work you must not repeat (the model step of a decision, `<name>_model#k`), not
only a later task that reads its result: that one is refused only after the work ran.
"""

import hashlib
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from .sharding import default_sharding

FEATURE = "replay.require_reuse"
# the second record of a replay's requirement, apart from its plan (see `stored`)
MARKER = "replay:required"
MAX_NAMES = 1000
MAX_NAME = 300
# the instance suffix of a map item / loop iteration, outermost last: fetch[3], improve#2, critique[0]#2
_SUFFIX = re.compile(r"(?:\[\d+\]|#\d+)+$")


class Unsupported(RuntimeError):
    """The server cannot hold the requirement - the replay is not sent (or, sent, not confirmed)."""


def check_names(value: Any) -> List[str]:
    """The names as given - a new list of distinct, non-empty texts, as written; only a plain list
    of plain texts is taken (a subclass could show one list when checked and hold another when
    sent). ValueError: why not."""
    if type(value) is not list:
        raise ValueError("require_reuse must be a list of task or instance names")
    value = list(value)                          # one copy: checked, then used throughout
    if not value:
        raise ValueError("require_reuse needs at least one name (leave it out for an ordinary replay)")
    if len(value) > MAX_NAMES:
        raise ValueError(f"require_reuse takes at most {MAX_NAMES} names")
    seen: Set[str] = set()
    for name in value:
        if type(name) is not str or not name or name != name.strip() or len(name) > MAX_NAME \
                or any(c in name for c in "\r\n\t"):
            raise ValueError(f"require_reuse: {name!r} is no task or instance name (a non-empty text of at "
                             f"most {MAX_NAME} characters, no surrounding space)")
        if name in seen:
            raise ValueError(f"require_reuse: {name!r} is named more than once")
        seen.add(name)
    return list(value)


def instance_base(name: str) -> Optional[str]:
    """The body task an instance name belongs to (`choice_model#1` -> `choice_model`); None for a
    name without an instance suffix."""
    m = _SUFFIX.search(name)
    if not m or m.start() == 0:
        return None
    return name[:m.start()]


def _is_collector(task: Dict[str, Any]) -> bool:
    return "map" in task or isinstance(task.get("loop"), dict)


def _body(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    if isinstance(task.get("loop"), dict):
        return list(task["loop"].get("tasks") or [])
    if "map" in task and isinstance(task.get("tasks"), list):
        return list(task["tasks"])
    return []


def body_tasks(tasks: Iterable[Dict[str, Any]]) -> Dict[str, Tuple[str, Dict[str, Any]]]:
    """Every task of a map or loop body, at any depth: its name -> (the top-level map or loop it
    runs under, the task)."""
    out: Dict[str, Tuple[str, Dict[str, Any]]] = {}

    def walk(top: str, body: List[Dict[str, Any]]):
        for b in body:
            key = b.get("key") or b.get("name") or b.get("id")
            if key:
                out.setdefault(key, (top, b))
            walk(top, _body(b))

    for t in tasks:
        if _is_collector(t):
            top = t.get("key") or t["id"]
            if not _body(t):
                out.setdefault(top, (top, t))     # a map without a body: its own task is the template
            walk(top, _body(t))
    return out


def _always(task: Dict[str, Any]) -> Optional[str]:
    """Why a task always runs in a replay, if it does."""
    if str(task.get("protocol", "")).startswith("validation/") or task.get("type") == "validation":
        return "a validation - it always runs in a replay"
    if task.get("replay") == "always":
        return "marked replay: always - it always runs in a replay"
    return None


def refusals(names: List[str], new_tasks: Dict[str, Dict[str, Any]], plan: Dict[str, Any],
             original_instances: Dict[str, Optional[str]], *, reuse_items: bool,
             evidence: Dict[str, Optional[str]]) -> Dict[str, str]:
    """The names this replay cannot hold to, with why - decided before it is submitted.

    new_tasks: the replay's definition (loaded form) by name; plan: core/replay.plan's answer
    (rerun, reuse, check, forced, changed, added); original_instances: the original run's map and
    loop instances by name -> status; evidence: for names the plan reuses at once, why their
    original result cannot be read (None: it can)."""
    rerun, forced = set(plan.get("rerun") or []), set(plan.get("forced") or [])
    changed, added = set(plan.get("changed") or []), set(plan.get("added") or [])
    reused_whole = set(plan.get("reuse") or {})
    bodies = body_tasks(new_tasks.values())
    out: Dict[str, str] = {}
    for name in names:
        task = new_tasks.get(name)
        if task is not None:                                     # a task of the definition
            if _is_collector(task):
                out[name] = ("a map or loop - it collects its instances' results; name the instances of its "
                             "body instead (e.g. X#1 or X[0])")
            elif _always(task):
                out[name] = _always(task) or ""
            elif name in forced:
                out[name] = "it runs in this replay: under from_task, or a plain replay runs everything"
            elif name in added:
                out[name] = "it is new in this definition - it runs"
            elif name in changed:
                out[name] = "its definition changed - it runs"
            elif name in rerun:
                out[name] = ("it did not complete in the original, or it would run with other handler "
                             "defaults - it runs")
            elif evidence.get(name):
                out[name] = f"its original result cannot be read: {evidence[name]}"
            continue
        if name in bodies:
            out[name] = "a task of a map or loop body - it runs per instance; name an instance (e.g. X#1, X[0])"
            continue
        base = instance_base(name)
        if base is None or base not in bodies:
            out[name] = "no task or instance of that name in this replay's definition"
            continue
        top, body_task = bodies[base]
        if _always(body_task):
            out[name] = _always(body_task) or ""
        elif name not in original_instances:
            out[name] = "the original has no instance of that name"
        elif original_instances[name] != "completed":
            out[name] = f"its original instance did not complete ({original_instances[name] or 'no status'})"
        elif top in forced and not reuse_items:
            out[name] = (f"its map or loop {top} runs every instance in this replay (under from_task, or a "
                         f"plain replay) - pass reuse_items to have them checked by input")
        elif top in reused_whole:
            out[name] = f"its map or loop {top} is reused whole - no instance of it runs or is checked"
    return out


# ------------------------------------------------------------------- the stored requirement

def marker_key(workflow_id: str) -> bytes:
    return default_sharding.get_workflow_key(MARKER, workflow_id).encode()


def _canonical(names: List[str]) -> bytes:
    return json.dumps(names, ensure_ascii=False, separators=(",", ":")).encode()


def digest(names: List[str]) -> str:
    return hashlib.sha256(_canonical(names)).hexdigest()


def stored(names: List[str]) -> Tuple[bytes, bytes, bytes]:
    """What the API writes, in one transaction: the names and their SHA-256 on the replay's plan,
    and a separate record (`marker_key`) with both. A dispatch finds all three, or none (an
    ordinary run) - anything else is a requirement it cannot verify, and it refuses."""
    d = digest(names)
    return _canonical(names), d.encode(), json.dumps({"names": names, "sha256": d}).encode()


def _text(value) -> Optional[str]:
    if value is None:
        return None
    return value.decode() if isinstance(value, bytes) else str(value)


def verify(plan_names, plan_digest, marker) -> Tuple[Set[str], Optional[str]]:
    """(the protected names, None) - or (empty, why the stored requirement cannot be verified).
    All three absent: an ordinary run (empty, None)."""
    if plan_names is None and plan_digest is None and marker is None:
        return set(), None
    missing = [what for what, v in (("the names on its plan", plan_names), ("their digest", plan_digest),
                                    ("its separate record", marker)) if v is None]
    if missing:
        return set(), "missing " + ", ".join(missing)
    try:                                   # every copy decoded here: bytes that are no text are a problem
        names = json.loads(_text(plan_names))
        record = json.loads(_text(marker))
        stored_digest = _text(plan_digest)
    except (ValueError, UnicodeDecodeError) as e:
        return set(), f"unreadable ({type(e).__name__})"
    if type(names) is not list or not names or any(type(n) is not str for n in names):
        return set(), "the names on its plan are no list of texts"
    d = digest(names)
    if stored_digest != d:
        return set(), "the names on its plan do not match their digest"
    if type(record) is not dict or record.get("sha256") != d or record.get("names") != names:
        return set(), "its separate record does not match the names on its plan"
    return set(names), None


# ------------------------------------------------------------------- what happened

def outcome(state: Optional[Dict[str, Any]], finished: bool) -> Dict[str, Any]:
    """What became of one required name in the replay: reused, refused, a control-flow outcome
    (skipped, blocked, cancelled), not reached (the run finished without it), pending - or ran,
    which a supporting DependencyWorker never lets happen (a worker without the feature did)."""
    if not state:
        return {"outcome": "not reached" if finished else "pending"}
    status = state.get("status") or ""
    info = {k: state[k] for k in ("task_id", "reused_from", "reused_via") if state.get(k)}
    decision = state.get("replay_decision")
    if status == "completed" and state.get("reused_from"):
        return {"outcome": "reused", **info, **({"decision": decision} if decision else {})}
    if status == "failed" and state.get("required_reuse") == "refused":
        reason = decision[len("refused: "):] if decision and decision.startswith("refused: ") else decision
        return {"outcome": "refused", "reason": reason, **info}
    if status in ("skipped", "blocked", "cancelled"):
        return {"outcome": status, **info}
    if status in ("pending", ""):
        return {"outcome": "not reached" if finished else "pending", **info}
    return {"outcome": "ran", "status": status, **info}


def foreign_outcomes(names: List[str], states: Dict[str, Optional[Dict[str, Any]]]) -> List[str]:
    """Tasks refused for required reuse that are not among the names - the stored names no longer
    describe this run (a refusal for an unverifiable requirement is one too)."""
    wanted = set(names)
    return sorted(k for k, s in states.items() if s and s.get("required_reuse") == "refused" and k not in wanted)


def summary(names: List[str], states: Dict[str, Optional[Dict[str, Any]]], *, finished: bool,
            run_counts: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    """Every required name's outcome, counts by outcome, and `satisfied`: all of them reused."""
    tasks = {name: outcome(states.get(name), finished) for name in names}
    counts: Dict[str, int] = {}
    for t in tasks.values():
        counts[t["outcome"]] = counts.get(t["outcome"], 0) + 1
    out = {"required": list(names), "finished": finished, "tasks": tasks, "counts": counts,
           "satisfied": all(t["outcome"] == "reused" for t in tasks.values())}
    if run_counts is not None:
        out["run_counts"] = run_counts
    return out
