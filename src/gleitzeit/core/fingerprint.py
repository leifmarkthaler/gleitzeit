"""
A task's recorded input and its fingerprint (docs/decisions/replay.md, section 1).

One definition of "the same input" for the diff (core/diff.py), the replay's
reuse by check, and the reuse of map / loop instances
(workers/dependency_worker.py): the parameters as the task's handler receives
them - `${...}` references and the dependencies' results filled in - and the
files it reads, by content. Definition equality is a separate condition.

Missing evidence is not equality: when the input cannot be reconstructed,
there is no fingerprint (None).
"""

import hashlib
import json
from typing import Any, Dict, Iterable, List, Optional

from . import blobs

# The rules a fingerprint is computed with (GPT-125). Rules 2 are v0.5.9's: any dict with a
# `$blob` key stood for that key's value alone. Rules 3 (0.5.9.1) compare such a value in full
# unless it is a genuine blob reference. A rules-3 fingerprint is computed exactly as a rules-2
# one whenever the two representations agree - for nearly every input - so ordinary fingerprints
# do not change; only an input the rules treat differently gets the rules-3 format. A seal records
# the rules it was made with (evidence.RULES); a seal without them (v0.5.9 and earlier) is checked
# with rules 2, so historical evidence verifies under its original rules.
FORMAT_V2 = "gleitzeit-input-fingerprint/2"
FORMAT = "gleitzeit-input-fingerprint/3"
CURRENT_RULES = 3
FORMAT_V2_RULES = 2

# handlers that read params["inputs"] (the dependencies' results, injected
# for every task) - for the others it is not part of what they receive
READS_INPUTS = {"python/v1"}

# a signal task is a person's decision on what came before it (an approval of
# a text): it holds for those results only. A replay whose upstream results
# differ asks again - an old approval is never reused for content it did not
# see (audit 0.5.6, R1). Its dependencies' results are part of its input.
DECIDES_ON_INPUTS = {"signal/v1"}


def takes_inputs(protocol: Optional[str]) -> bool:
    """Whether the dependencies' results (`params.inputs`) are part of what a
    task of this protocol receives - one rule for the fingerprint, the replay's
    instance check and the export's `used` (core/export.py)."""
    return protocol in READS_INPUTS or protocol in DECIDES_ON_INPUTS

# a task that never ran has no input - compared by its status instead
NOT_RUN = "not-run"


def handler_input(params: Any, protocol: Optional[str] = None, rules: int = CURRENT_RULES) -> Any:
    """What the handler reads: `inputs` only for READS_INPUTS; a large value by
    its blob digest (the run it is stored under does not matter). `rules`: 3
    (current) or 2 (v0.5.9's, for evidence sealed under them)."""
    if isinstance(params, dict) and not takes_inputs(protocol):
        params = {k: v for k, v in params.items() if k != "inputs"}

    def plain_v2(value):
        if isinstance(value, dict):
            if "$blob" in value:
                return {"$blob": value["$blob"]}
            return {k: plain_v2(v) for k, v in value.items()}
        if isinstance(value, list):
            return [plain_v2(v) for v in value]
        return value

    def plain(value):
        if isinstance(value, dict):
            # only a real blob reference stands for its content by its digest; any other value
            # with a `$blob` key is data and is compared in full (GPT-88: a changed value next to
            # such a key was taken for the same input, and replay reused the old answer)
            if blobs.is_ref(value):
                return {"$blob": value["$blob"]}
            # ... and an ordinary dict never looks like one: its `$blob` key (and `$$blob`, ...)
            # gets one `$` more, so a literal {"$blob": <digest>} differs from a real reference
            # to that digest, nested inputs included (GPT-124) - one-to-one, no other key changes
            return {_literal_key(k): plain(v) for k, v in value.items()}
        if isinstance(value, list):
            return [plain(v) for v in value]
        return value
    return plain_v2(params) if rules == FORMAT_V2_RULES else plain(params)


def _literal_key(key: Any) -> Any:
    if isinstance(key, str) and key.endswith("blob") and key[:-4] and set(key[:-4]) == {"$"}:
        return "$" + key
    return key


def same_input(params: Any, protocol: Optional[str] = None) -> str:
    """The handler's input as canonical text - equal text, equal input (current rules)."""
    return json.dumps(handler_input(params, protocol), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=str)


def files_read(records: Iterable[Dict[str, Any]]) -> List[List[Any]]:
    """The files a task read: [[task, name, sha256], ...] sorted (core/files.input_signature)."""
    return sorted([r.get("task"), r.get("name"), r.get("sha256")] for r in records or ())


def fingerprint(params: Any, protocol: Optional[str], files: Iterable[Iterable[Any]] = (),
                rules: int = CURRENT_RULES) -> str:
    """sha256 of the canonical recorded input, under `rules` (see FORMAT)."""
    v2 = handler_input(params, protocol, FORMAT_V2_RULES)
    if rules == FORMAT_V2_RULES:
        fmt, value = FORMAT_V2, v2
    else:
        value = handler_input(params, protocol)
        fmt = FORMAT_V2 if value == v2 else FORMAT       # unchanged where the rules agree
    body = {"format": fmt, "params": value, "files": sorted(list(f) for f in files)}
    data = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()
    return "sha256:" + hashlib.sha256(data).hexdigest()


async def recorded(reader, workflow_id: str, node: Dict[str, Any], state: Dict[str, Any],
                   rules: int = CURRENT_RULES) -> Optional[str]:
    """A finished task's fingerprint from the run's records (`reader`: Redis or
    a ManifestRedis - read only). NOT_RUN for a task that never ran (skipped,
    blocked, cancelled before it started); None without evidence (a reference
    that does not resolve, a large value that cannot be read)."""
    from .resolution import resolve_task_parameters
    status = state.get("status") or "pending"
    if status in ("skipped", "blocked") or (status == "cancelled" and not (
            state.get("executed_at") or state.get("started_at"))):
        return NOT_RUN
    task = json.loads(json.dumps(node))                  # resolution edits it
    try:
        resolved = await resolve_task_parameters(reader, task, workflow_id)
    except Exception:
        return None
    if resolved.get("unresolved"):
        return None
    raw = state.get("input_files")
    try:
        records = json.loads(raw) if isinstance(raw, (str, bytes)) else (raw or [])
    except ValueError:
        return None
    return fingerprint(resolved.get("params") or {}, node.get("protocol"), files_read(records), rules)


def first_difference(a: Any, b: Any, protocol: Optional[str] = None) -> str:
    """Where two inputs first differ, as a path (`inputs.extract`, `prompt`) -
    for a replay's record of why a checked task ran."""
    x, y = handler_input(a, protocol), handler_input(b, protocol)

    def walk(p, u, v, depth):
        if u == v:
            return None
        if isinstance(u, dict) and isinstance(v, dict) and depth < 2:
            for k in sorted(set(u) | set(v), key=str):
                found = walk(f"{p}.{k}" if p else str(k), u.get(k), v.get(k), depth + 1)
                if found:
                    return found
        return p or "(the whole input)"
    return walk("", x, y, 0) or "(no difference)"
