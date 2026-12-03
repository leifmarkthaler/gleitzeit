"""`gleitzeit docker init`: the Docker setup written from the package."""

import stat

import pytest
import yaml
from click.testing import CliRunner

from gleitzeit import __version__
from gleitzeit.cli.docker_command import docker, write_setup


def test_writes_a_complete_setup(tmp_path):
    written = write_setup(tmp_path)
    assert set(written) == {"Dockerfile", "docker-compose.yml", "README.md", "gleitzeit.yaml", ".env"}
    dockerfile = (tmp_path / "Dockerfile").read_text()
    assert f'gleitzeit[s3]=={__version__}' in dockerfile and "@GLEITZEIT_VERSION@" not in dockerfile
    compose = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    assert set(compose["services"]) == {"redis", "gleitzeit", "archive"}
    assert compose["services"]["gleitzeit"]["image"] == f"gleitzeit:{__version__}"
    assert all(p.startswith("127.0.0.1:") for p in compose["services"]["gleitzeit"]["ports"])
    assert yaml.safe_load((tmp_path / "gleitzeit.yaml").read_text())["handlers"]
    assert (tmp_path / "wheels").is_dir()


def test_credentials_are_random_and_private(tmp_path):
    write_setup(tmp_path / "a")
    write_setup(tmp_path / "b")
    env_a, env_b = (tmp_path / "a" / ".env").read_text(), (tmp_path / "b" / ".env").read_text()
    assert "GLEITZEIT_S3_SECRET_KEY=" in env_a and env_a != env_b
    assert stat.S_IMODE((tmp_path / "a" / ".env").stat().st_mode) == 0o600


def test_keeps_credentials_and_configuration(tmp_path):
    write_setup(tmp_path)
    env = (tmp_path / ".env").read_text()
    (tmp_path / "gleitzeit.yaml").write_text("# mine\n")
    with pytest.raises(Exception, match="--force"):
        write_setup(tmp_path)
    written = write_setup(tmp_path, force=True)
    assert ".env" not in written and "gleitzeit.yaml" not in written
    assert (tmp_path / ".env").read_text() == env
    assert (tmp_path / "gleitzeit.yaml").read_text() == "# mine\n"


def test_cli(tmp_path):
    result = CliRunner().invoke(docker, ["init", str(tmp_path / "setup")])
    assert result.exit_code == 0, result.output
    assert "docker compose up -d --build" in result.output
