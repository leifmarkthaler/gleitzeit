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
