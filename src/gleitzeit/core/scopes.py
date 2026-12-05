"""Rewriting a body's parameters for one map item or loop iteration - the one
function both use (docs/design/control-flow.md, 2a, 2b, 2d).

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
            references: Optional[Dict[str, str]] = None, local: Iterable[str] = (), suffix: str = "") -> Any:
    """`value` (a body task's parameters) for one instance - see the module doc."""
    values = values or {}
    references = references or {}
    fields = set(fields)
    local = set(local)

    def one(ref: str):
        """(replacement text, literal value or _KEEP)"""
        head, *path = ref.split(".")
        if head in values and (not path or head in fields):
            return None, lookup(values[head], path, ref)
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
                return literal if isinstance(literal, str) else json.dumps(literal, ensure_ascii=False)
            return REFERENCE.sub(sub, v)
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v

    return walk(value)
