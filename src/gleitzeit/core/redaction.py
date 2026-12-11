"""
The `redacted` export profile (docs/features/export.md): `full`, with rules
applied to everything that leaves the installation - values, error texts,
names, the definition, the report, text files.

Rules (a YAML or JSON object):

    fields: [patient_id, "*.birth_date", "report.findings"]   # values replaced
    remove_fields: [notes]                                   # keys left out
    patterns:                                                # in every text
      - pattern: '\\b\\d{2}\\.\\d{2}\\.\\d{4}\\b'
        replace: "[DATE]"                                    # default: replacement
    replacement: "[REDACTED]"
    withhold_files: ["*.dcm", "scans/*"]                     # never exported
    keep_binary_files: ["*.png"]                             # see below

A field rule matches a key by its name or its dotted path (`a.b.c`, list
positions left out), with `*` and `?` as in file globs, case-insensitively;
also inside JSON written as text (a model's answer). Patterns are regular
expressions; they apply to every text and number (as its text), to task,
file, run, worker and author names and to error texts - not to keys of a
value. A text file (UTF-8) gets the patterns - and the field rules if it is
JSON, JSON Lines (`.jsonl`) or a CSV with a header (columns by name). A **binary file is withheld** unless `keep_binary_files`
names it: what the rules cannot read is not shipped.

Redaction does not pretend to be the original: a changed value or file
carries its recorded digest and the exported one; integrity claims refer to
the recorded digest. The rules themselves are not exported (they can name
what they hide) - only their digest.
"""

import fnmatch
import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Tuple

REPLACEMENT = "[REDACTED]"
_KEYS = {"fields", "remove_fields", "patterns", "replacement", "withhold_files", "keep_binary_files"}


class Rules:
    def __init__(self, spec: Dict[str, Any]):
        if not isinstance(spec, dict):
            raise ValueError("redaction rules: an object (fields, remove_fields, patterns, ...)")
        unknown = set(spec) - _KEYS
        if unknown:
            raise ValueError(f"redaction rules: unknown {', '.join(sorted(unknown))} "
                             f"(known: {', '.join(sorted(_KEYS))})")

        def strings(name):
            v = spec.get(name) or []
            if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
                raise ValueError(f"redaction rules: {name} must be a list of strings")
            return v
        self.fields = strings("fields")
        self.remove_fields = strings("remove_fields")
        self.withhold_files = strings("withhold_files")
        self.keep_binary_files = strings("keep_binary_files")
        self.replacement = spec.get("replacement", REPLACEMENT)
        if not isinstance(self.replacement, str):
            raise ValueError("redaction rules: replacement must be a string")
        self.patterns: List[Tuple[re.Pattern, str]] = []
        for p in spec.get("patterns") or []:
            p = {"pattern": p} if isinstance(p, str) else p
            if not isinstance(p, dict) or not isinstance(p.get("pattern"), str) or set(p) - {"pattern", "replace"}:
                raise ValueError("redaction rules: a pattern is {pattern: <regex>, replace: <text>}")
            try:
                self.patterns.append((re.compile(p["pattern"]), str(p.get("replace", self.replacement))))
            except re.error as e:
                raise ValueError(f"redaction rules: pattern {p['pattern']!r}: {e}")
        if not (self.fields or self.remove_fields or self.patterns or self.withhold_files):
            raise ValueError("redaction rules: no rule - fields, remove_fields, patterns or withhold_files")
        canonical = json.dumps({k: spec[k] for k in sorted(spec)}, sort_keys=True, ensure_ascii=False,
                               separators=(",", ":"))
        self.digest = "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()

    @classmethod
    def load(cls, text: str) -> "Rules":
        """From a YAML or JSON text."""
        import yaml
        try:
            spec = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise ValueError(f"redaction rules: not YAML or JSON: {e}")
        return cls(spec)


def _matches(rules: List[str], key: str, path: str) -> bool:
    """Case-insensitive: `patient_id` matches `Patient_ID` and `PATIENT_ID` - a
    case-sensitive rule missed them (audit 0.5.6, X4)."""
    key, path = key.lower(), path.lower()
    return any(fnmatch.fnmatchcase(key, r.lower()) or fnmatch.fnmatchcase(path, r.lower()) for r in rules)


def _embedded_json(s: str) -> Any:
    """A JSON object or list written as text (a model's `response`, a stored
    payload) - None if the text is not one."""
    t = s.strip()
    if len(t) < 2 or t[0] not in "{[" or t[-1] not in "}]":
        return None
    try:
        value = json.loads(t)
    except ValueError:
        return None
    return value if isinstance(value, (dict, list)) else None


class Redactor:
    """Applies one export's rules; counts what it changed."""

    def __init__(self, rules: Rules):
        self.rules = rules
        self.changed = {"values": 0, "texts": 0, "files_redacted": 0, "files_withheld": 0}
        self._files: Dict[str, Tuple[Optional[bytes], str]] = {}

    def text(self, s: Optional[str], count: bool = True) -> Optional[str]:
        if not isinstance(s, str) or not self.rules.patterns:
            return s
        out = s
        for rx, rep in self.rules.patterns:
            out = rx.sub(rep, out)
        if out != s and count:
            self.changed["texts"] += 1
        return out

    def value(self, v: Any) -> Tuple[Any, bool]:
        """(the value as exported, whether it changed)."""
        out = self._walk(v, [])
        changed = json.dumps(out, sort_keys=True, default=str) != json.dumps(v, sort_keys=True, default=str)
        if changed:
            self.changed["values"] += 1
        return out, changed

    def _walk(self, v: Any, path: List[str]) -> Any:
        if isinstance(v, dict):
            out = {}
            for k, x in v.items():
                p = path + [str(k)]
                dotted = ".".join(p)
                if _matches(self.rules.remove_fields, str(k), dotted):
                    continue
                out[k] = (self.rules.replacement if _matches(self.rules.fields, str(k), dotted)
                          else self._walk(x, p))
            return out
        if isinstance(v, list):
            return [self._walk(x, path) for x in v]
        if isinstance(v, str):
            # JSON inside a text gets the field rules too (X4): a model's answer
            # `{"patient_id": ...}` was matched by patterns only
            inner = _embedded_json(v) if (self.rules.fields or self.rules.remove_fields) else None
            if inner is not None:
                walked = self._walk(inner, path)
                if walked != inner:
                    return json.dumps(walked, ensure_ascii=False)
            return self.text(v, count=False)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and self.rules.patterns:
            # a number gets the patterns as its text (X4): 1234567890 passed `\b\d{10}\b`
            shown = self.text(str(v), count=False)
            return v if shown == str(v) else shown
        return v

    def _csv(self, text: str) -> str:
        """A CSV with a header: a column named by `remove_fields` left out, one
        named by `fields` replaced; every cell gets the patterns."""
        import csv
        import io
        try:
            rows = list(csv.reader(io.StringIO(text)))
        except csv.Error:
            return self.text(text, count=False)
        if not rows:
            return text
        header = rows[0]
        drop = {i for i, h in enumerate(header) if _matches(self.rules.remove_fields, h, h)}
        hide = {i for i, h in enumerate(header) if _matches(self.rules.fields, h, h)}
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        for n, row in enumerate(rows):
            cells = []
            for i, cell in enumerate(row):
                if i in drop:
                    continue
                cells.append(cell if n == 0 else (self.rules.replacement if i in hide
                                                  else self.text(cell, count=False)))
            writer.writerow(cells)
        result = out.getvalue()
        return text if result.rstrip("\n") == text.rstrip("\n").replace("\r\n", "\n") and not (drop or hide) \
            else result

    def file(self, name: str, content: Optional[bytes], sha256: Optional[str]) -> Tuple[Optional[bytes], str]:
        """(the content as exported or None, `kept` | `redacted` | `withheld`)."""
        cache = f"{sha256}:{name}"
        if cache in self._files:
            return self._files[cache]
        result = self._file(name, content)
        if result[1] == "redacted":
            self.changed["files_redacted"] += 1
        elif result[1] == "withheld":
            self.changed["files_withheld"] += 1
        self._files[cache] = result
        return result

    def _file(self, name: str, content: Optional[bytes]) -> Tuple[Optional[bytes], str]:
        base = name.rsplit("/", 1)[-1]
        if content is None or _matches(self.rules.withhold_files, base, name):
            return None, "withheld"
        try:
            text = content.decode("utf-8")
            if "\x00" in text:
                raise UnicodeDecodeError("utf-8", b"", 0, 1, "binary")
        except UnicodeDecodeError:
            if _matches(self.rules.keep_binary_files, base, name):
                return content, "kept"
            return None, "withheld"                      # cannot be read - not shipped
        out = text
        if name.lower().endswith(".jsonl"):                 # one JSON value per line (X4)
            lines = []
            for line in text.split("\n"):
                try:
                    lines.append(json.dumps(self._walk(json.loads(line), []), ensure_ascii=False)
                                 if line.strip() else line)
                except ValueError:
                    lines.append(self.text(line, count=False))
            out = "\n".join(lines)
        elif name.lower().endswith(".csv"):                # columns by their header (X4)
            out = self._csv(text)
        elif name.lower().endswith(".json"):
            try:
                value = self._walk(json.loads(text), [])
                out = json.dumps(value, ensure_ascii=False, indent=1)
                if json.loads(out) == json.loads(text):
                    out = text                           # unchanged: the original bytes
            except ValueError:
                out = self.text(text, count=False)
        else:
            out = self.text(text, count=False)
        if out == text:
            return content, "kept"
        return out.encode("utf-8"), "redacted"
