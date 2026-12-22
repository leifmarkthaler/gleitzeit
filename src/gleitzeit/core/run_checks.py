"""
What stands out in a run - found from its record, without a model.

Part of the report (core/report.py, `checks`): for every run, live or archived,
the same run always gives the same checks. Each is
{kind, severity, task, evidence}; severity is `problem` (something is missing
or wrong), `warning` (it went through, but not cleanly) or `info`.

The kinds - what using Gleitzeit with real models showed is worth seeing:

- failed       a task failed for good
- gap          a map / loop completed with failed items (a tolerant join
               fills them with None) - the result is incomplete
- timeout, lost, interrupted, discarded, unavailable, invalid_json, error
               a task needed more than one attempt - and why the earlier ones
               did not count
- invalid      a json/validate step found the data not valid (on_invalid: keep)
- queued       tasks waited for a slot of a model endpoint (max_concurrent)
- skipped      a validation decided steps should not run
- blocked      steps did not run because something before them stopped
               (a failed task, or a validation that blocks)
- reused       a replay took results from the run it replays
- history      the run's history does not verify

Instances of one step (`extract[3]`, `critique#2`) with the same finding are
combined - `extract[*]`, with how many and which.
"""

import json
import re
from typing import Any, Dict, List, Optional

SEVERITIES = ("problem", "warning", "info")
QUEUED_NOTABLE_S = 30            # a wait for a slot worth mentioning
EXAMPLES = 5                     # instances named in a combined check


def _base(name: str) -> str:
    """The step an instance belongs to: extract[3] -> extract[*], critique#2 -> critique#*."""
    return re.sub(r"#\d+", "#*", re.sub(r"\[\d+\]", "[*]", name))


def _short(text: Any, limit: int = 200) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[:limit] + "..."


def _why(attempt: Dict[str, Any]) -> Optional[str]:
    """Why an attempt did not count: the kind of check it makes."""
    status, error = attempt.get("status"), str(attempt.get("error") or "")
    if status in ("lost", "interrupted", "discarded", "invalid_json"):
        return status
    if status not in ("failed", "cancelled"):
        return None
    if "timed out" in error or "TIMEOUT" in error or "did not answer within" in error:
        return "timeout"
    if "PROVIDER_NOT_AVAILABLE" in error or "circuit breaker" in error:
        return "unavailable"
    return "error"


def _result(state: Dict[str, Any]) -> Any:
    raw = state.get("result")
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def find(entries: List[Dict[str, Any]], nodes: Dict[str, Dict[str, Any]],
         history: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """The checks of a run. entries: the manifest's tasks ({task_id, key, state,
    attempts}); nodes: the run graph's tasks by id."""
    raw: List[Dict[str, Any]] = []

    def add(kind, severity, task, evidence):
        raw.append({"kind": kind, "severity": severity, "task": task, "evidence": evidence})

    by_id = {e["task_id"]: e for e in entries}
    for entry in entries:
        name, state = entry["key"], entry.get("state") or {}
        node = nodes.get(entry["task_id"]) or {}
        status = state.get("status")
        attempts = entry.get("attempts") or []

        if status == "failed":
            add("failed", "problem", name, _short(state.get("error")))

        # attempts that did not count - on a task that got through in the end, or not
        earlier = [a for a in attempts if _why(a)]
        if status == "failed" and earlier and _why(attempts[-1]):
            earlier = earlier[:-1]                     # the final failure is the `failed` check
        for attempt in earlier:
            why = _why(attempt)
            severity = "warning" if why in ("timeout", "lost", "unavailable", "discarded") else "info"
            outcome = f"; completed on attempt {len(attempts)}" if status == "completed" else ""
            add(why, severity, name, f"attempt {attempt.get('attempt', '?')}: "
                                     f"{_short(attempt.get('error') or why, 160)}{outcome}")

        # a json/validate step that kept data that is not valid
        if node.get("method") == "json/validate" and status == "completed":
            result = _result(state)
            if isinstance(result, dict) and result.get("valid") is False:
                add("invalid", "warning", name, "not valid: " + "; ".join(result.get("errors") or [])[:300])

        try:
            queued = float(state.get("queued_s") or 0)
        except ValueError:
            queued = 0.0
        if queued >= QUEUED_NOTABLE_S:
            add("queued", "info", name, f"waited {queued:.0f} s for a slot")

        if status == "skipped":
            add("skipped", "info", name, "skipped by a validation")
        elif status == "blocked":
            add("blocked", "info", name, "not run - a task before it failed or a validation stopped it")

        if state.get("reused_from"):
            add("reused", "info", name, f"reused from {str(state['reused_from']).split('/')[0]}")

    # maps and loops with gaps: an item with a failed or cancelled task - not
    # only its last one (the last is then blocked) - is None in the result
    status_of = lambda t: ((by_id.get(t["id"]) or {}).get("state") or {}).get("status")   # noqa: E731
    for collector_id, node in nodes.items():
        if not (node.get("map") is not None or node.get("loop") is not None):
            continue
        made = [t for t in nodes.values() if t.get("template") == collector_id]
        items = {t.get("item_index", t["id"]) for t in made if t.get("item_final", True)}
        failed = [t for t in made if status_of(t) in ("failed", "cancelled")]
        broken = sorted({t.get("item_index", t["id"]) for t in failed}, key=str)
        if failed and status_of({"id": collector_id}) == "completed":
            names = ", ".join(t.get("key", t["id"]) for t in failed[:EXAMPLES])
            add("gap", "problem", node.get("key", collector_id),
                f"{len(broken)} of {len(items)} items incomplete - the result has None for them "
                f"(join: {node.get('join') or 'all_done'}); failed: {names}")

    if history and history.get("verified") is False:
        add("history", "problem", "(run)", "the history does not verify: " + "; ".join(history.get("problems") or []))

    return _combined(raw)


def _combined(raw: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One check per (kind, severity, step): instances of a step combined."""
    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for c in raw:
        groups.setdefault((c["kind"], c["severity"], _base(c["task"])), []).append(c)
    out = []
    for (kind, severity, base), items in groups.items():
        if len(items) == 1:
            out.append(items[0])
            continue
        names = sorted({c["task"] for c in items})
        shown = ", ".join(names[:EXAMPLES]) + (f", ... ({len(names) - EXAMPLES} more)" if len(names) > EXAMPLES else "")
        if kind == "queued":
            waits = [float(re.search(r"waited (\d+)", c["evidence"]).group(1)) for c in items]
            evidence = f"{len(names)} tasks waited for a slot, up to {max(waits):.0f} s: {shown}"
        elif kind == "reused":
            evidence = f"{len(names)} tasks {items[0]['evidence']}: {shown}"
        else:
            evidence = f"{len(items)} times in {len(names)} task(s) - {shown}; e.g. {items[0]['evidence']}"
        out.append({"kind": kind, "severity": severity, "task": base if len(names) > 1 else names[0],
                    "evidence": evidence, "count": len(items)})
    order = {s: i for i, s in enumerate(SEVERITIES)}
    return sorted(out, key=lambda c: (order[c["severity"]], c["kind"], c["task"]))


def summary(checks: List[Dict[str, Any]]) -> Dict[str, int]:
    """{problem: n, warning: n, info: n} - for a badge."""
    return {s: sum(1 for c in checks if c["severity"] == s) for s in SEVERITIES}


async def record(redis, workflow_id: str, generation: Optional[int] = None,
                 while_final: bool = False) -> Optional[Dict[str, int]]:
    """Compute a finished run's checks once and keep their summary in its state
    (`checks`) - the lists show it without building every run's report. The
    checks of a finished run do not change; a resumed run's are recomputed
    when it finishes again (archive.unmark_finished drops them)."""
    from .archive import build_manifest
    from .report import build_report
    from .sharding import default_sharding
    state = default_sharding.get_workflow_key("state", workflow_id).encode()
    # the finish they are for: given by the finish's own job (archive.mark_finished), else as now
    if generation is None:
        generation = await redis.hget(state, b"finish_generation") or b"0"
    generation = str(int(generation)).encode()
    from .evidence import off_loop
    # the report is pure computation over the manifest: off the worker's loop (core/evidence.py)
    report = await off_loop(build_report, await build_manifest(redis, workflow_id, events=False))
    counts = report["outcome"]["checks"]
    # only into a state that is still there: computed in the background, the run
    # may have been archived (its keys deleted) meanwhile - a plain HSET made
    # the state again, with just this field, and the run looked live; and only
    # for the finish they were computed for: a run resumed meanwhile
    # (archive.unmark_finished) moved its finish generation on
    # `while_final` (the archiver's backfill): and only while the run's status is still final
    from .statuses import WORKFLOW_FINAL
    fence = [generation, ",".join(sorted(WORKFLOW_FINAL))] if while_final else [generation]
    await redis.eval(_SET_IF_THERE, 1, state, json.dumps(counts), *fence)
    return counts


_SET_IF_THERE = """
if redis.call('EXISTS', KEYS[1]) == 1 and
   (ARGV[2] == nil or (redis.call('HGET', KEYS[1], 'finish_generation') or '0') == ARGV[2]) and
   (ARGV[3] == nil or string.find(',' .. ARGV[3] .. ',',
                                  ',' .. (redis.call('HGET', KEYS[1], 'status') or '') .. ',', 1, true)) then
  redis.call('HSET', KEYS[1], 'checks', ARGV[1]) return 1
end
return 0
"""


def stored(state: Dict[str, Any]) -> Optional[Dict[str, int]]:
    """The summary kept in a run's state - None for a run from before it, or not finished."""
    try:
        value = json.loads(state.get("checks") or "null")
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


async def backfill(redis, newest: int = 500, scan: int = 20000) -> int:
    """Compute the checks of finished runs that have none kept - runs that
    finished before they existed: the newest `newest` that are not test runs
    (the lists show the newest and hide test runs - a test suite finishes
    hundreds); one at a time, at archiver start. Returns how many."""
    from .archive import finished_index_key
    from .run_index import labels_in
    from .sharding import default_sharding
    finished = []
    for shard in range(default_sharding.num_shards):
        finished += await redis.zrevrange(finished_index_key(shard), 0, scan - 1, withscores=True)
    done = seen = 0
    for raw, _ in sorted(finished, key=lambda e: -e[1])[:scan]:
        if seen >= newest:
            break
        workflow_id = raw.decode() if isinstance(raw, bytes) else raw
        state_key = default_sharding.get_workflow_key("state", workflow_id).encode()
        checks, labels, generation = await redis.hmget(state_key, [b"checks", b"labels", b"finish_generation"])
        if "test" in labels_in({"labels": (labels or b"[]").decode()}):
            continue
        seen += 1
        if checks is not None or not await redis.exists(state_key):
            continue
        # for the finish it was listed for: its generation read first, then the run still
        # listed as finished - a resume takes it off the list before it moves the generation
        # on (archive.unmark_finished), so a run resumed since the list was taken is passed
        # over, and one resumed later has the checks refused by their generation
        shard = default_sharding.get_shard(workflow_id)
        if await redis.zscore(finished_index_key(shard), workflow_id.encode()) is None:
            continue
        try:
            await record(redis, workflow_id, generation=int(generation or 0), while_final=True)
            done += 1
        except Exception:
            continue                         # a run whose record is incomplete: no checks, no harm
    return done

