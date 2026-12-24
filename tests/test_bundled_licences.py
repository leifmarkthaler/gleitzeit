"""The third-party code Gleitzeit ships, and the licence text that must ship with it.

The web UI bundles htmx 1.9.10, which is under the BSD 2-Clause licence: its
licence text is a file next to it, and both archives carry it. The wheel is
built from the sdist, so `MANIFEST.in` decides; package data then puts it in
the wheel. The packaging check of a release confirms both built archives.
"""
import fnmatch
import hashlib
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR = "src/gleitzeit/ui/static/vendor"
HTMX = f"{VENDOR}/htmx-1.9.10.min.js"
HTMX_LICENCE = f"{VENDOR}/htmx-1.9.10.LICENSE.txt"
HTMX_SHA256 = "b3bdcf5c741897a53648b1207fff0469a0d61901429ba1f6e88f98ebd84e669e"           # htmx.org@1.9.10
HTMX_LICENCE_SHA256 = "aaf7cde8da1892839eb8045213df5bbe555ffd6fdf6fdc74ca21f9c5848cea2f"   # its LICENSE at v1.9.10


def _sha256(rel):
    return hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()


def test_the_bundled_htmx_is_the_published_1_9_10():
    assert _sha256(HTMX) == HTMX_SHA256


def test_its_licence_text_is_next_to_it_unmodified():
    assert _sha256(HTMX_LICENCE) == HTMX_LICENCE_SHA256
    text = (ROOT / HTMX_LICENCE).read_text(encoding="utf-8")
    assert text.startswith("BSD 2-Clause License") and "Copyright (c) 2020, Big Sky Software" in text


def test_the_sdist_takes_it():
    lines = [l.split("#", 1)[0].split() for l in (ROOT / "MANIFEST.in").read_text().splitlines()]
    assert ["include", HTMX_LICENCE] in lines


def test_the_wheel_takes_it_from_the_package_data():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["gleitzeit"]
    rel = HTMX_LICENCE.removeprefix("src/gleitzeit/")
    assert any(fnmatch.fnmatch(rel, pattern) for pattern in data), (rel, data)


def test_the_readme_names_it():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    section = text.split("## Third-party software", 1)[1].split("\n## ", 1)[0]
    assert "htmx" in section and "1.9.10" in section and "BSD 2-Clause" in section
    assert "htmx-1.9.10.LICENSE.txt" in section


def test_the_changelog_says_so():
    newest = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split("\n## 0.5.9", 1)[0]
    assert "licence text of the bundled htmx" in " ".join(newest.split())
