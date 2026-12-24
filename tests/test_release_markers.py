"""No file of a release carries an unfinished marker.

A draft of the release notes held its open decision as a bracketed marker
starting with the word below. This guard keeps such a marker, or the word
itself (case-sensitive), out of every file of the checkout that a release is
made from: the top-level files and the source, test, documentation, example,
script, tool, configuration and Docker folders. The word is built from two
halves, so this file does not contain it.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORD = "PLACE" + "HOLDER"
MARKER = "[" + WORD
FOLDERS = (".github", "config", "docker", "docs", "examples", "scripts", "src", "tests", "tools")
SKIP = {"__pycache__", ".pytest_cache", "node_modules"}


def _release_files():
    for path in sorted(ROOT.iterdir()):
        if path.is_file():
            yield path
    for folder in FOLDERS:
        for path in sorted((ROOT / folder).rglob("*")):
            if path.is_file() and not SKIP.intersection(path.relative_to(ROOT).parts):
                yield path


def _with(text: str):
    needle = text.encode("utf-8")
    return [str(p.relative_to(ROOT)) for p in _release_files() if needle in p.read_bytes()]


def test_the_files_are_found():
    names = {str(p.relative_to(ROOT)) for p in _release_files()}
    assert {"CHANGELOG.md", "README.md", "pyproject.toml", "src/gleitzeit/__init__.py",
            "tests/test_release_markers.py"} <= names


def test_no_release_file_contains_the_word():
    assert _with(WORD) == []


def test_no_release_file_contains_the_bracketed_marker():
    assert _with(MARKER) == []
