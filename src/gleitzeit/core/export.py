"""
A run as W3C PROV (docs/design/export.md - built in steps): reconstructed
from the run's own records (its manifest and report), nothing new recorded.

`prov_graph(manifest, profile, key)` builds a neutral graph - entities,
activities, agents, relations; `to_prov_json(graph)` writes PROV-JSON (the W3C
member submission) without any dependency. Other formats (PROV-N, PROV-JSONLD,
PROV-O) through the optional `prov` package.

Identifiers:
- instances under `urn:gleitzeit:run:` - `<run>`, `<run>.task-<task id>.attempt-<n>`
  and its outputs `...attempt-<n>.result`, `...attempt-<n>.file-<n>`; by task id
  (a UUID), so no name of a task or file is ever part of an identifier;
- content under `urn:gleitzeit:value:` / `urn:gleitzeit:file:` - by SHA-256, or
  keyed (HMAC) in the `metadata` profile;
- Gleitzeit's terms under https://w3id.org/gleitzeit/ns# (`gz:`).

Profiles: `metadata` (default - structure, pseudonyms for names, keyed
digests, no values or texts), `full` (everything recorded) and `redacted`
(`full` under rules - core/redaction.py: a changed value or file keeps its
recorded digest, and a redaction activity generated what is exported). Content
identity is not provenance identity: a result is an entity of the attempt
that produced it and *specialises* its content; a replay's reused result is
the original's entity itself.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
from typing import Any, Dict, List, Optional, Tuple

from . import evidence, fingerprint
from .blobs import is_ref

GZ = "https://w3id.org/gleitzeit/ns#"
PREFIXES = {"gz": GZ, "run": "urn:gleitzeit:run:", "value": "urn:gleitzeit:value:",
            "file": "urn:gleitzeit:file:", "agent": "urn:gleitzeit:agent:",
            "xsd": "http://www.w3.org/2001/XMLSchema#"}
PROFILES = ("metadata", "full", "redacted")
VALUE_INLINE = 4096          # full profile: a value this small travels as gz:valueJson

_REF = re.compile(r"\$\{\s*([A-Za-z0-9_\-]+)")


class Graph:
    """Nodes by id, relations as (kind, attributes) - written sorted."""

    def __init__(self):
        self.entity: Dict[str, Dict[str, Any]] = {}
        self.activity: Dict[str, Dict[str, Any]] = {}
        self.agent: Dict[str, Dict[str, Any]] = {}
        self.relations: List[Tuple[str, Dict[str, Any]]] = []
        self.redaction: Optional[str] = None     # `redacted`: the redaction activity
        self.redactor = None

    def node(self, kind: str, ident: str, **attrs):
        table = getattr(self, kind)
        table.setdefault(ident, {}).update({k: v for k, v in attrs.items() if v is not None})
        return ident

    def rel(self, kind: str, **attrs):
        self.relations.append((kind, {k: v for k, v in attrs.items() if v is not None}))


class _Names:
    """Task, file, worker and author names: as they are (`full`) or keyed
    pseudonyms (`metadata`) - map items keep their position and loop rounds
    their number (`p3f1x2[2]`, `p8a0b1c#3`), so the shape stays readable."""

    def __init__(self, profile: str, key: bytes, redactor=None):
        self.keyed = profile == "metadata"
        self.profile = profile
        self.key = key
        self.redactor = redactor                  # `redacted`: names through the rules' patterns

    def _r(self, text):
        return self.redactor.text(text) if self.redactor else text

    def _p(self, kind: str, text: str) -> str:
        mac = hmac.new(self.key, f"{kind}:{text}".encode(), hashlib.sha256).digest()
        return "p" + base64.b32encode(mac[:5]).decode().lower()

    def task(self, key: str) -> str:
        if not self.keyed:
            return self._r(key)
        parts = re.split(r"(\[\d+\]|#\d+|\.)", key)
        return "".join(p if (not p or p == "." or p[0] in "[#") else self._p("task", p) for p in parts)

    def file(self, name: Optional[str]) -> Optional[str]:
        if name is None or not self.keyed:
            return self._r(name)
        dot = name.rfind(".")
        ext = name[dot:] if 0 < dot > len(name) - 8 else ""         # keep the type's extension
        return self._p("file", name) + ext

    def other(self, kind: str, text: Optional[str]) -> Optional[str]:
        return self._r(text) if (text is None or not self.keyed) else self._p(kind, text)

    def digest(self, d: Optional[str]) -> Optional[str]:
        """A content digest - keyed (HMAC) in `metadata`: equal values stay
        equal within the export, a predictable value cannot be guessed."""
        if d is None or not self.keyed:
            return d
        return self._hmac(d)

    def hidden(self, d: Optional[str]) -> Optional[str]:
        """A digest of content the export does not show in the clear - a
        definition (its commit address), an input, a redacted value or file:
        keyed unless the profile is `full`. A plain SHA-256 of a predictable
        content can be guessed: a record number from a small range, a yes/no."""
        if d is None or self.profile == "full":
            return d
        return self._hmac(d)

    def _hmac(self, d: str) -> str:
        return "hmac-sha256:" + hmac.new(self.key, d.encode(), hashlib.sha256).hexdigest()

    # ---- run ids and evidence (audit 0.5.6, X5, X6) - keyed in `metadata` and
    # `redacted`, as they are in `full`

    @property
    def pseudonymous(self) -> bool:
        return self.profile != "full"

    def run(self, run_id: Optional[str]) -> Optional[str]:
        """A run's id: a user-chosen one (`patient-4711-ct`) appeared in the
        clear. The same run gets the same pseudonym wherever it is referred to -
        also from another run - under the same key."""
        if not run_id or not self.pseudonymous:
            return run_id
        mac = hmac.new(self.key, f"run_id:{run_id}".encode(), hashlib.sha256).digest()
        return "run-" + base64.b32encode(mac[:10]).decode().lower()

    def evidence(self, kind: str, value: Optional[str]) -> Optional[str]:
        """A seal or evidence root: in `metadata` / `redacted` keyed, separated by
        kind - plain, the root over plain value digests let anyone test guesses
        of a low-entropy result (yes/no) offline. A pseudonym is not a root: it
        shows correspondence to whoever holds the key and the seal, it verifies
        nothing by itself."""
        if value is None or not self.pseudonymous:
            return value
        return "hmac-sha256:" + hmac.new(self.key, f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()

    def know_runs(self, ids) -> None:
        """Run ids the export may mention (the run, its original, its replays,
        the runs it reused results from) - scrub() replaces them anywhere."""
        known = getattr(self, "_runs", set())
        known.update(i for i in ids if i)
        self._runs = known
        self._pattern = None

    def scrub(self, value: Any) -> Any:
        """Every known run id in keys and texts at any depth -> its pseudonym
        (README, reports, error texts, identifiers built from it, file names
        built from it). A whole id between any non-alphanumeric characters -
        `_` and `-` included (`<id>_scan.png`, `<id>-v2` kept it in the clear:
        adversarial audit A06); not inside a word (`x<id>x`). Free text is best
        effort: an id written differently (encoded, split) is not found."""
        if not self.pseudonymous or not getattr(self, "_runs", None):
            return value
        if self._pattern is None:
            alternatives = "|".join(re.escape(i) for i in sorted(self._runs, key=len, reverse=True))
            self._pattern = re.compile(rf"(?<![A-Za-z0-9])(?:{alternatives})(?![A-Za-z0-9])")
        sub = lambda text: self._pattern.sub(lambda m: self.run(m.group(0)), text)
        if isinstance(value, str):
            return sub(value)
        if isinstance(value, dict):
            return {(sub(k) if isinstance(k, str) else k): self.scrub(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.scrub(v) for v in value]
        return value


def run_ids_of(manifest: Dict[str, Any]) -> List[str]:
    """The run ids a run's records mention: itself, the run it replays, its
    replays, the runs results were reused from (or via)."""
    state = manifest.get("state") or {}
    lineage = manifest.get("lineage") or {}
    ids = [manifest.get("workflow_id"), state.get("replay_of"), lineage.get("replay_of")]
    ids += list(lineage.get("replays") or [])
    for entry in manifest.get("tasks") or []:
        st = entry.get("state") or {}
        for field in ("reused_from", "reused_via"):
            if st.get(field):
                ids.append(str(st[field]).partition("/")[0])
    return sorted({i for i in ids if i})


def _local(text: str) -> str:
    """A safe identifier local part: letters, digits, '-' and '.' only."""
    return re.sub(r"[^A-Za-z0-9\-.]", "-", text)


def _content_id(prefix: str, digest: str) -> str:
    return f"{prefix}:{_local(digest.replace(':', '-'))}"


def _error_kind(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    m = re.match(r"\s*\[([A-Z_]+)\]", text)
    return m.group(1) if m else "error"


def _json(raw: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        return raw


def _used_keys(node: Dict[str, Any], dep_keys: List[str]) -> Tuple[List[str], List[str]]:
    """(the dependencies whose results the handler received, the others): a
    Python task gets every dependency's result in `inputs`, a signal task
    decides on them; another handler
    only those its parameters reference (`${name...}`) - core/fingerprint.py."""
    if fingerprint.takes_inputs(node.get("protocol")):
        return dep_keys, []
    text = json.dumps(node.get("params") or {}, default=str)
    named = set(_REF.findall(text))
    base = {k: re.split(r"[\[#.]", k)[0] for k in dep_keys}
    used = [k for k in dep_keys if k in named or base[k] in named]
    return used, [k for k in dep_keys if k not in used]


async def prov_graph(manifest: Dict[str, Any], profile: str = "metadata", key: Optional[bytes] = None,
                     reader=None, archive=None, originals=None, rules=None) -> Tuple[Graph, Dict[str, Any]]:
    """The neutral graph of a run and facts about the export (profile, keyed).
    `originals`: run id -> manifest of runs a replay reused results from (to
    name the attempt that produced them; missing - marked unknown). `rules`:
    the `redacted` profile's (core/redaction.Rules) - required for it."""
    from . import run_graph
    from .archive import ManifestRedis
    from .files import records_of
    if profile not in PROFILES:
        raise ValueError(f"profile must be one of {', '.join(PROFILES)}")
    if (profile == "redacted") != (rules is not None):
        raise ValueError("the redacted profile needs redaction rules - and only it takes them")
    from .redaction import Redactor
    red = Redactor(rules) if rules is not None else None
    names = _Names(profile, key or secrets.token_bytes(32), red)
    names.know_runs(run_ids_of(manifest))
    full = profile in ("full", "redacted")
    wf = manifest["workflow_id"]
    rid = names.run(wf)                       # the run's id as exported (keyed outside `full`: X6)
    state = manifest.get("state") or {}
    g = Graph()
    g.names = names
    run = f"run:{_local(rid)}"
    g.redaction = f"{run}.redaction" if red else None     # the activity that generated what was changed
    g.redactor = red
    view = ManifestRedis(manifest, blobs=reader)
    graph = await run_graph.load(view, wf)
    nodes = {t["id"]: t for t in (graph.tasks if graph else (manifest.get("definition") or {}).get("tasks") or [])}
    key_of = {i: t.get("key") or i for i, t in nodes.items()}
    id_of = {k: i for i, k in key_of.items()}
    entries = {e["task_id"]: e for e in manifest.get("tasks") or []}

    # the engine, the run, the plan (v0) and the history
    engine = g.node("agent", "agent:gleitzeit", **{"prov:type": "prov:SoftwareAgent", "gz:name": "Gleitzeit"})
    g.node("activity", run, **{"prov:type": "gz:Run", "prov:startTime": state.get("started_at"),
                               "prov:endTime": state.get("completed_at") or state.get("failed_at")
                               or state.get("cancelled_at"), "gz:status": state.get("status"),
                               "gz:name": names.other("run", manifest.get("name") or state.get("name"))})
    chain = (manifest.get("graph") or {}).get("commits") or []
    objects = (manifest.get("graph") or {}).get("objects") or {}
    previous = None
    for i, address in enumerate(chain):
        commit = objects.get(address) or {}
        cause = commit.get("cause") or {}
        ent = g.node("entity", _content_id("run", f"{rid}.version-{i}"),
                     **{"prov:type": "prov:Plan" if i == 0 else "gz:GraphVersion", "gz:commit": names.hidden(address),
                        "gz:version": i, "gz:cause": cause.get("kind"), "gz:time": commit.get("time")})
        if previous:
            g.rel("wasDerivedFrom", **{"prov:generatedEntity": ent, "prov:usedEntity": previous,
                                       "prov:type": "prov:Revision"})
        if cause.get("kind") == "added":
            author = g.node("agent", f"agent:{_local(names.other('author', cause.get('author') or 'api'))}",
                            **{"gz:checked": False})          # a name the caller gave (no identities yet)
            g.rel("wasAttributedTo", **{"prov:entity": ent, "prov:agent": author})
        previous = ent
    plan = _content_id("run", f"{rid}.version-0") if chain else None
    g.rel("wasAssociatedWith", **{"prov:activity": run, "prov:agent": engine, "prov:plan": plan})
    if state.get("replay_of"):
        original = f"run:{_local(names.run(state['replay_of']))}"
        g.node("activity", original, **{"prov:type": "gz:Run"})
        g.rel("wasInformedBy", **{"prov:informed": run, "prov:informant": original})
        g.node("activity", run, **{"gz:replayOf": names.run(state["replay_of"]),
                                   "gz:fromVersion": int(state["replay_from_version"]) if state.get(
                                       "replay_from_version") else None})

    # each task's attempts, results, files
    result_of: Dict[str, str] = {}           # task key -> its result entity
    files_of: Dict[Tuple[str, str], str] = {}  # (task key, file name) -> file entity
    pending_used: List[Tuple[str, str, str]] = []
    for task_id in sorted(nodes):
        node, entry = nodes[task_id], entries.get(task_id) or {}
        st = entry.get("state") or {}
        tkey = key_of[task_id]
        attempts = entry.get("attempts") or []
        base = f"run:{_local(rid)}.task-{_local(task_id)}"
        status = st.get("status") or "pending"
        if st.get("reused_from"):                             # a replay: the original's result itself
            orig_run, _, orig_task = st["reused_from"].partition("/")
            orig_attempt = None
            orig_manifest = (originals or {}).get(orig_run)
            if orig_manifest:
                for e in orig_manifest.get("tasks") or []:
                    if e["task_id"] == orig_task:
                        done = [a for a in e.get("attempts") or [] if a.get("status") == "completed"]
                        orig_attempt = done[-1]["attempt"] if done else None
            oa = f"run:{_local(names.run(orig_run))}.task-{_local(orig_task)}" + (
                f".attempt-{orig_attempt}" if orig_attempt else "")
            res = g.node("entity", f"{oa}.result", **{"prov:type": "gz:Result", "gz:task": names.task(tkey),
                                                      "gz:reusedBy": rid,
                                                      "gz:attempt": orig_attempt if orig_attempt else "gz:unknown"})
            g.node("activity", oa, **{"prov:type": "gz:Attempt", "gz:run": names.run(orig_run)})
            g.rel("wasGeneratedBy", **{"prov:entity": res, "prov:activity": oa})
            if "result" in st:
                _content(g, names, res, st.get("result"), full)
            result_of[tkey] = res
            continue
        if not attempts and status in ("completed", "failed"):
            # a run from before attempts were recorded: said so, nothing inferred
            act = g.node("activity", f"{base}.attempt-unknown",
                         **{"prov:type": "gz:Attempt", "gz:task": names.task(tkey), "gz:status": status,
                            "gz:unknown": "attempts not recorded"})
            g.rel("wasInformedBy", **{"prov:informed": act, "prov:informant": run})
            if "result" in st:
                res = g.node("entity", f"{act}.result", **{"prov:type": "gz:Result", "gz:final": True})
                g.rel("wasGeneratedBy", **{"prov:entity": res, "prov:activity": act})
                _content(g, names, res, st.get("result"), full)
                result_of[tkey] = res
            continue
        completed = [a for a in attempts if a.get("status") == "completed"]
        final_n = completed[-1]["attempt"] if completed else None
        for a in attempts:
            n = a.get("attempt")
            act = g.node("activity", f"{base}.attempt-{n}", **{
                "prov:type": "gz:Attempt", "gz:task": names.task(tkey), "gz:attempt": n,
                "gz:protocol": node.get("protocol"), "gz:status": a.get("status"),
                "prov:startTime": a.get("started_at"), "prov:endTime": a.get("finished_at"),
                "gz:inputFingerprint": names.hidden(a.get("input_fingerprint")),
                "gz:error": (names._r(a.get("error")) if full else _error_kind(a.get("error"))),
                "gz:template": names.task(key_of.get(node.get("template"), "")) if node.get("template") else None,
                "gz:addedBy": names.other("author", node.get("origin")) if node.get("origin") == "added" else None})
            g.rel("wasInformedBy", **{"prov:informed": act, "prov:informant": run})
            if a.get("worker_id"):
                worker = g.node("agent", f"agent:{_local(names.other('worker', a['worker_id']))}",
                                **{"prov:type": "prov:SoftwareAgent", "gz:role": "worker"})
                g.rel("wasAssociatedWith", **{"prov:activity": act, "prov:agent": worker})
            model = (node.get("params") or {}).get("model")
            if model:
                m = g.node("agent", f"agent:model-{_local(str(model))}", **{"prov:type": "prov:SoftwareAgent",
                                                                           "gz:model": str(model)})
                g.rel("wasAssociatedWith", **{"prov:activity": act, "prov:agent": m})
            if n == final_n:
                res = g.node("entity", f"{act}.result", **{"prov:type": "gz:Result", "gz:final": True})
                g.rel("wasGeneratedBy", **{"prov:entity": res, "prov:activity": act})
                if "result" in st:
                    _content(g, names, res, st.get("result"), full)
                result_of[tkey] = res
                for i, rec in enumerate(sorted(records_of(st), key=lambda r: r.get("name") or "")):
                    fent = g.node("entity", f"{act}.file-{i}", **{"prov:type": "gz:File",
                                                                  "gz:name": names.file(rec.get("name")),
                                                                  "gz:size": rec.get("size"), "gz:mime": rec.get("mime")})
                    g.rel("wasGeneratedBy", **{"prov:entity": fent, "prov:activity": act})
                    if rec.get("sha256"):
                        outcome = await _redact_file(g, names, rec) if red else ("kept", None)
                        digest = names.digest(rec["sha256"]) if outcome[0] == "kept" else names.hidden(rec["sha256"])
                        content = g.node("entity", _content_id("file", digest), **{"prov:type": "gz:FileContent"})
                        g.rel("specializationOf", **{"prov:specificEntity": fent, "prov:generalEntity": content})
                        if outcome[0] == "withheld":
                            g.node("entity", content, **{"gz:withheld": True})
                        elif outcome[0] == "redacted":
                            _transformed(g, content, digest, outcome[1], "file", "gz:FileContent")
                    files_of[(tkey, rec.get("name"))] = fent
                # what it consumed - resolved after every task's result is known
                deps = [key_of.get(d, d) for d in node.get("dependencies") or []]
                used, declared = _used_keys(node, deps)
                for k in used:
                    pending_used.append(("result", act, k))
                for k in declared:
                    pending_used.append(("declared", act, k))
                for r in _json(st.get("input_files")) or []:
                    pending_used.append(("file", act, json.dumps([r.get("task"), r.get("name"), r.get("sha256")])))
                pending_used.append(("derive", res, act))

    for kind, act, ref in pending_used:
        if kind == "result" and ref in result_of:
            g.rel("used", **{"prov:activity": act, "prov:entity": result_of[ref]})
        elif kind == "declared" and ref in result_of:
            g.rel("wasInfluencedBy", **{"prov:influencee": act, "prov:influencer": result_of[ref],
                                        "prov:type": "gz:DeclaredDependency"})
        elif kind == "file":
            task, name, sha = json.loads(ref)
            fent = files_of.get((task, name))
            if fent is None and sha:                          # read from outside this run: by content
                fent = g.node("entity", _content_id("file", names.hidden(sha)), **{"prov:type": "gz:FileContent"})
            if fent:
                g.rel("used", **{"prov:activity": act, "prov:entity": fent})
    for kind, res, act in pending_used:
        if kind == "derive":
            for rel_kind, attrs in list(g.relations):
                if rel_kind == "used" and attrs.get("prov:activity") == act:
                    g.rel("wasDerivedFrom", **{"prov:generatedEntity": res, "prov:usedEntity": attrs["prov:entity"]})

    # the run's result and its seal
    from . import run_result
    definition = manifest.get("definition") or {}
    if definition.get("tasks"):
        spec = run_result.spec_of(definition)["spec"]
        parts = set(_REF.findall(json.dumps(spec)))
        rr = g.node("entity", f"{run}.result", **{"prov:type": "gz:RunResult"})
        g.rel("wasGeneratedBy", **{"prov:entity": rr, "prov:activity": run})
        for k in sorted(parts):
            if k in result_of:
                g.rel("wasDerivedFrom", **{"prov:generatedEntity": rr, "prov:usedEntity": result_of[k]})
    for obj in manifest.get("seals") or []:
        env = obj.get("envelope") or {}
        if names.pseudonymous:
            # keyed and named as such (X5): not a root anyone can verify - it shows
            # correspondence to whoever holds the export key and the seal
            evidence_fields = {"gz:sealPseudonym": names.evidence("seal", obj.get("seal")),
                               "gz:evidenceRootPseudonym": names.evidence("evidence_root", env.get("evidence_root")),
                               "gz:pseudonymised": True}
        else:
            evidence_fields = {"gz:seal": obj.get("seal"), "gz:evidenceRoot": env.get("evidence_root")}
        g.node("entity", f"{run}.seal-{env.get('version')}", **{
            "prov:type": "gz:EvidenceSeal", **evidence_fields,
            "gz:graphHead": names.hidden(env.get("graph_head")), "gz:sealedAt": env.get("sealed_at"),
            "gz:retrospective": env.get("retrospective", False), "gz:sealSchema": env.get("seal_schema"),
            "gz:canonicalization": env.get("canonicalization"), "gz:merkle": env.get("merkle")})
    facts = {"profile": profile, "keyed": names.keyed}
    export_entity = g.node("entity", f"{run}.export", **{"prov:type": "gz:Export", "gz:exportProfile": profile,
                                                         "gz:keyedDigests": names.keyed})
    if red:                                  # the rules by their digest only - they can name what they hide
        g.node("activity", g.redaction, **{
            "prov:type": "gz:Redaction", "gz:exportProfile": profile, "gz:rulesDigest": names.evidence("rules", red.rules.digest),
            "gz:valuesTransformed": red.changed["values"], "gz:textsTransformed": red.changed["texts"],
            "gz:filesTransformed": red.changed["files_redacted"], "gz:filesWithheld": red.changed["files_withheld"]})
        g.rel("wasAssociatedWith", **{"prov:activity": g.redaction, "prov:agent": engine})
        g.rel("wasGeneratedBy", **{"prov:entity": export_entity, "prov:activity": g.redaction})
        # keyed (adversarial audit A08): the rules can name what they hide - a plain
        # digest let whoever guesses them (a list of names) confirm it offline
        g.node("entity", export_entity, **{"gz:rulesDigest": names.evidence("rules", red.rules.digest)})
        facts["redaction"] = dict(red.changed, rules=names.evidence("rules", red.rules.digest))
    return g, facts


async def _redact_file(g: Graph, names: _Names, rec: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """A file under `redacted`: (`kept` | `redacted` | `withheld`, the
    exported content's digest). Redacted or withheld, its recorded digest is
    keyed (names.hidden)."""
    from . import files as run_files
    data = await run_files.read(rec["sha256"])
    out, outcome = g.redactor.file(rec.get("name") or "", data, rec["sha256"])
    return outcome, ("sha256:" + hashlib.sha256(out).hexdigest() if outcome == "redacted" else None)


def _transformed(g: Graph, recorded: str, recorded_digest: str, exported_digest: str, prefix: str,
                 prov_type: str, **attrs) -> str:
    """What the redaction made of a recorded value or file: its own entity,
    derived from the recorded one, generated by the redaction - both digests."""
    exported = g.node("entity", _content_id(prefix, exported_digest) + ".exported", **{
        "prov:type": prov_type, "gz:transformed": True, "gz:recordedDigest": recorded_digest,
        "gz:exportedDigest": exported_digest, **attrs})
    g.rel("wasDerivedFrom", **{"prov:generatedEntity": exported, "prov:usedEntity": recorded})
    g.rel("wasGeneratedBy", **{"prov:entity": exported, "prov:activity": g.redaction})
    g.rel("used", **{"prov:activity": g.redaction, "prov:entity": recorded})
    return exported


def _content(g: Graph, names: _Names, entity: str, raw: Any, full: bool) -> None:
    """The result's content: an entity by its digest, the result specialises it
    (two runs with the same value: one content, two results)."""
    value = _json(raw)
    digest = evidence.value_digest(value)
    red = getattr(g, "redactor", None)
    exported, changed = red.value(value) if (red and not is_ref(value)) else (value, False)
    shown = names.hidden(digest) if changed else names.digest(digest)    # a redacted value: keyed
    content = g.node("entity", _content_id("value", shown), **{"prov:type": "gz:Value"})
    g.rel("specializationOf", **{"prov:specificEntity": entity, "prov:generalEntity": content})
    if changed:                            # the recorded content stays the result's; the export says what it shows
        text = json.dumps(exported, ensure_ascii=False, sort_keys=True, default=str)
        _transformed(g, content, shown, evidence.value_digest(exported), "value", "gz:Value",
                     **({"gz:valueJson": text} if len(text) <= VALUE_INLINE else {}))
        return
    if full and not is_ref(value):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        if len(text) <= VALUE_INLINE:
            g.node("entity", content, **{"gz:valueJson": text})


# --------------------------------------------------------------------------- PROV-JSON

_QUALIFIED = {"prov:type", "prov:plan", "prov:activity", "prov:entity", "prov:agent", "prov:informed",
              "prov:informant", "prov:generatedEntity", "prov:usedEntity", "prov:specificEntity",
              "prov:generalEntity", "prov:influencee", "prov:influencer"}
_REF_ATTRS = {"prov:plan", "prov:activity", "prov:entity", "prov:agent", "prov:informed", "prov:informant",
              "prov:generatedEntity", "prov:usedEntity", "prov:specificEntity", "prov:generalEntity",
              "prov:influencee", "prov:influencer"}


def _attr(name: str, value: Any) -> Any:
    if name in ("prov:startTime", "prov:endTime", "prov:time"):
        return value
    if name == "prov:type" and isinstance(value, str) and ":" in value:
        return {"$": value, "type": "prov:QUALIFIED_NAME"}
    if name in _REF_ATTRS:
        return value
    if isinstance(value, bool):
        return {"$": "true" if value else "false", "type": "xsd:boolean"}
    if isinstance(value, int):
        return {"$": str(value), "type": "xsd:int"}
    return str(value)


def to_prov_json(g: Graph) -> Dict[str, Any]:
    """PROV-JSON (https://www.w3.org/submissions/prov-json/), sorted - the same
    graph gives the same bytes (json.dumps with sort_keys)."""
    doc: Dict[str, Any] = {"prefix": dict(PREFIXES)}
    for kind in ("entity", "activity", "agent"):
        table = getattr(g, kind)
        if table:
            doc[kind] = {i: {k: _attr(k, v) for k, v in sorted(a.items())} for i, a in sorted(table.items())}
    seen = set()
    rels = []
    for kind, attrs in g.relations:
        sig = (kind, json.dumps(attrs, sort_keys=True, default=str))
        if sig not in seen:
            seen.add(sig)
            rels.append(sig)
    for n, (kind, attrs_json) in enumerate(sorted(rels)):
        attrs = json.loads(attrs_json)
        doc.setdefault(kind, {})[f"_:r{n}"] = {k: _attr(k, v) for k, v in sorted(attrs.items())}
    return doc


def dumps(doc: Dict[str, Any]) -> bytes:
    return json.dumps(doc, sort_keys=True, ensure_ascii=False, indent=1).encode("utf-8")


async def export_run(redis, workflow_id: str, profile: str = "metadata",
                     key: Optional[bytes] = None, rules=None) -> Dict[str, Any]:
    """A run (in Redis or the archive) as a PROV-JSON document. The runs a
    replay took results from are read too, to name the attempts that produced
    them (missing: marked unknown). LookupError if the run is unknown."""
    from .diff import snapshot
    from .archive import archived_run, build_manifest
    manifest, identity = await snapshot(redis, workflow_id)
    live = redis if identity["source"] == "redis" else None
    originals: Dict[str, Dict[str, Any]] = {}
    for entry in manifest.get("tasks") or []:
        origin = ((entry.get("state") or {}).get("reused_from") or "").partition("/")[0]
        if origin and origin not in originals:
            try:
                originals[origin] = (await build_manifest(redis, origin, events=False)
                                     if await _in_redis(redis, origin) else await archived_run(origin)) or {}
            except Exception:
                originals[origin] = {}
    g, _ = await prov_graph(manifest, profile, key, reader=live, originals=originals, rules=rules)
    return g.names.scrub(to_prov_json(g))          # run ids anywhere else (texts, errors): X6


async def _in_redis(redis, workflow_id: str) -> bool:
    from .sharding import default_sharding
    return bool(await redis.exists(default_sharding.get_workflow_key("state", workflow_id).encode()))


# --------------------------------------------------------------------------- formats

FORMATS = {   # name -> (prov package format, its options, media type, file ending)
    "prov-json": (None, {}, "application/json", "json"),
    "prov-n": ("provn", {}, "text/provenance-notation", "provn"),
    "prov-jsonld": ("jsonld", {}, "application/ld+json", "jsonld"),
    "prov-o": ("rdf", {"rdf_format": "turtle"}, "text/turtle", "ttl"),
}


class FormatUnavailable(RuntimeError):
    """A format that needs the optional `prov` package (gleitzeit[prov])."""


def serialize(doc: Dict[str, Any], fmt: str = "prov-json") -> bytes:
    """The document in a format: PROV-JSON with no dependency; PROV-N,
    PROV-JSONLD and PROV-O (Turtle) through the `prov` package."""
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    target, options, _, _ = FORMATS[fmt]
    if target is None:
        return dumps(doc)
    try:
        from prov.model import ProvDocument
        document = ProvDocument.deserialize(content=dumps(doc).decode(), format="json")
        out = document.serialize(format=target, **options)
    except ImportError as e:
        raise FormatUnavailable(f"{fmt} needs the prov package: pip install 'gleitzeit[prov]'") from e
    except Exception as e:
        if type(e).__name__ == "DoNotExist":
            raise FormatUnavailable(f"{fmt} needs the prov package with RDF: pip install 'gleitzeit[prov]'") from e
        raise
    return out.encode("utf-8") if isinstance(out, str) else out
