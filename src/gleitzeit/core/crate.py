"""
A run as a Workflow Run RO-Crate - the Provenance Run Crate profile 0.6
(https://w3id.org/ro/wfrun/provenance/0.6, on RO-Crate 1.3) - for research
repositories (docs/design/export.md). A zip: ro-crate-metadata.json, the PROV
document (core/export.py, same profile and key), the report and the
workflow definition - and, with the `full` profile, the results and files;
with `redacted`, those under the rules (core/redaction.py).

Mapping: the definition is the ComputationalWorkflow (its tasks HowToSteps,
the handlers the tools); every attempt a CreateAction (instrument: its
handler), every task's execution a ControlAction (instrument: its step),
the run an OrganizeAction of Gleitzeit with the workflow's CreateAction as
its result. Under `metadata` names are pseudonyms and no value, text or
file content is in the crate - the definition file holds the structure only.
"""

import io
import json
import zipfile
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from . import export

_NONE = object()                                  # "no value" - a result's value may be None

PROFILES = {   # declared in conformsTo - each is checked by roc-validator in the tests
    "provenance": ("https://w3id.org/ro/wfrun/provenance/0.6", "Provenance Run Crate", "0.6"),
    "workflow": ("https://w3id.org/ro/wfrun/workflow/0.6", "Workflow Run Crate", "0.6"),
    "process": ("https://w3id.org/ro/wfrun/process/0.6", "Process Run Crate", "0.6"),
    "wfro": ("https://w3id.org/workflowhub/workflow-ro-crate/1.1", "Workflow RO-Crate", "1.1"),
}
CONTEXT = ["https://w3id.org/ro/crate/1.3/context", "https://w3id.org/ro/terms/workflow-run/context"]
_FIXED = (1980, 1, 1, 0, 0, 0)          # zip entry times: the same run, the same bytes
CAVEAT = ("Reconstructed from Gleitzeit's records. Not seen by them: package versions, environment "
          "variables, a model's version at its provider, inputs a task fetched on its own.")


def _ref(i: str) -> Dict[str, str]:
    return {"@id": i}


def _one(refs: List[Dict[str, str]]):
    """RO-Crate 1.3: a single value rather than a list of one."""
    return refs[0] if len(refs) == 1 else refs


def _iso(t: Optional[str]) -> Optional[str]:
    """Gleitzeit's times are UTC without a zone - with it (ISO 8601)."""
    if not t:
        return None
    t = t.split(".")[0] if "." in t[19:20] else t                # whole seconds
    return t if (t.endswith("Z") or "+" in t[10:]) else t + "+00:00"


def _status(s: Optional[str]) -> Optional[str]:
    """A run's or an attempt's status as schema.org's action status."""
    from .statuses import WORKFLOW_FINAL, WORKFLOW_SUCCEEDED
    if s in WORKFLOW_SUCCEEDED:
        return "http://schema.org/CompletedActionStatus"
    if s in WORKFLOW_FINAL or s in ("interrupted", "invalid_json"):     # attempts that did not complete
        return "http://schema.org/FailedActionStatus"
    return None


def _reduced_report(report: Dict[str, Any], names) -> Dict[str, Any]:
    """The report under the `metadata` profile: the structure, no texts."""
    run = report.get("run") or {}
    return {"profile": "metadata",
            "run": {k: run.get(k) for k in ("status", "submitted_at", "started_at", "finished_at", "duration_s")},
            "outcome": {k: v for k, v in (report.get("outcome") or {}).items() if k != "errors"},
            "tasks": [{"name": names.task(t["name"]), "type": t.get("type"), "status": t.get("status"),
                       "duration_s": t.get("duration_s"), "attempts": t.get("attempts")}
                      for t in report.get("tasks") or []],
            "evidence": {k: (report.get("evidence") or {}).get(k)
                         for k in ("version", "seal_pseudonym", "sealed_at")}}


def _pseudonymous_report(report: Dict[str, Any], names) -> Dict[str, Any]:
    """The report outside `full`: the seal keyed and named as such (X5), every
    run id (the run, its original, its replays, where results came from)
    pseudonymised (X6)."""
    evidence_part = dict(report.get("evidence") or {})
    if evidence_part.get("seal"):
        evidence_part["seal_pseudonym"] = names.evidence("seal", evidence_part.pop("seal"))
    return names.scrub({**report, "evidence": evidence_part})


def _report_md(r: Dict[str, Any]) -> str:
    lines = [f"# Run report (profile {r['profile']})", "", f"Status: **{r['run'].get('status')}**", "",
             "| Task | Type | Status | Attempts |", "|---|---|---|---|"]
    lines += [f"| {t['name']} | {t.get('type') or ''} | {t.get('status')} | {t.get('attempts') or ''} |"
              for t in r["tasks"]]
    ev = r.get("evidence") or {}
    if ev.get("seal_pseudonym"):
        lines += ["", f"Evidence: sealed v{ev.get('version')}; the seal keyed with the "
                      f"export key `{ev['seal_pseudonym']}` (corresponds to the seal for whoever holds both; "
                      f"no evidence root to verify against)"]
    return "\n".join(lines) + "\n"


NO_LICENSE = "Not specified - the depositor sets the terms of this crate and the run's data"


async def crate_bytes(redis, workflow_id: str, profile: str = "metadata", key: Optional[bytes] = None,
                      published: Optional[str] = None, license: Optional[str] = None, rules=None) -> bytes:
    """The run's crate as a zip. `published`: the export date (default now) -
    the only field that differs between two exports of one run with one key.
    `license`: a URL (e.g. https://spdx.org/licenses/CC-BY-4.0) or a text -
    RO-Crate needs one; Gleitzeit does not choose it for your data."""
    import secrets
    from .archive import ManifestRedis, get_archive
    from .diff import snapshot
    from .report import build_report, markdown
    from .redaction import Redactor
    key = key or secrets.token_bytes(32)
    doc = await export.export_run(redis, workflow_id, profile, key, rules)   # checks profile and rules
    red = Redactor(rules) if rules is not None else None
    names = export._Names(profile, key, red)
    full = profile in ("full", "redacted")

    def txt(s):                                   # a text as exported
        return names._r(s)

    def val(v):                                   # a value as exported
        return red.value(v)[0] if red else v
    manifest, identity = await snapshot(redis, workflow_id)
    live = redis if identity["source"] == "redis" else None
    names.know_runs(export.run_ids_of(manifest))
    rid = names.run(workflow_id)                  # keyed outside `full` (audit 0.5.6, X6)
    # a value is redacted as a whole, from its own root - as in provenance.json: a path
    # rule (`report.findings`) means a path in the value, not in the report around
    # it; and before a large result is cut to a preview (audit 0.5.6, X2, X3)
    report = await build_report(manifest, reader=live or ManifestRedis(manifest), archive=get_archive(),
                                value_filter=val)
    if red:                    # digests of what the export does not show in the clear: keyed (names.hidden)
        from . import files as run_files
        for f in report.get("files") or []:
            if f.get("sha256"):
                _, how = red.file(f.get("name") or "", await run_files.read(f["sha256"]), f["sha256"])
                if how != "kept":
                    f["sha256"] = names.hidden(f["sha256"])
        if (report.get("describes") or {}).get("head"):
            report["describes"]["head"] = names.hidden(report["describes"]["head"])
        # the definition's address is a plain SHA-256 of the definition as
        # submitted - next to it redacted, it would give a redacted field away
        # to whoever tries candidates (audit 0.5.6, X1)
        definition_part = report.get("definition") or {}
        if definition_part.get("address"):
            definition_part["address"] = names.hidden(definition_part["address"])
        submitted = definition_part.pop("as_submitted", None)
        result_value = report["result"].pop("value") if "value" in (report.get("result") or {}) else _NONE
        report = val(report)                      # the rest: name rules and patterns
        if submitted is not None and isinstance(report.get("definition"), dict):
            report["definition"]["as_submitted"] = val(submitted)     # from its own root, as workflow.json
        if result_value is not _NONE and isinstance(report.get("result"), dict):
            report["result"]["value"] = result_value                  # filtered in build_report
    # what the seal is, not when it was last checked: the state and time of the
    # latest verification changed the crate between two exports of one settled
    # run (adversarial audit V05) - verify the run to know its state now
    report["evidence"] = {k: v for k, v in (report.get("evidence") or {}).items()
                          if k in ("version", "seal", "sealed_at", "retrospective")}
    if names.pseudonymous:
        report = _pseudonymous_report(report, names)
    state = manifest.get("state") or {}
    definition = manifest.get("definition") or {}
    tasks = definition.get("tasks") or []
    entries = {e["task_id"]: e for e in manifest.get("tasks") or []}
    files: Dict[str, bytes] = {}
    graph: List[Dict[str, Any]] = []
    published = published or datetime.now(timezone.utc).isoformat(timespec="seconds")
    home = "https://github.com/leifmarkthaler/gleitzeit"

    # the files of the crate
    files["provenance.json"] = export.dumps(doc)
    if full:
        files["workflow.json"] = json.dumps(names.scrub(val(definition)), indent=1, sort_keys=True, ensure_ascii=False, default=str).encode()
        files["report.json"] = json.dumps(report, indent=1, sort_keys=True, ensure_ascii=False, default=str).encode()
        files["report.md"] = markdown(report).encode()
    else:
        files["workflow.json"] = json.dumps({"profile": "metadata", "note": "the definition's content is withheld",
                                             "tasks": [{"id": t["id"], "name": names.task(t.get("key") or t["id"]),
                                                        "protocol": t.get("protocol"),
                                                        "depends_on": t.get("dependencies") or []} for t in tasks]},
                                            indent=1, sort_keys=True).encode()
        reduced = _reduced_report(report, names)
        files["report.json"] = json.dumps(reduced, indent=1, sort_keys=True, default=str).encode()
        files["report.md"] = _report_md(reduced).encode()

    # the workflow, its steps, the tools (one per handler)
    protocols = sorted({t.get("protocol") or "unknown" for t in tasks})
    tool_id = {p: f"urn:gleitzeit:handler:{export._local(p)}" for p in protocols}
    order = {t["id"]: i for i, t in enumerate(tasks)}
    steps = [f"#step-{t['id']}" for t in tasks]
    graph.append({"@id": "workflow.json", "url": home, "contentSize": str(len(files["workflow.json"])), "@type": ["File", "SoftwareSourceCode", "ComputationalWorkflow", "HowTo"],
                  "name": names.other("run", manifest.get("name") or state.get("name")) or rid,
                  "encodingFormat": "application/json",
                  "programmingLanguage": _ref("#gleitzeit-workflow"), "version": str(len(
                      (manifest.get("graph") or {}).get("commits") or []) - 1 if (manifest.get("graph") or {}).get("commits") else 0),
                  "description": "The workflow as submitted" + ("" if full else " - its structure; the content is withheld"),
                  "conformsTo": _ref("https://bioschemas.org/profiles/ComputationalWorkflow/1.0-RELEASE"),
                  "hasPart": _one([_ref(tool_id[p]) for p in protocols]), "step": _one([_ref(s) for s in steps])})
    graph.append({"@id": "https://bioschemas.org/profiles/ComputationalWorkflow/1.0-RELEASE", "@type": "CreativeWork",
                  "name": "Bioschemas ComputationalWorkflow profile", "version": "1.0-RELEASE"})
    from .. import __version__
    graph.append({"@id": "#gleitzeit-workflow", "@type": "ComputerLanguage", "name": "Gleitzeit workflow definition",
                  "url": home, "version": __version__})
    for p in protocols:
        graph.append({"@id": tool_id[p], "@type": "SoftwareApplication", "name": f"Gleitzeit handler {p}",
                      "url": home, "version": __version__})
    for t in tasks:
        graph.append({"@id": f"#step-{t['id']}", "@type": "HowToStep", "position": order[t["id"]],
                      "name": names.task(t.get("key") or t["id"]),
                      "workExample": _ref(tool_id[t.get("protocol") or "unknown"])})

    # the engine and the runs
    graph.append({"@id": "urn:gleitzeit:engine", "@type": "SoftwareApplication", "name": f"Gleitzeit {__version__}",
                  "version": __version__, "url": home})
    run_end = state.get("completed_at") or state.get("failed_at") or state.get("cancelled_at")
    run_action = {"@id": "#run", "@type": "CreateAction", "name": f"Run {rid}",
                  "description": f"The run of the workflow - status {state.get('status')}",
                  "instrument": _ref("workflow.json"), "startTime": _iso(state.get("started_at")),
                  "endTime": _iso(run_end), "actionStatus": _status(state.get("status"))}
    if state.get("replay_of"):
        run_action["isBasedOn"] = _ref(f"urn:gleitzeit:run:{names.run(state['replay_of'])}")
    outcome = report.get("result") or {}
    if outcome.get("available") and "value" in outcome:      # the run's result (result:)
        from . import evidence as _ev
        run_action["result"] = _ref("#run-result")
        run_value = (json.dumps(val(outcome["value"]), ensure_ascii=False, sort_keys=True, default=str) if full
                     else names.digest(_ev.value_digest(outcome["value"])))
        run_result_entity = {"@id": "#run-result", "@type": "PropertyValue", "name": "the run's result",
                             "value": run_value}
    else:
        run_result_entity = None
    controls, attempt_actions, data = [], [], []
    file_entities: Dict[Any, str] = {}            # (task, file name) -> its path in the crate (full)
    reads: List[Any] = []                         # (attempt action, task state): what it read, linked below
    for t in tasks:
        entry = entries.get(t["id"]) or {}
        st = entry.get("state") or {}
        acts = []
        for a in entry.get("attempts") or []:
            aid = f"#attempt-{t['id']}-{a.get('attempt')}"
            action = {"@id": aid, "@type": "CreateAction", "name": f"{names.task(t.get('key') or t['id'])} attempt {a.get('attempt')}",
                      "description": f"Attempt {a.get('attempt')} of a task - {a.get('status')}",
                      "instrument": _ref(tool_id[t.get("protocol") or "unknown"]),
                      "startTime": _iso(a.get("started_at")), "endTime": _iso(a.get("finished_at")),
                      "actionStatus": _status(a.get("status"))}
            if a.get("status") == "failed" and a.get("error"):
                action["error"] = txt(a["error"]) if full else export._error_kind(a["error"])
            if a.get("status") == "completed" and full:            # the files it wrote, in the crate
                from . import files as run_files
                written = []
                for rec in sorted(run_files.records_of(st), key=lambda r: r.get("name") or ""):
                    content = await run_files.read(rec["sha256"]) if rec.get("sha256") else None
                    outcome = "kept"
                    if red:
                        content, outcome = red.file(rec["name"], content, rec["sha256"])
                    if content is None:
                        continue
                    import hashlib
                    name = txt(rec["name"])
                    path = f"files/{t['id']}/{name}"
                    files[path] = content
                    file_entities[(t.get("key") or t["id"], rec["name"])] = path
                    entity = {"@id": path, "@type": "File", "name": name, "contentSize": str(len(content)),
                              "encodingFormat": rec.get("mime") or "application/octet-stream",
                              "sha256": hashlib.sha256(content).hexdigest()}
                    if outcome == "redacted":     # not the recorded file - said so, with its recorded digest
                        entity["description"] = (f"Redacted for export (rules {names.evidence('rules', rules.digest)}); the recorded "
                                                 f"file, keyed: {names.hidden(rec['sha256'])}")
                    data.append(entity)
                    written.append(_ref(path))
                if written:
                    action["result"] = written
                reads.append((action, st))
            if a.get("status") == "completed" and "result" in st:
                rid = f"#result-{t['id']}"
                value = export._json(st.get("result"))
                from . import evidence
                pv = {"@id": rid, "@type": "PropertyValue", "name": "result",
                      "value": (json.dumps(val(value), ensure_ascii=False, sort_keys=True, default=str)
                                if full else names.digest(evidence.value_digest(value)))}
                data.append(pv)
                action["result"] = _one(([action["result"]] if isinstance(action.get("result"), dict)
                                         else action.get("result") or []) + [_ref(rid)])
            acts.append(action)
        attempt_actions += acts
        if acts:
            control = {"@id": f"#control-{t['id']}", "@type": "ControlAction",
                       "name": f"{names.task(t.get('key') or t['id'])} - {st.get('status')}",
                       "instrument": _ref(f"#step-{t['id']}"), "object": _one([_ref(x["@id"]) for x in acts]),
                       "actionStatus": _status(st.get("status"))}
            if st.get("status") == "failed" and st.get("error"):
                control["error"] = txt(st["error"]) if full else export._error_kind(st["error"])
            controls.append(control)
    for action, st in reads:                      # the files an attempt read: objects of its action
        objects = [_ref(file_entities[(r.get("task"), r.get("name"))])
                   for r in export._json(st.get("input_files")) or []
                   if (r.get("task"), r.get("name")) in file_entities]
        if objects:
            action["object"] = _one(objects)
    graph.append({"@id": "#organize", "@type": "OrganizeAction", "name": f"Gleitzeit ran {rid}",
                  "instrument": _ref("urn:gleitzeit:engine"), "object": _one([_ref(c["@id"]) for c in controls]),
                  "result": _ref("#run"), "startTime": _iso(state.get("started_at")), "endTime": _iso(run_end),
                  "actionStatus": _status(state.get("status"))})
    graph += [run_action] + controls + attempt_actions + data + ([run_result_entity] if run_result_entity else [])
    graph = [{k: v for k, v in e.items() if v is not None} for e in names.scrub(graph)]
    # the member names too: a file named after the run (`<id>_scan.txt`) kept the
    # id as its path in the zip and in hasPart (adversarial audit A06)
    files = {names.scrub(n): content for n, content in files.items()}

    # the documents and the root
    files["README.md"] = (f"# Gleitzeit run {rid}\n\nA Workflow Run RO-Crate (Provenance Run Crate 0.6) "
                          f"exported by Gleitzeit, profile `{profile}`.\n\n- `ro-crate-metadata.json` - this crate\n"
                          f"- `provenance.json` - the run as W3C PROV (PROV-JSON)\n- `report.md`, `report.json` - "
                          f"Gleitzeit's report\n- `workflow.json` - the workflow\n\n{CAVEAT}\n").encode()
    for name, fmt, about, title in (
            ("provenance.json", "application/json", "The run as W3C PROV (PROV-JSON)", "Provenance"),
            ("report.json", "application/json", "Gleitzeit's report of the run", "Report (JSON)"),
            ("report.md", "text/markdown", "Gleitzeit's report of the run", "Report")):
        graph.append({"@id": name, "@type": "File", "name": title, "encodingFormat": fmt, "description": about,
                      "about": _ref("#run"), "contentSize": str(len(files[name]))})
    graph.append({"@id": "README.md", "@type": "File", "name": "README", "encodingFormat": "text/markdown",
                  "description": "What is in this crate", "about": _ref("./"), "contentSize": str(len(files["README.md"]))})
    profile_entities = [{"@id": iri, "@type": ["CreativeWork", "Profile"], "name": n, "version": v}
                        for iri, n, v in PROFILES.values()]
    root = {"@id": "./", "@type": "Dataset",
            "name": f"Gleitzeit run {rid}",
            "description": f"A Gleitzeit run (profile {profile}). {CAVEAT}" + (
                f" Redacted under rules {names.evidence('rules', rules.digest)}: changed values and files carry their recorded "
                f"digests in provenance.json; withheld files are not in the crate." if rules else ""),
            "datePublished": published,
            # the depositor's decision about their data, not Gleitzeit's - said so unless given
            "license": _ref(license) if license and license.startswith("http") else (license or NO_LICENSE),
            "conformsTo": [_ref(iri) for iri, _, _ in PROFILES.values()],
            "mainEntity": _ref("workflow.json"),
            "hasPart": [_ref(n) for n in sorted(files)],
            "mentions": [_ref("#run"), _ref("#organize")] + [_ref(c["@id"]) for c in controls]
                        + [_ref(a["@id"]) for a in attempt_actions],
            "identifier": f"urn:gleitzeit:run:{rid}"}
    meta = {"@context": CONTEXT, "@graph": [
        {"@id": "ro-crate-metadata.json", "@type": "CreativeWork", "name": "RO-Crate metadata", "about": _ref("./"),
         "conformsTo": _ref("https://w3id.org/ro/crate/1.3")},
        root, *profile_entities,
        *graph]}
    files["ro-crate-metadata.json"] = json.dumps(meta, indent=1, sort_keys=True, ensure_ascii=False).encode()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=_FIXED)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, files[name])
    return buf.getvalue()
