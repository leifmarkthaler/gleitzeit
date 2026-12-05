"""A task's name - the one field that identifies a task in a definition.

`name` is what `depends_on`, `${name.field}`, `inputs["name"]`, the UI and the
API use; internally a task also has a UUID (never written by authors).

`id:` is not a task field (it was accepted until 0.1.0, with both `id`
named the task and `name` was a label) - it is an error now, with a hint. A
label belongs in `description`.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

# used in ${name.field}: no dots, no spaces; '[' '#' are for map / loop instances
VALID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")


def resolve(raw: Dict[str, Any], where: str = "") -> Tuple[Optional[str], List[str], List[str]]:
    """(name, errors, warnings) of a task as written."""
    if not isinstance(raw, dict):
        return None, [], []
    name, legacy = raw.get("name"), raw.get("id")
    errors: List[str] = []
    warnings: List[str] = []
    if legacy is not None:
        if name is None:
            errors.append(f"Task {legacy}: write name: {legacy} - a task is named with name:, not id:")
            return str(legacy), errors, warnings
        errors.append(f"Task {name}: id: is not a task field - the task's name is name: "
                      f"(a label belongs in description)")
    if name is None:
        return None, errors, warnings
    name = str(name)
    if not VALID.match(name):
        errors.append(f"Task '{name}': a name may contain letters, digits, _ and - "
                      f"(it is used in ${{{name}.field}}){where}")
    return name, errors, warnings


# ---------------------------------------------------------------- fields

# What a definition may contain - anything else is a mistake (a typo such as
# `depend_on` would silently drop a dependency), reported with a suggestion.
TASK_FIELDS = frozenset({"name", "description", "type", "protocol", "method", "params", "depends_on",
                         "dependencies", "timeout", "retry", "join", "optional", "cancel_remaining",
                         "map", "max_items"})
# a map with a body (`map:` + `tasks:`); method / params get their own error in validation
MAP_BODY_FIELDS = frozenset({"name", "description", "depends_on", "dependencies", "map", "max_items", "tasks",
                             "join", "cancel_remaining", "optional", "method", "params"})
# a loop task; join / map / cancel_remaining get their own error in validation
LOOP_FIELDS = frozenset({"name", "description", "depends_on", "dependencies", "loop", "optional",
                         "join", "map", "cancel_remaining"})
WORKFLOW_FIELDS = frozenset({"name", "description", "version", "tasks"})


def task_kind(raw: Dict[str, Any]) -> str:
    if isinstance(raw.get("loop"), dict):
        return "loop"
    if "map" in raw and isinstance(raw.get("tasks"), list):
        return "map"
    return "task"


def unknown_fields(raw: Dict[str, Any], allowed=None, what: Optional[str] = None) -> List[str]:
    """Errors for fields that are not part of a task (or of `allowed`), each
    with the closest known field if there is one."""
    import difflib
    if not isinstance(raw, dict):
        return []
    kind = task_kind(raw)
    if allowed is None:
        allowed = {"loop": LOOP_FIELDS, "map": MAP_BODY_FIELDS, "task": TASK_FIELDS}[kind]
    if what is None:
        name = raw.get("name") or raw.get("id")
        what = {"loop": "loop", "map": "map", "task": "task"}[kind] + (f" {name}" if name else "")
        what = what[0].upper() + what[1:]
    errors = []
    for field in raw:
        if field in allowed or field == "id":          # id: has its own message (resolve)
            continue
        close = difflib.get_close_matches(str(field), sorted(allowed), n=1, cutoff=0.6)
        hint = f" - did you mean {close[0]}?" if close else f" (known: {', '.join(sorted(allowed))})"
        errors.append(f"{what}: '{field}' is not a field{hint}")
    return errors
