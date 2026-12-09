"""
A run's result (docs/decisions/reports.md, 1): what the definition's `result:`
names - a reference (`${task}`, `${task.field}`) or a mapping of named
references - or, without `result:`, the outputs of the leaves (the tasks
nothing depends on).

Pure, except `evaluate`, which reads values through a loader (blobs).
"""

import re
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .scopes import ScopeError, lookup

_WHOLE = re.compile(r"^\$\{([^}]+)\}$")


def _parse(reference: Any) -> Optional[List[str]]:
    """["task", "field", ...] of a whole-string reference, or None."""
    m = _WHOLE.match(reference.strip()) if isinstance(reference, str) else None
    return m.group(1).split(".") if m else None


def problems(spec: Any, task_names: List[str]) -> List[str]:
    """Validation errors for a definition's `result:` (empty: fine)."""
    if spec is None:
        return []
    if isinstance(spec, dict):
        if not spec:
            return ["result: an empty mapping - name at least one reference, or leave result: out"]
        if not all(isinstance(k, str) for k in spec):
            return ["result: the names in the mapping must be text"]
        return [p for ref in spec.values() for p in problems(ref, task_names)]
    path = _parse(spec)
    if path is None:
        return [f"result: {spec!r} is not a reference - write ${{task}} or ${{task.field}} "
                f"(or a mapping of them)"]
    if path[0] not in task_names:
        hint = f" (tasks: {', '.join(sorted(task_names))})" if len(task_names) <= 20 else ""
        return [f"result: ${{{'.'.join(path)}}} names no task of the workflow{hint}"]
    return []


def leaves(tasks: List[Dict[str, Any]]) -> List[str]:
    """The names of the tasks nothing depends on (stored form: ids in dependencies)."""
    depended = {d for t in tasks for d in t.get("dependencies") or []}
    return [t.get("key") or t["id"] for t in tasks if t["id"] not in depended]


def spec_of(definition: Dict[str, Any]) -> Dict[str, Any]:
    """{"from": "result" | "leaves", "spec": ...} - the default spelled out."""
    if definition.get("result") is not None:
        return {"from": "result", "spec": definition["result"]}
    return {"from": "leaves", "spec": {name: "${" + name + "}" for name in leaves(definition.get("tasks") or [])}}


async def evaluate(spec: Any, tasks: Dict[str, Dict[str, Any]],
                   load: Callable[[Any], Awaitable[Any]]) -> Dict[str, Any]:
    """The value of a result spec against the run's tasks ({name: task state}).
    {"available": bool, "value": ... | "reason": ...}; a mapping: each part so."""
    if isinstance(spec, dict):
        parts = {name: await evaluate(ref, tasks, load) for name, ref in spec.items()}
        missing = {n: p["reason"] for n, p in parts.items() if not p["available"]}
        out = {"available": not missing, "value": {n: p.get("value") for n, p in parts.items()}}
        if missing:
            out["missing"] = missing
        return out
    path = _parse(spec) or [str(spec)]
    name, fields = path[0], path[1:]
    state = tasks.get(name)
    if state is None:
        return {"available": False, "reason": f"no task {name}"}
    status = state.get("status") or "pending"
    if status != "completed":
        return {"available": False, "reason": f"{name} {'not finished' if status in ('pending', 'running', 'queued', 'waiting') else status}"}
    value = await load(state.get("result"))
    try:
        value = lookup(value, fields, ".".join(path))
    except ScopeError as e:
        return {"available": False, "reason": f"{name} has no '{e.field}'"}
    return {"available": True, "value": value}
