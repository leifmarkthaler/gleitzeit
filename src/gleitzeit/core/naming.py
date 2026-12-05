"""A task's name - the one field that identifies a task in a definition.

`name` is what `depends_on`, `${name.field}`, `inputs["name"]`, the UI and the
API use; internally a task also has a UUID (never written by authors).

`id:` was accepted as well (and with both, `id` identified the task and
`name` was a label). It still works for now, with a warning; both on one task
is an error - a task has one name. A label belongs in `description`.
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
    if name is not None and legacy is not None and name != legacy:
        errors.append(f"Task {legacy}: has id '{legacy}' and name '{name}' - a task has one name: "
                      f"write name: {legacy} (and put a label in description)")
        return str(legacy), errors, warnings
    if name is None and legacy is not None:
        name = legacy
        warnings.append(f"Task {legacy}: write name: instead of id: (id: still works for now)")
    if name is None:
        return None, errors, warnings
    name = str(name)
    if not VALID.match(name):
        errors.append(f"Task '{name}': a name may contain letters, digits, _ and - "
                      f"(it is used in ${{{name}.field}}){where}")
    return name, errors, warnings
