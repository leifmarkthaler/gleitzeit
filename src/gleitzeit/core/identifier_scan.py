"""Existing identifiers against the stricter rules of 0.5.9 - a report, nothing
changed (independent identifier review, I7).

0.5.9 checks run ids with fullmatch (a final newline passed before: G1), the
archive refuses control characters in run ids (G6), and signal tasks take the
API's signal names (G7). Runs created before may carry ids or definitions the
new rules refuse. They are listed here - never renamed, never rewritten:
sealed evidence names them as they are. A live run whose id the archive now
refuses stays in Redis (archiving it fails with that reason) until an
administrator decides; the report says which runs those are.
"""

import json
from typing import Any, Dict, List, Optional

from . import signals


def run_id_problems(workflow_id: str) -> List[str]:
    """Why a run id fails the 0.5.9 rules (empty: it passes)."""
    from ..api.routes.workflows import RUN_ID
    from .archive import _id
    out = []
    if not RUN_ID.fullmatch(workflow_id):
        out.append("not a valid run id for submission (1-128 letters, digits, `_ . -`)")
    try:
        _id(workflow_id)
    except ValueError:
        out.append("refused by the archive (control character or path element) - it cannot be archived")
    return out


def definition_problems(definition: Dict[str, Any]) -> List[str]:
    """Signal names in a stored definition that the 0.5.9 validation refuses."""
    out = []
    for task in (definition or {}).get("tasks") or []:
        method = task.get("method") or ""
        for p in signals.name_problems(method, task.get("params") or {}):
            out.append(f"task {task.get('key') or task.get('name') or task.get('id')}: {p}")
    return out


async def scan(redis, archive=None, limit: Optional[int] = None) -> Dict[str, Any]:
    """{"live": [{run, problems}], "archived": [...], "checked": {live, archived}} -
    read only. `archive`: also the archived runs' ids (their object names)."""
    from .sharding import default_sharding
    report: Dict[str, Any] = {"live": [], "archived": [], "checked": {"live": 0, "archived": 0}}
    async for key in redis.scan_iter(match=b"{shard:*}:workflow:state:*", count=1000):
        workflow_id = key.decode("utf-8", "replace").split(":workflow:state:", 1)[1]
        report["checked"]["live"] += 1
        problems = run_id_problems(workflow_id)
        raw = await redis.hget(default_sharding.get_workflow_key("data", workflow_id).encode(), b"workflow")
        if raw:
            try:
                problems += definition_problems(json.loads(raw))
            except ValueError:
                problems.append("its stored definition is not JSON")
        if problems:
            report["live"].append({"run": workflow_id, "problems": problems})
        if limit and report["checked"]["live"] >= limit:
            break
    if archive is not None:
        for name in await archive.store.list("runs/"):
            if not name.endswith(".json"):
                continue
            workflow_id = name[len("runs/"):-len(".json")]
            report["checked"]["archived"] += 1
            problems = run_id_problems(workflow_id)
            if problems:
                report["archived"].append({"run": workflow_id, "problems": problems})
    return report
