"""Rewriting a body's parameters for one map item or loop iteration - the one
function both use (docs/decisions/control-flow.md, 2a, 2b, 2d).

A body's parameters are written once; each instance gets its own copy:

- `values`: placeholders filled in with a value - `${item}`, `${item_index}`,
  `${iteration}`, a literal `${previous}`. A whole-string placeholder keeps
  the value's type; inside text it becomes text (JSON for lists and dicts).
  Placeholders in `fields` also take a field path (`${item.title}`).
- `references`: placeholders turned into a reference to a task - `${previous}`
  of a later loop iteration -> `${revise#1}`, with its field path.
- `local` + `suffix`: references to the body's own tasks renamed to this
  instance's - `${critique.notes}` -> `${critique#2.notes}`.

Everything else (references to tasks outside the body, `$${...}`) stays.

A value put in is data, never a placeholder: a `${...}` inside it (a document
that mentions `${workflow.id}`, a model's answer) is escaped to `$${...}`,
which resolution turns back into the literal text - it is not resolved.
Except `raw` values: what the author wrote as a literal map list or a loop's
literal `start` is in parameter form already - its own references resolve,
and what an outer level escaped stays escaped.

Pure - no Redis here.
"""

import json
import re
from typing import Any, Dict, Iterable, List, Optional

REFERENCE = re.compile(r"(?<!\$)\$\{([^}]+)\}")


class ScopeError(Exception):
    """A placeholder's field path does not exist in the value (`${item.title}`
    of an item without `title`)."""

    def __init__(self, reference: str, field: str):
        self.reference, self.field = reference, field
        super().__init__(f"${{{reference}}}: no '{field}'")


_KEEP = object()
_ESCAPED = "$${"


def escape(value: Any) -> Any:
    """`${` in every string of a value -> `$${` (literal text, not a reference)."""
    if isinstance(value, str):
        return value.replace("${", _ESCAPED)
    if isinstance(value, dict):
        return {k: escape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [escape(v) for v in value]
    return value



def lookup(value: Any, path: List[str], reference: str) -> Any:
    """A field path in a value: dict keys and list positions (also negative)."""
    for field in path:
        if isinstance(value, dict) and field in value:
            value = value[field]
        elif isinstance(value, list) and field.lstrip("-").isdigit() and -len(value) <= int(field) < len(value):
            value = value[int(field)]
        else:
            raise ScopeError(reference, field)
    return value


def rewrite(value: Any, *, values: Optional[Dict[str, Any]] = None, fields: Iterable[str] = (),
            references: Optional[Dict[str, str]] = None, local: Iterable[str] = (), suffix: str = "",
            raw: Iterable[str] = ()) -> Any:
    """`value` (a body task's parameters) for one instance - see the module doc."""
    values = values or {}
    raw = set(raw)
    references = references or {}
    fields = set(fields)
    local = set(local)

    def one(ref: str):
        """(replacement text, literal value or _KEEP)"""
        head, *path = ref.split(".")
        if head in values and (not path or head in fields):
            found = lookup(values[head], path, ref)
            return None, found if head in raw else escape(found)
        if head in references:
            return "${" + ".".join([references[head]] + path) + "}", _KEEP
        if head in local:
            return "${" + ".".join([head + suffix] + path) + "}", _KEEP
        return "${" + ref + "}", _KEEP

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            whole = REFERENCE.fullmatch(v)
            if whole:
                text, literal = one(whole.group(1))
                return text if literal is _KEEP else literal

            def sub(m):
                text, literal = one(m.group(1))
                if literal is _KEEP:
                    return text or ""
                # escaped already (one()); as JSON, its strings' `$${` stay as they are
                return literal if isinstance(literal, str) else json.dumps(literal, ensure_ascii=False)
            return REFERENCE.sub(sub, v)
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v

    return walk(value)


# ---------------------------------------------------------------- nested bodies

# Placeholders a level owns: inside a nested map `${item}` is its element, inside
# a nested loop `${previous}` / `${iteration}` its own - an outer level leaves them.
SHIELDS = {"map": ("item", "item_index"), "loop": ("previous", "iteration")}


def _without(mapping: Dict[str, Any], names: Iterable[str]) -> Dict[str, Any]:
    return {k: v for k, v in mapping.items() if k not in set(names)}


def instance(task: Dict[str, Any], *, ids: Dict[str, str], suffix: str, values: Optional[Dict[str, Any]] = None,
             fields: Iterable[str] = (), references: Optional[Dict[str, str]] = None,
             renamed: frozenset = frozenset(), raw: Iterable[str] = ()) -> Dict[str, Any]:
    """A body task rewritten for one map item / loop iteration (docs/decisions/control-flow.md,
    2d): its parameters (as `rewrite`), its dependencies (the level's own tasks
    -> this instance's ids, `ids`), and - for a map or loop nested in the body -
    its spec: the item list / `start` in this level's scope, its body's names
    and references to this level's tasks with this suffix (`critique` ->
    `critique[0]`, so its own expansion makes `critique[0]#2`), this level's
    placeholders - except those the nested level owns (SHIELDS).

    Identity (id, key, name) is set by the caller for the task itself; nested
    body tasks get `key` + suffix and keep their author's name as `base_key`."""
    values = values or {}
    references = references or {}
    fields = list(fields)
    names = set(ids) | set(renamed)

    def rw(value, shield=()):
        return rewrite(value, values=_without(values, shield), fields=fields,
                       references=_without(references, shield), local=names, suffix=suffix, raw=raw)

    def deps_of(t):
        return [ids[d] if d in ids else (d + suffix if d in renamed else d) for d in t.get("dependencies") or []]

    def inner(body, kind):
        own = {b["key"] for b in body}
        shield = SHIELDS[kind]
        out = []
        for b in body:
            nb = instance(b, ids=ids, suffix=suffix, values=_without(values, shield), fields=fields,
                          references=_without(references, shield), renamed=frozenset(set(renamed) | own), raw=raw)
            nb["key"] = nb["name"] = b["key"] + suffix
            nb["base_key"] = b.get("base_key", b["key"])
            out.append(nb)
        return out

    new = dict(task)
    new["dependencies"] = deps_of(task)
    one_task_map = "map" in task and not isinstance(task.get("tasks"), list)
    if "params" in task or not (isinstance(task.get("loop"), dict) or isinstance(task.get("tasks"), list)):
        new["params"] = rw(task.get("params") or {}, SHIELDS["map"] if one_task_map else ())
    if "map" in task:
        new["map"] = rw(task["map"])                       # the item list: this level's scope
    if isinstance(task.get("tasks"), list) and "map" in task:
        new["tasks"] = inner(task["tasks"], "map")
    if isinstance(task.get("loop"), dict):
        spec = dict(task["loop"])
        start = spec.get("start")
        if start is not None:
            spec["start"] = rw(start)
            whole = REFERENCE.fullmatch(start) if isinstance(start, str) else None
            head = whole.group(1).split(".")[0] if whole else None
            if head in ids:                                # start refers to this level's task
                spec["start_task"] = ids[head]
        spec["tasks"] = inner(spec.get("tasks") or [], "loop")
        new["loop"] = spec
    return new


def depth(task: Dict[str, Any]) -> int:
    """Levels of map / loop bodies in a task (1: its own body, no nesting)."""
    body = (task.get("loop") or {}).get("tasks") if isinstance(task.get("loop"), dict) else (
        task.get("tasks") if isinstance(task.get("tasks"), list) and "map" in task else None)
    if body is None:
        return 0
    return 1 + max([depth(b) for b in body] or [0])


def author_name(task: Dict[str, Any]) -> str:
    """The name a task was written with - an instance's name has suffixes
    ([0], #2) added; rules on names apply to what the author wrote."""
    return (task.get("base_key") or task.get("body_key") or task.get("loop_key")
            or task.get("key") or task.get("name") or "")
