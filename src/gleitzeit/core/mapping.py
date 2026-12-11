"""Map: one task per item of a list (docs/decisions/control-flow.md, 2a).

```yaml
- name: summarise
  depends_on: [find_documents]
  map: ${find_documents}        # a list from an upstream result (or a literal list)
  max_items: 50                 # optional, default 100: a run stays bounded
  type: shell
  params: {command: claude, args: [-p, "Summarise ${item}"]}
```

The map task in the definition is the **collector**. When its dependencies
allow it to run, the DependencyWorker resolves the list and commits one
*instance* per item (`summarise[0]`, `summarise[1]`, ... - a new version of
the run's graph, core/commits.py). In an instance `${item}` is the element
(`${item.field}` a field of it) and `${item_index}` its position - put in
when the instance is made, so its node records exactly what it ran with.

The collector depends on its instances (by membership: every node made from
it - core/run_graph.py); its join rule applies to them. It does no work: it
completes with the instance results in item order (`None` for one that did
not complete, if the join tolerates that). Zero items: it completes with [].
More than `max_items`, or no list: the collector fails.

Pure - no Redis here.
"""

import os
import re
import uuid
from typing import Any, Dict, List, Optional

from . import scopes

MAP_FIELDS = ("map", "max_items")
MAX_ITEMS_LIMIT = 1000          # per map (design: limits)
DEFAULT_MAX_ITEMS = 100         # without max_items: a map stays bounded anyway
# all tasks of a run, also those maps add (as the loader's limit for a definition)
MAX_RUN_TASKS = int(os.environ.get("GLEITZEIT_MAX_TASKS_PER_WORKFLOW", "10000"))
ITEM = "item"
ITEM_INDEX = "item_index"

_SOURCE = re.compile(r"^\$\{([^}.]+)(\.[^}]+)?\}$")


class MapError(Exception):
    pass


def is_map(task: Optional[Dict[str, Any]]) -> bool:
    return bool(task) and "map" in task


def instance_key(key: str, index: int) -> str:
    return f"{key}[{index}]"


def is_item_reference(ref: str) -> bool:
    """`item`, `item.x`, `item_index` - references to the map's element."""
    return ref == ITEM_INDEX or ref == ITEM or ref.startswith(ITEM + ".")


def source_task(spec: Any) -> Optional[str]:
    """The task a `map: ${task...}` takes its list from; None for a literal list."""
    if isinstance(spec, str):
        m = _SOURCE.match(spec.strip())
        return m.group(1) if m else None
    return None


def substitute(value: Any, item: Any, index: int, raw: bool = False) -> Any:
    """`value` with ${item...} / ${item_index} filled in: a whole-string
    reference keeps the element's type; embedded ones become text (JSON for
    lists and dicts) - core/scopes.py."""
    try:
        return scopes.rewrite(value, values={ITEM: item, ITEM_INDEX: index}, fields=[ITEM], raw=[ITEM] if raw else [])
    except scopes.ScopeError as e:
        raise MapError(f"${{{e.reference}}}: item {index} has no '{e.field}'")


def has_body(task: Optional[Dict[str, Any]]) -> bool:
    """A map whose items are a small graph (`tasks:`), not one task."""
    return is_map(task) and isinstance(task.get("tasks"), list)


def body_final(collector: Dict[str, Any]) -> str:
    """The body's final task (no other body task depends on it): its result is
    the item's result."""
    from .loops import LoopError, final_key
    try:
        return final_key({"tasks": collector.get("tasks") or []})
    except LoopError as e:
        raise MapError(str(e).replace("loop body", "map body"))


def item_tasks(collector: Dict[str, Any], item: Any, index: int, validating: bool = False,
               raw: bool = False) -> List[Dict[str, Any]]:
    """The tasks of one item of a map with a body: each body task as
    `<name>[i]`; ${name} in the body means this item's task, ${item} /
    ${item_index} the element and its position. The first tasks (no body
    dependencies) wait for the map's dependencies, so they get the same inputs
    as the map. `validating`: keep ${item...} as written (item 0 is checked as
    the graph it will be, before there are items)."""
    body = list(collector.get("tasks") or [])
    key = collector.get("key") or collector["id"]
    local = {t["key"] for t in body}
    ids = {t["key"]: str(uuid.uuid4()) for t in body}
    final = body_final(collector)
    suffix = f"[{index}]"
    scope = list(collector.get("scope") or []) + [{"kind": "map", "task": key, "item_index": index}]
    values = {} if validating else {ITEM: item, ITEM_INDEX: index}
    made = []
    for t in body:
        own = [d for d in t.get("dependencies") or [] if d in local]
        try:
            # params, dependencies and - for a map / loop in the body - its spec
            task = scopes.instance(t, ids=ids, suffix=suffix, values=values, fields=[ITEM],
                                   raw=[ITEM] if raw else [])
        except scopes.ScopeError as e:
            raise MapError(f"${{{e.reference}}}: item {index} has no '{e.field}'")
        deps = task["dependencies"]
        if not own:
            deps = list(dict.fromkeys(list(collector.get("dependencies") or []) + deps))
        task = {k: v for k, v in task.items() if k not in ("depends_on",)}
        task.update({
            "id": ids[t["key"]],
            "key": t["key"] + suffix,
            "name": t["key"] + suffix,
            "dependencies": deps,
            "origin": "map",
            "template": collector["id"],
            "item_index": index,
            "item_final": t["key"] == final,
            "body_key": t.get("base_key", t["key"]),
            "scope": scope,
        })
        if collector.get("replay") == "always":
            # `replay: always` on the map is its items' (audit 0.5.6, R2): the
            # collector is not what runs - its items were reused by their input,
            # items fetching live data among them
            task["replay"] = "always"
        made.append(task)
    return made


def instances(collector: Dict[str, Any], items: List[Any], raw: bool = False) -> List[Dict[str, Any]]:
    """One task per item, from the collector (its template) - or, for a map
    with a body, the body's tasks per item (item_tasks). Instances have the
    collector's dependencies, its type, method, retry and timeout; not its map,
    join or cancel_remaining (those are the collector's).

    `raw`: the items are the author's literal list - put in as written (their
    references resolve); items from a result are data (core/scopes.py)."""
    if not isinstance(items, list):
        raise MapError(f"map needs a list, got {type(items).__name__}")
    limit = collector.get("max_items") or DEFAULT_MAX_ITEMS
    if len(items) > limit:
        hint = "" if collector.get("max_items") else f" (the default - set max_items, up to {MAX_ITEMS_LIMIT})"
        raise MapError(f"map gave {len(items)} items, max_items is {limit}{hint}")
    if has_body(collector):
        return [t for index, item in enumerate(items) for t in item_tasks(collector, item, index, raw=raw)]
    key = collector.get("key") or collector["id"]
    made = []
    for index, item in enumerate(items):
        # a copy of the collector without what makes it a collector - nor its own
        # place in an outer map item / loop iteration (item_final, body_key, ...:
        # an instance that inherited item_final False was not counted as an item,
        # so a nested map that was not its body's last task never finished)
        task = {k: v for k, v in collector.items()
                if k not in MAP_FIELDS + ("id", "key", "name", "join", "cancel_remaining", "optional", "origin",
                                          "item_final", "body_key", "base_key", "loop_key", "iteration")}
        task.update({
            "id": str(uuid.uuid4()),
            "key": instance_key(key, index),
            "name": instance_key(key, index),
            "params": substitute(collector.get("params") or {}, item, index, raw=raw),
            "dependencies": list(collector.get("dependencies") or []),
            "origin": "map",
            "template": collector["id"],
            "item_index": index,
            # where it belongs, outermost first - part of the node (the audit trail)
            "scope": list(collector.get("scope") or []) + [{"kind": "map", "task": key, "item_index": index}],
        })
        made.append(task)
    return made


def check(task: Dict[str, Any], dependency_keys: List[str]) -> List[str]:
    """Validation errors for a map task (written as the author's keys)."""
    errors = []
    spec, limit = task.get("map"), task.get("max_items", DEFAULT_MAX_ITEMS)
    if isinstance(spec, list):
        if isinstance(limit, int) and len(spec) > limit:
            errors.append(f"map has {len(spec)} items, max_items is {limit}")
    else:
        source = source_task(spec)
        in_map_body = any(s.get("kind") == "map" for s in task.get("scope") or [])
        if source is None:
            errors.append("map must be a reference to an upstream result (${task} or ${task.field}) or a list")
        elif source == ITEM:
            # ${item} / ${item.field}: the outer map's element - put in per item, so the
            # nested map gets it as its list (it used to be refused: "add depends_on: [item]")
            if not in_map_body:
                errors.append("map: ${item} is the element of a map - it is only defined in a map's "
                              "body (tasks:); here, take the list from a task (${task} or ${task.field})")
        elif source not in dependency_keys:
            errors.append(f"map takes its items from '{source}' - add depends_on: [{source}]")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_ITEMS_LIMIT:
        errors.append(f"max_items must be a whole number from 1 to {MAX_ITEMS_LIMIT} (default {DEFAULT_MAX_ITEMS})")
    key = scopes.author_name(task)
    if "[" in key or "#" in key:
        errors.append("'[' and '#' are reserved in task names (map and loop instances)")
    return errors


def check_body(task: Dict[str, Any], dependency_keys: List[str]) -> List[str]:
    """Validation errors for a map's body (author's keys; uniqueness of the
    body's names across the run is checked by the loader)."""
    body = task.get("tasks")
    if not isinstance(body, list) or not body or not all(isinstance(t, dict) for t in body):
        return ["a map's tasks: is the body - a list of tasks"]
    errors = []
    keys = [t.get("key") or t.get("name") for t in body]
    if len(set(keys)) != len(keys) or not all(keys):
        errors.append("the map's body tasks need unique names")
    for t in body:
        me = t.get("key") or t.get("name")
        for d in t.get("dependencies") or t.get("depends_on") or []:
            if d not in keys and d not in dependency_keys:
                errors.append(f"map body task {me}: depends on '{d}' - a task of the body or one the map depends on")
    from .loops import MAX_DEPTH
    if scopes.depth(task) > MAX_DEPTH:
        errors.append(f"maps and loops nest at most {MAX_DEPTH} levels deep")
    try:
        body_final({**task, "tasks": [{**t, "key": t.get("key") or t.get("name")} for t in body]})
    except MapError as e:
        errors.append(str(e))
    for field in ("type", "method", "params"):
        if field in task and field != "type":
            errors.append(f"a map with a body (tasks:) has no {field} of its own - put it on its tasks")
    return errors
