"""Loops with a limit (docs/decisions/control-flow.md, 2b; docs/patterns/loop.md).

```yaml
- name: improve
  depends_on: [draft]
  loop:
    start: ${draft}                 # ${previous} in iteration 1 (optional)
    tasks:                          # the body - ids are local to the loop
      - name: critique
        type: python
        params: {inputs: {text: "${previous}"}, code: "result = judge(inputs['text'])"}
      - name: revise
        depends_on: [critique]
        type: python
        params: {inputs: {text: "${previous}", notes: "${critique}"}, code: "..."}
    until: critique.approved == True    # after each iteration (optional)
    max_iterations: 3                   # required
    on_limit: complete                  # or fail
```

The loop task is a **collector**, like a map: when its dependencies are met,
the DependencyWorker commits iteration 1 (`critique#1`, `revise#1`); when an
iteration has completed, `until` is evaluated over its results (as in a
validation task: `critique.approved`, `len(revise) > 100`, `iteration`). Not
met and below the limit: a commit adds the next iteration, its first tasks
depending on the previous iteration's last task. Otherwise the loop task
completes with the last iteration's result (the body's final task) - or
fails, at the limit with `on_limit: fail`.

In the body: `${critique}` is the same iteration's task, `${previous}` the
previous iteration's result (iteration 1: `start`), `${iteration}` the number.
Every node runs once and keeps its result: iteration 2 is new nodes, not a
re-run.

Pure - no Redis here.
"""

import re
import uuid
from typing import Any, Dict, List, Optional

from simpleeval import SimpleEval

from . import scopes

def _positive_int_env(name: str, default: int) -> int:
    """A limit from the environment - a whole number of at least 1, else the default
    (a bad value is reported, not silently used)."""
    import logging
    import os
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
        if value >= 1:
            return value
    except ValueError:
        pass
    logging.getLogger(__name__).warning(f"{name}={raw!r} is not a whole number >= 1 - using {default}")
    return default


# the highest max_iterations a loop may ask for - a guard against runaway loops;
# raise it deliberately for long agent loops (the server's setting decides)
MAX_ITERATIONS_LIMIT = _positive_int_env("GLEITZEIT_MAX_LOOP_ITERATIONS", 100)
MAX_DEPTH = 3                   # levels of nested map / loop bodies
PREVIOUS, ITERATION = "previous", "iteration"
ON_LIMIT = ("complete", "fail")

_REF = re.compile(r"(?<!\$)\$\{([^}]+)\}")
_FUNCTIONS = {"len": len, "abs": abs, "min": min, "max": max, "round": round,
              "str": str, "int": int, "float": float, "bool": bool}     # as in validation tasks


class LoopError(Exception):
    pass


def is_loop(task: Optional[Dict[str, Any]]) -> bool:
    return bool(task) and isinstance(task.get("loop"), dict)


def instance_key(key: str, iteration: int) -> str:
    return f"{key}#{iteration}"


def _body(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    return list(spec.get("tasks") or [])


def _local_deps(task: Dict[str, Any], local: set) -> List[str]:
    return [d for d in task.get("dependencies") or task.get("depends_on") or [] if d in local]


def final_key(spec: Dict[str, Any]) -> str:
    """The body's last task (no other body task depends on it) - its result is
    the iteration's result."""
    body = _body(spec)
    local = {t["key"] for t in body}
    needed = {d for t in body for d in _local_deps(t, local)}
    finals = [t["key"] for t in body if t["key"] not in needed]
    if len(finals) != 1:
        raise LoopError(f"the loop body needs exactly one final task (one no other body task depends on), "
                        f"it has {len(finals)}: {', '.join(finals) or 'none'}")
    return finals[0]


def _bindings(iteration: int, previous: Any):
    """(values, references) of an iteration: ${iteration}, and ${previous} - a
    reference ("${task#k}", the loop's `start` reference) or a value."""
    previous_ref = previous[2:-1] if isinstance(previous, str) and re.fullmatch(r"\$\{[^}]+\}", previous) else None
    values: Dict[str, Any] = {ITERATION: iteration}
    references: Dict[str, str] = {}
    if previous_ref is not None:
        references[PREVIOUS] = previous_ref
    else:
        values[PREVIOUS] = previous
    return values, references


def rewrite(value: Any, iteration: int, local: set, previous: Any) -> Any:
    """Body parameters for one iteration: ${local} -> ${local#n}; ${iteration}
    -> n; ${previous} -> `previous`: a reference string ("${task#k}" or the
    loop's `start` reference) is kept as a reference (resolved when the task
    runs), any other value is put in (whole: its type; in text: as text) -
    core/scopes.py."""
    values, references = _bindings(iteration, previous)
    try:
        return scopes.rewrite(value, values=values, fields=[PREVIOUS], references=references,
                              local=local, suffix=f"#{iteration}")
    except scopes.ScopeError as e:
        raise LoopError(str(e))


def iteration_tasks(collector: Dict[str, Any], iteration: int,
                    previous_final_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """The tasks of one iteration. Iteration 1's first tasks depend on the
    task `start` refers to (if it refers to one); later iterations' first
    tasks on the previous iteration's final task."""
    spec = collector["loop"]
    body = _body(spec)
    local = {t["key"] for t in body}
    ids = {t["key"]: str(uuid.uuid4()) for t in body}
    final = final_key(spec)
    if iteration == 1:
        previous = spec.get("start")
        entry_dep = spec.get("start_task")         # the task `start` refers to (set by the loader)
    else:
        previous = "${" + instance_key(final, iteration - 1) + "}"
        entry_dep = previous_final_id
    values, references = _bindings(iteration, previous)
    # a literal start is the author's - put in as written (core/scopes.py)
    raw = [PREVIOUS] if PREVIOUS in values else []
    made = []
    for t in body:
        try:
            # params, dependencies and - for a map / loop in the body - its spec
            task = scopes.instance(t, ids=ids, suffix=f"#{iteration}", values=values, fields=[PREVIOUS],
                                   references=references, raw=raw)
        except scopes.ScopeError as e:
            raise LoopError(str(e))
        deps = task["dependencies"]
        if not _local_deps(t, local) and entry_dep and entry_dep not in deps:
            deps.append(entry_dep)
        task = {k: v for k, v in task.items() if k not in ("depends_on",)}
        task.update({
            "id": ids[t["key"]],
            "key": instance_key(t["key"], iteration),
            "name": instance_key(t["key"], iteration),
            "dependencies": deps,
            "origin": "loop",
            "template": collector["id"],
            "iteration": iteration,
            "scope": list(collector.get("scope") or []) + [
                {"kind": "loop", "task": collector.get("key") or collector["id"], "iteration": iteration}],
            "loop_key": t.get("base_key", t["key"]),       # the author's name: `until` uses it
            # the loop waits for this one (every body task leads to it): a
            # skipped branch in the body (routing) no longer skips the loop
            "item_final": t["key"] == final,
        })
        if collector.get("replay") == "always":     # a loop inside a `replay: always` map's item
            task["replay"] = "always"
        made.append(task)
    return made


def done(spec: Dict[str, Any], results: Dict[str, Any], iteration: int) -> bool:
    """Whether `until` holds for an iteration's results ({local key: result});
    without `until` the loop runs max_iterations times. The fields of the
    iteration's result (its final task's, if a dict) can be used directly -
    `approved == True` - besides the tasks by name (`review.approved`), which
    win if a field has the same name."""
    until = spec.get("until")
    if not until:
        return False
    evaluator = SimpleEval()
    evaluator.functions = dict(_FUNCTIONS)
    base = {t["key"]: t.get("base_key", t["key"]) for t in _body(spec)}
    final = results.get(base.get(final_key(spec), final_key(spec)))
    fields = {str(k): v for k, v in final.items()} if isinstance(final, dict) else {}
    evaluator.names = {**fields, **results, ITERATION: iteration}
    try:
        return bool(evaluator.eval(until))
    except Exception as e:
        raise LoopError(f"until '{until}' could not be evaluated: {e}")


def check(task: Dict[str, Any], dependency_keys: List[str], outer_keys: List[str]) -> List[str]:
    """Validation errors for a loop task (author's keys)."""
    spec = task.get("loop")
    if not isinstance(spec, dict):
        return ["loop must be a mapping with tasks, max_iterations and (optional) until"]
    errors = []
    body = spec.get("tasks")
    if not isinstance(body, list) or not body or not all(isinstance(t, dict) for t in body):
        return ["loop needs tasks: the body, one iteration"]
    keys = [t.get("key") or t.get("id") for t in body]
    if len(set(keys)) != len(keys) or not all(keys):
        errors.append("loop tasks need unique names")
    for t, k in zip(body, keys):
        written = scopes.author_name(t) or k
        if written and ("[" in written or "#" in written):
            errors.append(f"loop task {k}: '[' and '#' are reserved in task names")
        if k in outer_keys:
            errors.append(f"loop task {k}: the workflow has a task '{k}' already (loop task names are "
                          f"local to the loop, but must not repeat outside it)")
        if written in (PREVIOUS, ITERATION):
            errors.append(f"loop task {k}: '{written}' is reserved in a loop")
    if scopes.depth(task) > MAX_DEPTH:
        errors.append(f"maps and loops nest at most {MAX_DEPTH} levels deep")
    for t in body:
        for d in t.get("dependencies") or t.get("depends_on") or []:
            if d not in keys and d not in dependency_keys:
                errors.append(f"loop task {t.get('key') or t.get('id')}: depends on '{d}' - a task of the body "
                              f"or one the loop depends on")
    try:
        final_key({"tasks": [{**t, "key": t.get("key") or t.get("id")} for t in body]})
    except LoopError as e:
        errors.append(str(e))
    limit = spec.get("max_iterations")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_ITERATIONS_LIMIT:
        errors.append(f"a loop needs max_iterations: a whole number from 1 to {MAX_ITERATIONS_LIMIT}")
    if spec.get("until") is not None and not isinstance(spec.get("until"), str):
        errors.append("until must be an expression (text)")
    if spec.get("on_limit", "complete") not in ON_LIMIT:
        errors.append("on_limit must be complete or fail")
    start = spec.get("start")
    if isinstance(start, str) and _REF.fullmatch(start):
        source = start[2:-1].split(".")[0]
        # an enclosing map's / loop's placeholder (a loop in a map item: start: ${item})
        if source not in dependency_keys and source not in ("item", "item_index", PREVIOUS, ITERATION):
            errors.append(f"loop start takes '{source}' - add depends_on: [{source}]")
    unknown = set(spec) - {"tasks", "until", "max_iterations", "on_limit", "start", "start_task"}
    if unknown:
        errors.append(f"unknown loop field(s): {', '.join(sorted(unknown))}")
    for field in ("join", "map", "cancel_remaining"):
        if field in task:
            errors.append(f"{field} is not supported on a loop task")
    return errors
