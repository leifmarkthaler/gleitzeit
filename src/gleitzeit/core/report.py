"""
A run's report (docs/decisions/reports.md): one structured summary of a run -
what was submitted, what came out, how it went, its history - computed from
the run's manifest (core/archive.build_manifest for a live run, the stored one
for an archived run), so both go through the same code.

Computed, not stored: completed results do not change and the history is
hash-chained, so the report is a function of the run; `describes` names the
history head it was made from. Nothing in it changes between two reports of
the same head (no "generated at").
"""

import asyncio
import json
from datetime import datetime
from typing import Any, Dict, Optional

from . import replay, run_checks, run_result, run_times
from .blobs import THRESHOLD, is_ref

REPORT_FORMAT = 1
MAX_TASKS = 1000
PREVIEW_CHARS = 2000
ERROR_CHARS = 2000
REPORT_YIELD_EVERY = 200       # tasks between yields to the event loop (a large run, core/evidence.py)


_seconds = run_times.seconds


def _cut(text: Any, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + f" ... ({len(text) - limit} more characters)"


def _sized(result: Dict[str, Any]) -> Dict[str, Any]:
    """The value in full up to the blob threshold; larger: a preview and the size."""
    if "value" not in result:
        return result
    text = json.dumps(result["value"], ensure_ascii=False, default=str)
    out = dict(result, size=len(text.encode()))
    if len(text.encode()) > THRESHOLD:
        value = out.pop("value")
        out["preview"] = _cut(value if isinstance(value, str) else text, PREVIEW_CHARS)
    return out


def _value_loader(reader, archive):
    """How a result's value is read: a blob from Redis, else from the archive."""
    from .blobs import blob_key, load

    async def value_of(v):
        if not is_ref(v):
            return v
        if archive is not None:
            data = await reader.get(blob_key(v["run"], v["$blob"])) or await archive.get_blob(v["$blob"])
            if data is not None:
                return json.loads(data)
        return await load(reader, v)
    return value_of


async def run_result_of(manifest: Dict[str, Any], reader=None, archive=None,
                        value_filter=None) -> Dict[str, Any]:
    """The run's result in full - what the report shows (it cuts a large one to a
    preview): {"from", "reference", "available", "value" | "reason" / "missing"}.
    `value_filter`: applied to each task's result, from its root, before the
    result's parts are taken from it (a redacted export: rules mean paths in a
    task's result, as in its PROV)."""
    from .archive import ManifestRedis
    reader = reader or ManifestRedis(manifest)
    state = manifest.get("state") or {}
    definition = manifest.get("definition") or {}
    if not definition.get("tasks"):          # refused by validation, not loaded yet
        return {"from": None, "reference": None, "available": False,
                "reason": "refused by validation" if state.get("error") else "not loaded yet"}
    by_name = {e["key"]: e["state"] for e in manifest.get("tasks") or []}
    spec = run_result.spec_of(definition)
    loader = _value_loader(reader, archive)
    if value_filter is not None:
        plain_loader = loader

        async def loader(v):
            return value_filter(await plain_loader(v))
    result = await run_result.evaluate(spec["spec"], by_name, loader)
    return {"from": spec["from"], "reference": spec["spec"], **result}


async def build_report(manifest: Dict[str, Any], reader=None, archive=None,
                       value_filter=None) -> Dict[str, Any]:
    """The report of a run, from its manifest. `reader`: where blob values are read
    (live Redis; by default a read-only view of the manifest - blobs then come
    from the archive). `value_filter`: applied to each task's result the run's
    result is made of, before a large one is cut to a preview - a redacted
    export filters whole values, not the first characters of a text
    (core/crate.py)."""
    from . import commits, run_graph
    from .archive import ManifestRedis, backup_status
    wf = manifest["workflow_id"]
    view = ManifestRedis(manifest)
    reader = reader or view
    state = manifest.get("state") or {}
    definition = manifest.get("definition") or {}
    graph_data = manifest.get("graph") or {}
    chain = graph_data.get("commits") or []
    objects = graph_data.get("objects") or {}

    # the tasks at the head, with their state
    graph = await run_graph.load(view, wf)
    nodes = {t["id"]: t for t in (graph.tasks if graph else definition.get("tasks", []))}
    entries = manifest.get("tasks") or []

    # the result (run_result_of), a large one cut to a preview - GET .../result has it in full
    result = _sized(await run_result_of(manifest, reader, archive, value_filter))

    # the tasks and the outcome
    counts: Dict[str, int] = {}
    tasks, errors, attempts_total = [], [], 0
    for i, entry in enumerate(entries):
        if i and i % REPORT_YIELD_EVERY == 0:          # a large run: let the loop's other work run
            await asyncio.sleep(0)
        node, ts = nodes.get(entry["task_id"]) or {}, entry.get("state") or {}
        status = ts.get("status") or "pending"
        counts[status] = counts.get(status, 0) + 1
        attempts = len(entry.get("attempts") or []) or int(ts.get("attempts") or 0) or (
            1 if status in ("completed", "failed") else 0)
        attempts_total += attempts
        end = ts.get("completed_at") or ts.get("failed_at") or ts.get("cancelled_at")
        begin = ts.get("started_at") or ts.get("executed_at")
        tasks.append({"name": entry["key"], "task_id": entry["task_id"],
                      "type": node.get("type") or (node.get("protocol") or "").split("/")[0] or None,
                      "status": status, "started_at": begin, "finished_at": end,
                      "duration_s": _seconds(begin, end),
                      "attempts": attempts, "scope": node.get("scope") or [],
                      "added_by": node.get("origin", "definition")})
        if status == "failed" or (ts.get("error") and status not in ("completed", "skipped")):
            errors.append({"task": entry["key"], "error": _cut(ts.get("error"), ERROR_CHARS),
                           "attempts": attempts, "retry_decision": ts.get("retry_decision")})
    if state.get("error") and not errors:                      # the run itself (e.g. refused by validation)
        errors.append({"task": "(workflow)", "error": _cut(state["error"], ERROR_CHARS), "attempts": 0})

    # the history
    problems = await commits.verify_chain(view, wf) if chain else []
    history = {"versions": len(chain), "verified": not problems, "problems": problems}
    if archive is not None and chain:
        history["backup"] = (await backup_status(view, archive, wf)).get("state")

    # what stands out - found from the record, without a model (core/run_checks.py)
    checks = run_checks.find(entries, nodes, history)

    # the files the tasks produced (core/files.py) - by hash
    from . import files as run_files
    files = [{"task": e["key"], **record} for e in entries for record in run_files.records_of(e.get("state") or {})]

    # the definition as submitted: the history's v0 holds it, content-addressed - the
    # very object its address names (the loaded form, converted back, says
    # `protocol: shell/v1` where the author wrote `type: shell`)
    address = (objects.get(chain[0]) or {}).get("definition") if chain else None
    submitted = objects.get(address) if address else None
    if submitted is None:
        submitted = replay.submittable(definition) if definition else _refused(state)

    times = run_times.run_times(state)
    report = {
        "report": REPORT_FORMAT,
        "describes": {"head": chain[-1] if chain else None, "version": len(chain) - 1 if chain else None},
        "run": {"id": wf, "name": state.get("name") or definition.get("name"), "status": state.get("status"),
                "submitted_at": state.get("submitted_at") or manifest.get("submitted_at"),
                **times,
                "replay_of": state.get("replay_of"),
                **({"replay_from_version": int(state["replay_from_version"])}
                   if state.get("replay_of") and state.get("replay_from_version") not in (None, "") else {}),
                "labels": _labels(state)},
        "definition": {"address": address,
                       "as_submitted": submitted},
        "result": result,
        "outcome": {"tasks": len(entries), **dict(sorted(counts.items())), "attempts": attempts_total,
                    "errors": errors, "checks": run_checks.summary(checks)},
        "checks": checks,
        "files": files,
        "tasks": tasks[:MAX_TASKS],
        "history": history,
        # the evidence seal (core/evidence.py) - its state as recorded, not verified
        # here (GET .../history?verify=true); kept out of `history` and the checks:
        # the run's sealed record is computed from this report
        "evidence": _evidence_summary(manifest),
        "lineage": {"replay_of": (manifest.get("lineage") or {}).get("replay_of"),
                    "replays": (manifest.get("lineage") or {}).get("replays") or []},
    }
    if not definition and state.get("error"):
        report["run"]["rejected"] = True          # refused by validation - it never started
    if len(tasks) > MAX_TASKS:
        report["tasks_omitted"] = len(tasks) - MAX_TASKS
    return report


def _evidence_summary(manifest: Dict[str, Any]) -> Dict[str, Any]:
    seals = manifest.get("seals") or []
    state = manifest.get("state") or {}
    if not seals:
        return {"state": state.get("evidence_state") or "unsealed"}
    env = seals[-1]["envelope"]
    return {"state": state.get("evidence_state") or "sealed", "version": env.get("version"),
            "seal": seals[-1].get("seal"), "sealed_at": env.get("sealed_at"),
            "retrospective": env.get("retrospective", False), "checked_at": state.get("evidence_checked_at")}


def _labels(state: Dict[str, Any]):
    from .run_index import labels_in
    return labels_in(state)


def _refused(state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What a run refused by validation was submitted as (the loader keeps it)."""
    try:
        return json.loads(state["submitted_definition"]) if state.get("submitted_definition") else None
    except ValueError:
        return None


# ---------------------------------------------------------------- Markdown

def _md_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return json.dumps(value)
    return "```json\n" + json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n```"


def markdown(report: Dict[str, Any]) -> str:
    """The report as Markdown - the same layout for every run."""
    run, result, outcome, history = report["run"], report["result"], report["outcome"], report["history"]
    duration = f" in {run['duration_s']:.1f} s" if run.get("duration_s") is not None else ""
    status = "**refused by validation** - never started" if run.get("rejected") else f"**{run.get('status')}**{duration}"
    lines = [f"# {run.get('name') or run['id']}", "",
             f"{status} - run `{run['id']}`"
             + (f", replay of `{run['replay_of']}`" if run.get("replay_of") else "")
             + (f" from version {run['replay_from_version']}" if run.get("replay_from_version") else ""), ""]

    lines += ["## Result", ""]
    if result.get("available"):
        lines += [_md_value(result["value"]) if "value" in result
                  else f"(large: {result['size']} bytes - preview)\n\n{result['preview']}"]
    else:
        missing = result.get("missing") or {}
        lines += [f"Not available: {result.get('reason') or '; '.join(f'{k}: {v}' for k, v in missing.items())}"]
        if isinstance(result.get("value"), dict) and any(v is not None for v in result["value"].values()):
            lines += ["", "Available parts:", "", _md_value({k: v for k, v in result["value"].items() if v is not None})]
    if result.get("from"):
        lines += ["", f"_From {'`result:` ' if result['from'] == 'result' else 'the leaves '}"
                      f"`{json.dumps(result['reference'], ensure_ascii=False)}`_"]
    lines.append("")

    counts = ", ".join(f"{k} {v}" for k, v in outcome.items() if k not in ("tasks", "attempts", "errors", "checks"))
    plural = lambda n, word: f"{n} {word}{'' if n == 1 else 's'}"
    lines += ["## Outcome", "", f"{plural(outcome['tasks'], 'task')} - {counts}; {plural(outcome['attempts'], 'attempt')}"
              if outcome["tasks"] else "No tasks ran.", ""]
    for e in outcome["errors"]:
        lines += [f"- **{e['task']}**" + (f" ({plural(e['attempts'], 'attempt')})" if e.get("attempts") else "") + f": {e['error']}"]
    if outcome["errors"]:
        lines.append("")

    against = (report.get("lineage") or {}).get("against_original")
    if against:
        lines += ["## Against the original", ""]
        if not against.get("available"):
            lines += [f"Not compared with `{against['original']}`: {against.get('reason')}", ""]
        else:
            said = {"same": "the same outputs", "different": "different outputs",
                    "inconclusive": "not conclusive (incomplete)"}[against["outcome"]]
            counts = ", ".join(f"{n} {c.replace('_', ' ')}" for c, n in against["counts"].items())
            lines += [f"Compared with `{against['original']}`: {said}"
                      + ("; the result differs" if against.get("result_differs") else "")
                      + f". {counts}" + (f"; {against['reused']} reused" if against.get("reused") else "") + ".", ""]
            for root in against["roots"]:
                where = f" ({', '.join(root['definition_changes'])})" if root.get("definition_changes") else ""
                lines.append(f"- root divergence **{root['key']}**: {root['classification'].replace('_', ' ')}{where}")
            if against["roots"]:
                lines.append("")
            lines += [f"_`gleitzeit diff {report['run']['id']}` shows every task._", ""]

    checks = report.get("checks") or []
    lines += ["## Checks", ""]
    if checks:
        for c in checks:
            lines.append(f"- **{c['severity']}** `{c['kind']}` {c['task']}: {c['evidence']}")
    else:
        lines.append("Nothing stands out.")
    lines.append("")

    lines += ["## Tasks", "", "| Task | Type | Status | Duration | Attempts |", "|---|---|---|---|---|"]
    for t in report["tasks"]:
        d = f"{t['duration_s']:.1f} s" if t.get("duration_s") is not None else ""
        lines.append(f"| {t['name']} | {t.get('type') or ''} | {t['status']} | {d} | {t['attempts']} |")
    if report.get("tasks_omitted"):
        lines.append(f"| ... {report['tasks_omitted']} more | | | | |")

    files = report.get("files") or []
    if files:
        lines += ["", "## Files", "", "| Task | File | Type | Size | SHA-256 |", "|---|---|---|---|---|"]
        for f in files:
            lines.append(f"| {f['task']} | {f['name']} | {f.get('mime') or ''} | {f.get('size') or 0} B "
                         f"| `{(f.get('sha256') or 'not stored')[:23]}` |")

    head = report["describes"]
    lines += ["", "## History", "",
              f"{history['versions']} version(s), head `{head.get('head')}` - "
              + ("verified" if history["verified"] else "**NOT verified**: " + "; ".join(history["problems"]))
              + (f"; backup: {history['backup']}" if history.get("backup") else ""), ""]
    ev = report.get("evidence") or {}
    if ev.get("seal"):
        lines += [f"Evidence: sealed (v{ev['version']}, `{ev['seal'][:23]}`, {ev.get('sealed_at', '')[:19]}"
                  + (", retrospectively" if ev.get("retrospective") else "") + f") - {ev['state']}"
                  + (f", checked {ev['checked_at'][:19]}" if ev.get("checked_at") else ""), ""]
    elif ev:
        lines += [f"Evidence: {ev['state']}", ""]
    if report["lineage"]["replays"]:
        lines += ["Replays: " + ", ".join(f"`{r}`" for r in report["lineage"]["replays"]), ""]

    definition = report["definition"]
    if definition.get("as_submitted"):
        lines += ["## Definition", "", f"`{definition.get('address')}`", "", "<details><summary>as submitted</summary>",
                  "", _md_value(definition["as_submitted"]), "", "</details>", ""]
    return "\n".join(lines)
