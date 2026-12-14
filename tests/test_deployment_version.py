"""
D1 (M9-11): deployment files name the release's own version.

v0.5.8's docker/docker-compose.yml tagged the image `gleitzeit:0.5.4` - four
releases old - so `docker compose build` labelled a 0.5.8 image 0.5.4. Every
`image: gleitzeit:<tag>` in the deployment files must be the package version
(pyproject.toml), and the package must report the same.
"""

import re
from pathlib import Path

import pytest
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


# ---------------------------------------------------------------- GPT-47 (M9-17)
# The Python handler's container image: no shipped or generated configuration
# pins an older one (the packaged default said gleitzeit:0.5.0, both checked-in
# configurations gleitzeit:0.5.3); without a pin the handler uses the image of
# its own version. An operator's own setting is kept.

from gleitzeit.handlers.python import PythonHandler

_PACKAGED = ROOT / "src" / "gleitzeit" / "config" / "gleitzeit.yaml.default"


def _container_image(config_text):
    handler = yaml.safe_load(config_text)["handlers"]["python"]
    handler["execution"]["mode"] = "container"      # selected in memory only; no Docker call
    return PythonHandler(handler).replay_defaults()["always"]["image"]


@pytest.mark.parametrize("path", [_PACKAGED, ROOT / "gleitzeit.yaml", ROOT / "config" / "gleitzeit.yaml"],
                         ids=["packaged default", "gleitzeit.yaml", "config/gleitzeit.yaml"])
def test_a_shipped_configuration_uses_the_handler_image_of_this_version(path):
    assert _container_image(path.read_text()) == f"gleitzeit:{gleitzeit.__version__}"


def test_docker_init_configuration_uses_the_handler_image_of_this_version(tmp_path):
    from gleitzeit.cli.docker_command import write_setup
    write_setup(tmp_path)
    compose = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())["services"]["gleitzeit"]["image"]
    assert _container_image((tmp_path / "gleitzeit.yaml").read_text()) == compose == f"gleitzeit:{gleitzeit.__version__}"


def test_an_operator_image_is_kept(tmp_path):
    data = yaml.safe_load(_PACKAGED.read_text())
    data["handlers"]["python"]["execution"].setdefault("container", {})["image"] = "registry.example/own:7"
    text = yaml.safe_dump(data)
    assert _container_image(text) == "registry.example/own:7"
    # docker init keeps an existing gleitzeit.yaml (the operator's) as it is
    from gleitzeit.cli.docker_command import write_setup
    (tmp_path / "gleitzeit.yaml").write_text(text)
    write_setup(tmp_path, force=True)
    assert _container_image((tmp_path / "gleitzeit.yaml").read_text()) == "registry.example/own:7"
