"""Map: one task per item of a list (docs/design/control-flow.md, 2a).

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

import json
import re
import uuid
from typing import Any, Dict, List, Optional

MAP_FIELDS = ("map", "max_items")
MAX_ITEMS_LIMIT = 1000          # per map (design: limits)
DEFAULT_MAX_ITEMS = 100         # without max_items: a map stays bounded anyway
ITEM = "item"
ITEM_INDEX = "item_index"

_FULL = re.compile(r"^\$\{(item(?:\.[^}]+)?|item_index)\}$")
_EMBEDDED = re.compile(r"(?<!\$)\$\{(item(?:\.[^}]+)?|item_index)\}")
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


def _lookup(item: Any, path: str, index: int) -> Any:
    if path == ITEM_INDEX:
        return index
    value = item
    for field in path.split(".")[1:]:
        if isinstance(value, dict) and field in value:
            value = value[field]
        elif isinstance(value, list) and field.lstrip("-").isdigit() and -len(value) <= int(field) < len(value):
            value = value[int(field)]
        else:
            raise MapError(f"${{{path}}}: item {index} has no '{field}'")
    return value


def substitute(value: Any, item: Any, index: int) -> Any:
    """`value` with ${item...} / ${item_index} filled in: a whole-string
    reference keeps the element's type; embedded ones become text (JSON for
    lists and dicts)."""
    if isinstance(value, str):
        full = _FULL.match(value)
        if full:
            return _lookup(item, full.group(1), index)

        def text(m):
            v = _lookup(item, m.group(1), index)
            return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        return _EMBEDDED.sub(text, value)
    if isinstance(value, dict):
        return {k: substitute(v, item, index) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(v, item, index) for v in value]
    return value


def instances(collector: Dict[str, Any], items: List[Any]) -> List[Dict[str, Any]]:
    """One task per item, from the collector (its template). Instances have the
    collector's dependencies, its type, method, retry and timeout; not its map,
    join or cancel_remaining (those are the collector's)."""
    if not isinstance(items, list):
        raise MapError(f"map needs a list, got {type(items).__name__}")
    limit = collector.get("max_items") or DEFAULT_MAX_ITEMS
    if len(items) > limit:
        hint = "" if collector.get("max_items") else f" (the default - set max_items, up to {MAX_ITEMS_LIMIT})"
        raise MapError(f"map gave {len(items)} items, max_items is {limit}{hint}")
    key = collector.get("key") or collector["id"]
    made = []
    for index, item in enumerate(items):
        task = {k: v for k, v in collector.items()
                if k not in MAP_FIELDS + ("id", "key", "name", "join", "cancel_remaining", "optional", "origin")}
        task.update({
            "id": str(uuid.uuid4()),
            "key": instance_key(key, index),
            "name": instance_key(key, index),
            "params": substitute(collector.get("params") or {}, item, index),
            "dependencies": list(collector.get("dependencies") or []),
            "origin": "map",
            "template": collector["id"],
            "item_index": index,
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
        if source is None:
            errors.append("map must be a reference to an upstream result (${task} or ${task.field}) or a list")
        elif source not in dependency_keys:
            errors.append(f"map takes its items from '{source}' - add depends_on: [{source}]")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_ITEMS_LIMIT:
        errors.append(f"max_items must be a whole number from 1 to {MAX_ITEMS_LIMIT} (default {DEFAULT_MAX_ITEMS})")
    key = task.get("key") or ""
    if "[" in key or "#" in key:
        errors.append("'[' and '#' are reserved in task names (map and loop instances)")
    return errors
