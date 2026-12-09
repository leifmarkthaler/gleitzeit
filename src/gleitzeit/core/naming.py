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
    if not VALID.fullmatch(name):          # match() let "build\n" through: $ matches before a final newline
        errors.append(f"Task '{name}': a name may contain letters, digits, _ and - "
                      f"(it is used in ${{{name}.field}}){where}")
    return name, errors, warnings


# ---------------------------------------------------------------- fields

# What a definition may contain - anything else is a mistake (a typo such as
# `depend_on` would silently drop a dependency), reported with a suggestion.
TASK_FIELDS = frozenset({"name", "description", "type", "protocol", "method", "params", "depends_on",
                         "dependencies", "timeout", "retry", "join", "optional", "cancel_remaining",
                         "map", "max_items", "replay"})
# a map with a body (`map:` + `tasks:`); method / params get their own error in validation
MAP_BODY_FIELDS = frozenset({"name", "description", "depends_on", "dependencies", "map", "max_items", "tasks",
                             "join", "cancel_remaining", "optional", "method", "params", "replay"})
# a loop task; join / map / cancel_remaining get their own error in validation
LOOP_FIELDS = frozenset({"name", "description", "depends_on", "dependencies", "loop", "optional",
                         "join", "map", "cancel_remaining"})
WORKFLOW_FIELDS = frozenset({"name", "description", "version", "tasks", "result"})
# `retry:` - as written (max_attempts, backoff, delay) and as stored (max_retries, strategy,
# base_delay - a stored definition is submitted again by replay)
RETRY_FIELDS = frozenset({"max_attempts", "backoff", "delay", "max_delay", "jitter", "multiplier",
                          "max_retries", "strategy", "base_delay"})
BACKOFFS = ("exponential", "linear", "fixed", "exponential_jitter")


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
    if "replay" in allowed and raw.get("replay", "always") != "always":
        errors.append(f"{what}: replay must be 'always' (the task runs in every replay) - or left out")
    retry = raw.get("retry") if kind == "task" and allowed is TASK_FIELDS else None
    if retry is not None:
        if not isinstance(retry, dict):
            errors.append(f"{what}: retry must be a mapping (max_attempts, backoff, delay, ...)")
        else:
            errors += unknown_fields(retry, RETRY_FIELDS, f"{what} retry")
            backoff = retry.get("backoff", retry.get("strategy"))
            if backoff is not None and backoff not in BACKOFFS:
                errors.append(f"{what} retry: backoff must be exponential, linear or fixed")
            attempts = retry.get("max_attempts")
            if attempts is not None and (isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1):
                errors.append(f"{what} retry: max_attempts must be a whole number >= 1 (1: no retries)")
            errors += _retry_values(retry, what)
    return errors


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _retry_values(retry: Dict[str, Any], what: str) -> List[str]:
    """The values of a `retry:` besides max_attempts and backoff: they used to be
    accepted whatever they were - `delay: "ten"` broke the retry at run time."""
    errors = []
    retries = retry.get("max_retries")
    if retries is not None and (isinstance(retries, bool) or not isinstance(retries, int) or retries < 0):
        errors.append(f"{what} retry: max_retries must be a whole number >= 0 (0: no retries)")
    for key in ("delay", "base_delay", "max_delay"):
        if retry.get(key) is not None and not (_number(retry[key]) and retry[key] >= 0):
            errors.append(f"{what} retry: {key} must be a number of seconds >= 0")
    if retry.get("multiplier") is not None and not (_number(retry["multiplier"]) and retry["multiplier"] > 0):
        errors.append(f"{what} retry: multiplier must be a number > 0")
    if retry.get("jitter") is not None and not isinstance(retry["jitter"], bool):
        errors.append(f"{what} retry: jitter must be true or false")
    for one, other in (("max_attempts", "max_retries"), ("delay", "base_delay"), ("backoff", "strategy")):
        if retry.get(one) is not None and retry.get(other) is not None:
            errors.append(f"{what} retry: {one} and {other} say the same - use one of them")
    return errors
