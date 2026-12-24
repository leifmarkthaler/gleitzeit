"""The licence: Gleitzeit is released under the Apache License 2.0 from 0.6.0.

Releases up to 0.5.9 were published under MIT (0.4.x under PolyForm
Noncommercial 1.0.0) and stay under the licence they were published with.
"""
import hashlib
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# SHA-256 of the unmodified Apache License 2.0 text
# (https://www.apache.org/licenses/LICENSE-2.0.txt)
APACHE_2_0_SHA256 = "c95bae1d1ce0235ecccd3560b772ec1efb97f348a79f0fbe0a634f0c2ccefe2c"


def test_the_licence_file_is_the_unmodified_apache_2_0_text():
    text = (ROOT / "LICENSE").read_bytes()
    assert hashlib.sha256(text).hexdigest() == APACHE_2_0_SHA256, text[:80]


def test_the_package_metadata_declares_apache_2_0():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["license"] == "Apache-2.0"
    assert project["license-files"] == ["LICENSE"]
    # PEP 639: with a license expression, no licence classifier
    assert not [c for c in project.get("classifiers", []) if c.startswith("License ::")]


def test_the_readme_names_apache_2_0():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "**License** [Apache-2.0](LICENSE)" in text
    assert "[MIT](LICENSE)" not in text


def test_the_changelog_records_the_change_of_licence():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    newest = text.split("\n## 0.5.9", 1)[0]          # the entry above the 0.5.9 release
    newest = re.sub(r"\s+", " ", newest)              # the changelog is wrapped: whitespace normalised
    assert "the licence is Apache-2.0 from 0.6.0" in newest
    assert "Releases up to 0.5.9 remain available under the MIT licence they were published with." in newest
