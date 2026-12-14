"""
D1 (M9-11): deployment files name the release's own version.

v0.5.8's docker/docker-compose.yml tagged the image `gleitzeit:0.5.4` - four
releases old - so `docker compose build` labelled a 0.5.8 image 0.5.4. Every
`image: gleitzeit:<tag>` in the deployment files must be the package version
(pyproject.toml), and the package must report the same.
"""

import re
from pathlib import Path

import yaml

import gleitzeit

ROOT = Path(__file__).resolve().parent.parent
DEPLOYMENT_FILES = sorted((ROOT / "docker").glob("docker-compose*.yml"))


def _package_version():
    text = (ROOT / "pyproject.toml").read_text()
    return re.search(r'^version\s*=\s*"([^"]+)"', text, re.M).group(1)


def _gleitzeit_images(path):
    services = (yaml.safe_load(path.read_text()) or {}).get("services") or {}
    return {name: s["image"] for name, s in services.items()
            if isinstance(s, dict) and str(s.get("image", "")).startswith("gleitzeit:")}


def test_there_are_deployment_files_to_check():
    assert DEPLOYMENT_FILES, "no docker/docker-compose*.yml found"
    assert any(_gleitzeit_images(p) for p in DEPLOYMENT_FILES)


def test_the_compose_image_tag_is_the_package_version():
    version = _package_version()
    wrong = {f"{p.name}:{service}": image for p in DEPLOYMENT_FILES
             for service, image in _gleitzeit_images(p).items() if image != f"gleitzeit:{version}"}
    assert not wrong, f"package version {version}; images with another tag: {wrong}"


def test_the_package_reports_the_same_version():
    assert gleitzeit.__version__ == _package_version()


def test_docker_init_writes_the_package_version():
    """`gleitzeit docker init`'s compose template takes the version at init time."""
    template = ROOT / "src" / "gleitzeit" / "deploy" / "docker" / "docker-compose.yml"
    assert _gleitzeit_images(template) == {"gleitzeit": "gleitzeit:@GLEITZEIT_VERSION@"}
