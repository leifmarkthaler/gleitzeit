"""No file of a release refers to a review of the code or carries a review label.

The source, the tests, the documentation and the changelog say what a line is
for, not which review asked for it: no label of a finding or a criterion, no
reference to the rounds of a review or to the people who did them, no private
project.
The patterns below are those references; ordinary uses of the words stay
allowed and are not matched:

- an audit trail, audit record or audit log (a feature), auditing a run;
- "reviewer" as a task or sender name (agent globs, signal senders);
- S3 the storage service, P95/P99, flake8 codes such as F401;
- the Claude Code integration and its review example.

Literal phrases are written with \\x20 or split, so this file does not match
itself.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FOLDERS = (".github", "config", "docker", "docs", "examples", "scripts", "src", "tests", "tools")
SKIP = {"__pycache__", ".pytest_cache", "node_modules"}

PATTERNS = [
    r"\b[Aa]udit 0\.\d",                                      # a review named by version
    r"\b[Aa]udit [ABCDERSVX]\d",                              # ... or by its label
    r"\d\.\d\.\d (?:code )?audit\b",
    r"audit's [A-Z]\d",
    r"the\x20audit found",
    r"[Ff]ound\x20auditing",
    r"\b[Aa]ud(?:itor)",                                      # the people who did it
    r"[Rr]eviewers? (?:found|asked|noted|said)|second\x20review|first\x20review"
    r"|review\x20round|findings of a code\x20review|[Aa]fter a review\x20of",
    r"\bGPT-\d",                                              # labels of findings and criteria
    r"\bM9-\d|\bM91-\d|\bMT-\d|\bGL-\d|\bGP-\d|\bIT-\d",
    r"(?<![\w-])F\d{1,2}[a-z]?(?=\)|:)",                      # F18, F19a (not F401)
    r"\((?!S3\))[ABCDERSVX]\d{1,2}[a-z]?(?:[,/ -]+[ABCDERSVX]?\d{1,2}[a-z]?)*\)",
    r'(?:"""|#|^)\s*(?!S3:)[ABCDERSVX]\d{1,2}[a-z]?(?:[-/][A-Z]?\d{1,2})?'
    r"(?:, ?[A-Z]\d{1,2})*(?: / [A-Z]\d{1,2})?: ",           # "E2: ..." opening a docstring or comment
    r"-{10,} [ABCDERSVX]\d{1,2}\b",                           # a section header named by a label
    r"[:,] [ABCDERSVX]\d{1,2}\)",
    r"ped(?:triage)|claude-aud(?:itor)|gpt-aud(?:itor)|release-reg(?:ister)"
    r"|[Rr]einsch(?:rift)|[Kk]nowledge.?DB",                  # private projects and repositories
    r"\bAI\x20session|\bFab(?:le)\b",                         # a session of an assistant
]
RX = [re.compile(p) for p in PATTERNS]


def _release_files():
    for path in sorted(ROOT.iterdir()):
        if path.is_file():
            yield path
    for folder in FOLDERS:
        for path in sorted((ROOT / folder).rglob("*")):
            if path.is_file() and not SKIP.intersection(path.relative_to(ROOT).parts):
                yield path


def _text_lines(path):
    data = path.read_bytes()
    if b"\0" in data:
        return []                                             # binary (images)
    try:
        return data.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return []


def _hits():
    found = []
    for path in _release_files():
        for n, line in enumerate(_text_lines(path), 1):
            for i, rx in enumerate(RX):
                if rx.search(line):
                    found.append(f"{path.relative_to(ROOT)}:{n}: pattern {i}: {line.strip()[:100]}")
    return found


def test_the_files_are_found():
    names = {str(p.relative_to(ROOT)) for p in _release_files()}
    assert {"CHANGELOG.md", "README.md", "pyproject.toml", "docs/README.md",
            "src/gleitzeit/__init__.py", "tests/test_no_review_references.py"} <= names


def test_the_patterns_find_what_they_are_for():
    # each sample is split in two, so that this file does not match itself
    for sample in ["(aud" "it R2)", "aud" "it 0.5.6, X6", "Aud" "it 0.5.6, V5:", "(GP" "T-41)", "(F" "18)", "- F" "3: a worker",
                   "(B" "1)", '"""E' '2: a second copy', "# ----------------- C" "4: run status", "0.5.6 code au" "dit"]:
        assert any(rx.search(sample) for rx in RX), sample
    for allowed in ["an audit trail", "auditing a run", "(S3)", "S3: a bucket", "# noqa: F401",
                    "names: ['*-reviewer']", "P95: 0.2s", "the Claude Code CLI"]:
        assert not any(rx.search(allowed) for rx in RX), allowed


def test_no_release_file_refers_to_a_review():
    assert _hits() == []
