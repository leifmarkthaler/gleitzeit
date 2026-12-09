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
positions left out), with `*` and `?` as in file globs. Patterns are regular
expressions; they also apply to task, file, run, worker and author names -
not to keys of a value. A text file (UTF-8) gets the patterns - and, if it is
JSON, the field rules. A **binary file is withheld** unless `keep_binary_files`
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
    return any(fnmatch.fnmatchcase(key, r) or fnmatch.fnmatchcase(path, r) for r in rules)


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
            return self.text(v, count=False)
        return v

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
        if name.lower().endswith(".json"):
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
