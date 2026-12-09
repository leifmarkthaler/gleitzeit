"""The gz: vocabulary (docs/vocabulary.md, https://w3id.org/gleitzeit/ns#)
and the exports agree: every term the export writes is defined, every term
defined is written - a vocabulary that names what does not exist, or misses
what does, misleads whoever reads an export."""

import re
from pathlib import Path

import gleitzeit

DOCS = Path(__file__).resolve().parent.parent / "docs" / "vocabulary.md"
CODE = [Path(gleitzeit.__file__).parent / "core" / n for n in ("export.py", "crate.py", "redaction.py")]


def test_every_term_written_is_defined_and_every_defined_term_written():
    used = set()
    for f in CODE:
        used |= set(re.findall(r'"(gz:[A-Za-z]+)"', f.read_text()))
    defined = set(re.findall(r"^\| `(gz:[A-Za-z]+)` \|", DOCS.read_text(), re.M))
    assert used - defined == set(), "written, not defined"
    assert defined - used == set(), "defined, never written"


def test_the_namespace_is_the_one_the_exports_declare():
    from gleitzeit.core import export
    assert export.PREFIXES["gz"] == "https://w3id.org/gleitzeit/ns#"
    assert "`https://w3id.org/gleitzeit/ns#`" in DOCS.read_text()
