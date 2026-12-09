"""
Comparing two runs (docs/decisions/diff.md).

Two runs - live or archived - are read as manifests and compared task by
task: per task independent observations (definition, input fingerprint,
output, read files, written files, status), a classification derived from
them, the root divergences, and an outcome for a chosen scope. Observes and
classifies; does not evaluate, does not cache.

Values are compared by SHA-256 (a blob reference by its digest - large values
are not read); the values of one task are read only on request
(`task_values`).
"""

import difflib
import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from . import replay, run_checks, run_graph, run_result
from .blobs import is_ref
from .sharding import default_sharding
from .statuses import TASK_FINAL, workflow_finished

FORMAT = "gleitzeit-diff/1"

SCOPES = ("result", "checks", "outputs", "all")
TASK_ASPECTS = {"outputs": ("output", "status", "output_files"),
                "all": ("definition", "input", "input_files", "output", "status", "output_files")}
ASPECTS = TASK_ASPECTS["all"]
CLASSIFICATIONS = ("only_in_a", "only_in_b", "not_expanded", "local_modification", "external_input_change", "propagated",
                   "unexplained", "status_only", "files_only", "incomplete", "same")
EXIT = {"same": 0, "different": 1, "inconclusive": 2}

NOTE = ("Equal input fingerprints mean equal recorded inputs (the parameters as the handler received them, the "
        "files read) - not seen: package versions, environment variables, a model's version at its provider, "
        "external sources, sampling.")


# --------------------------------------------------------------------------- hashing

def canonical(value: Any) -> bytes:
    """Canonical JSON: sorted keys, no spaces - the same value, the same bytes."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def digest(value: Any) -> str:
    """A value's SHA-256 - a blob reference's digest as it is (not read)."""
    if is_ref(value):
        return value["$blob"]
    return "sha256:" + hashlib.sha256(canonical(value)).hexdigest()


# --------------------------------------------------------------------------- reading a run

async def _marker(redis, workflow_id: str) -> Tuple:
    """What changes whenever the run does: status, counters, history head, last event."""
    from . import commits
    state = default_sharding.get_workflow_key("state", workflow_id).encode()
    fields = await redis.hmget(state, [b"status", b"completed_tasks", b"failed_tasks", b"total_tasks"])
    head = await redis.llen(commits.commits_key(workflow_id))
    last = await redis.xrevrange(f"{{shard:{default_sharding.get_shard(workflow_id)}}}:events:{workflow_id}".encode(),
                                 count=1)
    return tuple(fields) + (head, last[0][0] if last else None)


def _identity(manifest: Dict[str, Any], source: str, consistent: bool) -> Dict[str, Any]:
    chain = (manifest.get("graph") or {}).get("commits") or []
    return {"workflow_id": manifest["workflow_id"], "status": manifest.get("status") or
            (manifest.get("state") or {}).get("status"), "source": source,
            "head": chain[-1] if chain else None, "version": len(chain) - 1 if chain else None,
            "consistent": consistent}


async def snapshot(redis, workflow_id: str, tries: int = 3) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """(manifest, identity) of a run - from Redis, else from the archive. A run
    that changes while it is read is read again; still changing after `tries`:
    identity["consistent"] is False. LookupError if the run is unknown."""
    from .archive import archived_run, build_manifest
    state = default_sharding.get_workflow_key("state", workflow_id).encode()
    manifest = None
    for _ in range(tries):
        if not await redis.exists(state):
            manifest = await archived_run(workflow_id)
            if manifest is None:
                raise LookupError(f"Workflow {workflow_id} not found")
            return manifest, _identity(manifest, "archive", True)
        before = await _marker(redis, workflow_id)
        manifest = await build_manifest(redis, workflow_id, events=False)
        if manifest.get("state") and await _marker(redis, workflow_id) == before:
            return manifest, _identity(manifest, "redis", True)
    if not (manifest or {}).get("state"):                 # archived while being read
        manifest = await archived_run(workflow_id)
        if manifest is None:
            raise LookupError(f"Workflow {workflow_id} not found")
        return manifest, _identity(manifest, "archive", True)
    return manifest, _identity(manifest, "redis", False)


def _value_state(state: Dict[str, Any], final: bool) -> Dict[str, Any]:
    """A task's output: present (with digest), null, missing (finished without
    one - failed, skipped) or pending."""
    if "result" in state:
        value = state["result"]
        if value is None:
            return {"state": "null", "digest": digest(None)}
        return {"state": "present", "digest": digest(value)}
    return {"state": "missing"} if final else {"state": "pending"}


def _json_list(raw: Any) -> List[Any]:
    try:
        value = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        return []
    return value if isinstance(value, list) else []


async def _tasks(manifest: Dict[str, Any], blobs=None) -> Dict[str, Dict[str, Any]]:
    """The run's tasks at its head, by key, with what the diff compares.
    `blobs`: the live Redis for a run still there (its large values)."""
    from .archive import ManifestRedis
    from .files import records_of
    from . import fingerprint
    wf = manifest["workflow_id"]
    reader = ManifestRedis(manifest, blobs=blobs)              # read only, live and archived alike
    graph = await run_graph.load(reader, wf)
    nodes = list(graph.tasks) if graph else list((manifest.get("definition") or {}).get("tasks") or [])
    key_of = {t["id"]: t.get("key") or t["id"] for t in nodes}
    states = {e["task_id"]: e.get("state") or {} for e in manifest.get("tasks") or []}
    out: Dict[str, Dict[str, Any]] = {}
    for node in nodes:
        state = states.get(node["id"]) or {}
        status = state.get("status") or "pending"
        final = status in TASK_FINAL
        shape = replay._shape(node, key_of)
        written = sorted([r.get("name"), r.get("sha256")] for r in records_of(state))
        read = sorted([r.get("task"), r.get("name"), r.get("sha256")] for r in _json_list(state.get("input_files")))
        out[key_of[node["id"]]] = {
            "task_id": node["id"],
            "shape": shape,
            "signature": digest(shape),
            "dependencies": sorted(key_of.get(d, d) for d in node.get("dependencies", [])),
            "container": key_of.get(node.get("template")) if node.get("template") else None,   # its map / loop
            "status": status, "final": final, "error": state.get("error") or None,
            "output": _value_state(state, final),
            "output_files": written if final else None,
            "input_files": read if final else None,
            "reused_from": state.get("reused_from") or None,
            # the recorded input (core/fingerprint.py - the replay's reuse uses the same)
            "fingerprint": await fingerprint.recorded(reader, wf, node, state) if final else None,
        }
    return out


async def _run_level(manifest: Dict[str, Any], reader, archive) -> Dict[str, Any]:
    """The run's status, result (digest) and checks."""
    from .report import _value_loader
    state = manifest.get("state") or {}
    status = manifest.get("status") or state.get("status")
    definition = manifest.get("definition") or {}
    result: Dict[str, Any]
    if not definition.get("tasks"):
        result = {"state": "unavailable"}
    else:
        by_name = {e["key"]: e.get("state") or {} for e in manifest.get("tasks") or []}
        spec = run_result.spec_of(definition)
        try:
            value = await run_result.evaluate(spec["spec"], by_name, _value_loader(reader, archive))
        except Exception:
            value = {"available": False}
        if value.get("available"):
            result = {"state": "present", "digest": digest(value.get("value"))}
        else:
            result = {"state": "pending" if not workflow_finished(status) else "missing"}
    checks = run_checks.stored(state)
    if checks is None and workflow_finished(status):
        # not kept yet (it is written just after the run finishes) or a run from
        # before checks: computed from the same records - never "differs" from
        # a summary that is merely missing
        from .report import build_report
        try:
            checks = (await build_report(manifest, reader=reader, archive=archive))["outcome"]["checks"]
        except Exception:
            checks = None
    return {"status": status, "finished": workflow_finished(status), "result": result, "checks": checks}


# --------------------------------------------------------------------------- comparing

def _differs(a: Any, b: Any) -> Optional[bool]:
    if a is None or b is None:
        return None
    return a != b


def _output_differs(a: Dict[str, Any], b: Dict[str, Any]) -> Optional[bool]:
    if "pending" in (a["state"], b["state"]):
        return None
    return (a["state"], a.get("digest")) != (b["state"], b.get("digest"))


def _definition_changes(a: Dict[str, Any], b: Dict[str, Any]) -> List[str]:
    """Which parts of the definition differ, as paths (`params.prompt`, `depends_on`)."""
    out = []
    for field in sorted(set(a) | set(b)):
        x, y = a.get(field), b.get(field)
        if x == y:
            continue
        if isinstance(x, dict) and isinstance(y, dict):
            out += [f"{field}.{k}" for k in sorted(set(x) | set(y)) if x.get(k) != y.get(k)]
        else:
            out.append(field)
    return out


def _natural(key: str) -> List[Any]:
    """fetch[2] before fetch[10]."""
    return [(0, int(p)) if p.isdigit() else (1, p) for p in re.split(r"(\d+)", key)]


def ignore_matcher(patterns: List[str]):
    """Glob on task keys: `*` and `?` are wildcards, everything else literal -
    `fetch[*]` is every item of fetch, not a character class."""
    compiled = [re.compile("".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in p) + r"\Z")
                for p in patterns or ()]
    return lambda key: any(rx.match(key) for rx in compiled)


def compare_tasks(a: Dict[str, Dict[str, Any]], b: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Per key: observations, classification, changed upstream, root."""
    entries: Dict[str, Dict[str, Any]] = {}
    for key in set(a) | set(b):
        x, y = a.get(key), b.get(key)
        if x is None or y is None:
            entries[key] = {"key": key, "in": "a" if y is None else "b",
                            "classification": "only_in_a" if y is None else "only_in_b",
                            "changes": {aspect: True for aspect in ASPECTS},
                            "status": {"a": x and x["status"], "b": y and y["status"]}}
            continue
        changes = {
            "definition": x["signature"] != y["signature"],
            "input": _differs(x["fingerprint"], y["fingerprint"]),
            "input_files": _differs(x["input_files"], y["input_files"]),
            "output": _output_differs(x["output"], y["output"]),
            "status": _differs((x["status"], x["error"]) if x["final"] else None,
                               (y["status"], y["error"]) if y["final"] else None),
            "output_files": _differs(x["output_files"], y["output_files"]),
        }
        entry = {"key": key, "in": "both", "changes": changes,
                 "status": {"a": x["status"], "b": y["status"]}}
        if changes["definition"]:
            entry["definition_changes"] = _definition_changes(x["shape"], y["shape"])
        reused = {side: t["reused_from"] for side, t in (("a", x), ("b", y)) if t["reused_from"]}
        if reused:
            entry["reused_from"] = reused
        entries[key] = entry

    for key, entry in entries.items():                     # an instance of a map / loop reused whole
        if entry["in"] == "both":
            continue
        has, lacks = (a, b) if entry["in"] == "a" else (b, a)
        container = has[key]["container"]
        while container:
            other, mine = lacks.get(container), has.get(container)
            if other is not None and mine is not None and other["reused_from"] and \
                    not _output_differs(other["output"], mine["output"]):
                entry.update(classification="not_expanded", container=container,
                             changes={aspect: False for aspect in ASPECTS})
                break
            container = mine["container"] if mine else None

    for key, entry in entries.items():                     # upstream: the dependencies' outputs (both runs)
        deps = set((a.get(key) or {}).get("dependencies", [])) | set((b.get(key) or {}).get("dependencies", []))
        changed = sorted((d for d in deps if d in entries and entries[d].get("classification") != "not_expanded" and (
            entries[d]["in"] != "both" or entries[d]["changes"]["output"])), key=_natural)
        entry["changed_upstream"] = changed
        unknown_upstream = any(d in entries and entries[d]["in"] == "both" and entries[d]["changes"]["output"] is None
                               for d in deps)
        if entry["in"] == "both":
            entry["classification"] = _classify(entry["changes"], changed)
        differs = (entry["in"] != "both" and entry["classification"] != "not_expanded") or \
            any(v for v in entry["changes"].values())
        entry["differs"] = bool(differs)
        entry["root"] = bool(differs) and not changed and not unknown_upstream and \
            entry["classification"] != "incomplete"
    return entries


def _classify(c: Dict[str, Optional[bool]], changed_upstream: List[str]) -> str:
    """The primary classification (design section 3). `propagated`: its
    recorded input changed (a dependency's result as the task reads it) - an
    upstream change in a field it does not read leaves its input the same."""
    if c["definition"]:
        return "local_modification"
    if c["input"]:
        return "external_input_change" if c["input_files"] and not changed_upstream else "propagated"
    if any(c[k] is None for k in ("input", "output", "status", "output_files")):
        return "incomplete"
    if c["output"]:
        return "unexplained"
    if c["status"]:
        return "status_only"
    if c["output_files"]:
        return "files_only"
    return "same"


def _run_comparison(ra: Dict[str, Any], rb: Dict[str, Any]) -> Dict[str, Any]:
    def side(x, y, pending_if_unfinished=True):
        unknown = (pending_if_unfinished and not (ra["finished"] and rb["finished"])) or x is None or y is None
        return {"a": x, "b": y, "differs": None if unknown else x != y}
    result_unknown = "pending" in (ra["result"]["state"], rb["result"]["state"])
    return {
        "status": side(ra["status"], rb["status"]),
        "result": {"a": ra["result"], "b": rb["result"],
                   "differs": None if result_unknown else (ra["result"] != rb["result"])},
        # the checks' outcome: problems and warnings - info notes (e.g. "a replay") are shown, not compared
        "checks": {**side(_outcome(ra["checks"]), _outcome(rb["checks"])),
                   "a_all": ra["checks"], "b_all": rb["checks"]},
    }


def _outcome(checks: Optional[Dict[str, int]]) -> Optional[Dict[str, int]]:
    return {k: (checks or {}).get(k, 0) for k in ("problem", "warning")} if checks is not None else None


def diff_manifests(ma: Dict[str, Any], mb: Dict[str, Any], ta: Dict[str, Dict[str, Any]],
                   tb: Dict[str, Dict[str, Any]], run_a: Dict[str, Any], run_b: Dict[str, Any],
                   ida: Dict[str, Any], idb: Dict[str, Any], scope: str = "outputs",
                   ignore: Optional[List[str]] = None, only_changed: bool = True) -> Dict[str, Any]:
    """The comparison (pure: the same inputs give the same result)."""
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {', '.join(SCOPES)}")
    ignored = ignore_matcher(ignore or [])
    entries = compare_tasks(ta, tb)
    run = _run_comparison(run_a, run_b)

    counted, unknown, ignored_keys = [], [], []
    aspects = TASK_ASPECTS.get(scope, ())
    for key, e in entries.items():
        relevant = e["differs"] if e["in"] != "both" else any(e["changes"][x] for x in aspects)
        uncertain = e["in"] == "both" and any(e["changes"][x] is None for x in aspects)
        if not aspects or not (relevant or uncertain):
            continue
        if ignored(key):
            ignored_keys.append(key)
        elif relevant:
            counted.append(key)
        else:
            unknown.append(key)
    if scope == "result":
        run_aspects = ("status", "result")
    elif scope == "checks":
        run_aspects = ("checks",)
    else:
        run_aspects = ()
    run_differs = [x for x in run_aspects if run[x]["differs"]]
    run_unknown = [x for x in run_aspects if run[x]["differs"] is None]

    consistent = ida["consistent"] and idb["consistent"]
    complete = consistent and all(e["classification"] != "incomplete" for e in entries.values()) and \
        all(run[x]["differs"] is not None for x in ("status", "result", "checks"))
    if not consistent or unknown or run_unknown:
        outcome = "inconclusive"
    elif counted or run_differs:
        outcome = "different"
    else:
        outcome = "same"

    counts = {c: 0 for c in CLASSIFICATIONS}
    for e in entries.values():
        counts[e["classification"]] += 1
    order = sorted(entries, key=_natural)
    shown = [entries[k] for k in order if not only_changed or entries[k]["differs"]
             or entries[k]["classification"] == "incomplete"]
    return {
        "format": FORMAT,
        "a": ida, "b": idb,
        "scope": scope, "ignore": list(ignore or []),
        "comparison_complete": complete,
        "outcome": outcome, "exit_code": EXIT[outcome],
        "run": run,
        "summary": {"tasks": len(entries), "counts": {c: n for c, n in counts.items() if n},
                    "reused": sum(1 for e in entries.values() if e.get("reused_from")),
                    "differing_in_scope": sorted(counted, key=_natural),
                    "unknown_in_scope": sorted(unknown, key=_natural),
                    "ignored": sorted(ignored_keys, key=_natural),
                    "run_differs": run_differs},
        "roots": [k for k in order if entries[k]["root"]],
        "tasks": shown,
        "note": NOTE,
    }


async def diff_runs(redis, a: str, b: str, scope: str = "outputs", ignore: Optional[List[str]] = None,
                    only_changed: bool = True) -> Dict[str, Any]:
    """Compare run `a` with run `b` (each in Redis or the archive)."""
    from .archive import ManifestRedis, get_archive
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {', '.join(SCOPES)}")
    archive = get_archive()
    sides = []
    for wf in (a, b):
        manifest, identity = await snapshot(redis, wf)
        live = redis if identity["source"] == "redis" else None
        reader = ManifestRedis(manifest, blobs=live)
        sides.append((manifest, identity, await _tasks(manifest, blobs=live), await _run_level(manifest, reader, archive)))
    (ma, ida, ta, ra), (mb, idb, tb, rb) = sides
    return diff_manifests(ma, mb, ta, tb, ra, rb, ida, idb, scope, ignore, only_changed)


# --------------------------------------------------------------------------- one task's values

VALUE_LIMIT = 20_000          # characters of each value / of the text diff shown


def _cut(text: str) -> Tuple[str, bool]:
    return (text, False) if len(text) <= VALUE_LIMIT else (text[:VALUE_LIMIT], True)


def json_paths(a: Any, b: Any, path: str = "$", out: Optional[List[Dict[str, Any]]] = None,
               limit: int = 500) -> List[Dict[str, Any]]:
    """Structural differences: [{"path", "change": added|removed|changed, "a", "b"}]."""
    out = [] if out is None else out
    if len(out) >= limit:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b), key=str):
            p = f"{path}.{k}"
            if k not in a:
                out.append({"path": p, "change": "added", "b": b[k]})
            elif k not in b:
                out.append({"path": p, "change": "removed", "a": a[k]})
            else:
                json_paths(a[k], b[k], p, out, limit)
    elif isinstance(a, list) and isinstance(b, list):
        for i in range(max(len(a), len(b))):
            p = f"{path}[{i}]"
            if i >= len(a):
                out.append({"path": p, "change": "added", "b": b[i]})
            elif i >= len(b):
                out.append({"path": p, "change": "removed", "a": a[i]})
            else:
                json_paths(a[i], b[i], p, out, limit)
    elif a != b:
        out.append({"path": path, "change": "changed", "a": a, "b": b})
    return out


def text_diff(a: str, b: str, label_a: str = "a", label_b: str = "b") -> Dict[str, Any]:
    lines = list(difflib.unified_diff(a.splitlines(), b.splitlines(), label_a, label_b, lineterm=""))
    text, cut = _cut("\n".join(lines))
    return {"kind": "text", "diff": text, "truncated": cut}


async def task_values(redis, a: str, b: str, key: str) -> Dict[str, Any]:
    """The values of task `key` in both runs and how they differ (design
    section 5): JSON -> paths, text -> a line diff; the files' names and
    digests. LookupError if the task is in neither run."""
    from .archive import ManifestRedis, get_archive
    from .report import _value_loader
    archive = get_archive()
    out: Dict[str, Any] = {"key": key}
    values = {}
    for side, wf in (("a", a), ("b", b)):
        manifest, identity = await snapshot(redis, wf)
        live = redis if identity["source"] == "redis" else None
        reader = ManifestRedis(manifest, blobs=live)
        tasks = await _tasks(manifest, blobs=live)
        info = tasks.get(key)
        if info is None:
            out[side] = {"state": "absent"}
            continue
        entry = next((e for e in manifest.get("tasks") or [] if e["task_id"] == info["task_id"]), {})
        state = entry.get("state") or {}
        side_out = {"status": info["status"], "output": info["output"], "error": info["error"],
                    "output_files": info["output_files"], "input_files": info["input_files"]}
        if "result" in state:
            try:
                values[side] = await _value_loader(reader, archive)(state["result"])
            except Exception as e:
                side_out["output"] = {"state": "unavailable", "reason": str(e)}
        out[side] = side_out
    if "a" not in values and "b" not in values and out["a"].get("state") == out["b"].get("state") == "absent":
        raise LookupError(f"No task {key!r} in either run")
    va, vb = values.get("a"), values.get("b")
    if isinstance(va, str) and isinstance(vb, str):
        out["diff"] = text_diff(va, vb, a, b)
    elif "a" in values and "b" in values:
        paths = json_paths(va, vb)
        out["diff"] = {"kind": "json", "paths": paths, "truncated": len(paths) >= 500}
    for side, v in values.items():
        text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, indent=2, default=str)
        shown, cut = _cut(text)
        out[side]["value"] = shown
        out[side]["value_truncated"] = cut
    return out


# --------------------------------------------------------------------------- in a replay's report

async def against_original(redis, workflow_id: str, original: str) -> Dict[str, Any]:
    """A replay's comparison with its original, short - for its report (design
    section 7): outcome, root divergences, counts. {"available": False,
    "reason"} when it cannot be compared (the original deleted, ...)."""
    try:
        d = await diff_runs(redis, original, workflow_id)
    except Exception as e:
        return {"original": original, "available": False, "reason": str(e)}
    tasks = {t["key"]: t for t in d["tasks"]}
    return {"original": original, "available": True, "outcome": d["outcome"], "scope": d["scope"],
            "comparison_complete": d["comparison_complete"],
            "roots": [{"key": k, "classification": tasks[k]["classification"],
                       **({"definition_changes": tasks[k]["definition_changes"]}
                          if tasks[k].get("definition_changes") else {})} for k in d["roots"] if k in tasks],
            "counts": d["summary"]["counts"], "reused": d["summary"]["reused"],
            "result_differs": d["run"]["result"]["differs"]}
