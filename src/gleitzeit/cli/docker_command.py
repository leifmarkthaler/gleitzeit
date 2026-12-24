"""`gleitzeit docker init`: a ready Docker setup (Gleitzeit, Redis, RustFS)
for this version, installed from PyPI - no repository needed."""

import os
import secrets
import shutil
import subprocess
from importlib import resources
from pathlib import Path

import click

from .. import __version__

TEMPLATES = ("Dockerfile", "docker-compose.yml", "README.md")
VERSION_MARKER = "@GLEITZEIT_VERSION@"


def _template(name: str) -> str:
    return resources.files("gleitzeit.deploy.docker").joinpath(name).read_text()


def _default_config() -> str:
    return resources.files("gleitzeit.config").joinpath("gleitzeit.yaml.default").read_text()


def write_setup(target: Path, force: bool = False) -> list:
    """Write the Docker setup into `target`. Returns the files written.

    Existing `.env` (credentials) and `gleitzeit.yaml` (your configuration) are
    never overwritten; the other files only with force=True.
    """
    target.mkdir(parents=True, exist_ok=True)
    existing = [n for n in TEMPLATES if (target / n).exists()]
    if existing and not force:
        raise click.ClickException(
            f"{target} already has {', '.join(existing)} - use --force to replace them "
            "(.env and gleitzeit.yaml are kept)")
    written = []
    for name in TEMPLATES:
        (target / name).write_text(_template(name).replace(VERSION_MARKER, __version__))
        written.append(name)
    (target / "wheels").mkdir(exist_ok=True)
    keep = target / "wheels" / ".keep"
    if not keep.exists():
        keep.write_text("")
    if not (target / "gleitzeit.yaml").exists():
        (target / "gleitzeit.yaml").write_text(_default_config())
        written.append("gleitzeit.yaml")
    env = target / ".env"
    if not env.exists():
        # created private before anything is written into it
        fd = os.open(env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("# Archive (RustFS) credentials - generated, keep private\n"
                    f"GLEITZEIT_S3_ACCESS_KEY=gleitzeit-{secrets.token_hex(6)}\n"
                    f"GLEITZEIT_S3_SECRET_KEY={secrets.token_urlsafe(32)}\n")
        written.append(".env")
    return written


@click.group()
def docker():
    """Run Gleitzeit with Docker"""


@docker.command("init")
@click.argument("directory", default="gleitzeit-docker", type=click.Path(file_okay=False))
@click.option("--force", is_flag=True, help="Replace Dockerfile, docker-compose.yml and README.md "
                                            "(.env and gleitzeit.yaml are always kept)")
@click.option("--up", is_flag=True, help="Then build and start it (docker compose up -d --build)")
def docker_init(directory, force, up):
    """Write a Docker setup for Gleitzeit into DIRECTORY (default: ./gleitzeit-docker).

    \b
    Gleitzeit (this version, from PyPI), Redis and RustFS as the archive.
    Then:  cd DIRECTORY && docker compose up -d --build
    """
    target = Path(directory).resolve()
    written = write_setup(target, force=force)
    click.echo(f"✅ Docker setup for Gleitzeit {__version__} in {target}")
    for name in written:
        click.echo(f"   {name}")
    if not up:
        click.echo(f"\nStart it:\n   cd {directory} && docker compose up -d --build"
                   "\n   docker compose exec gleitzeit gleitzeit token    # the API token"
                   "\nUI: http://127.0.0.1:8004   API: http://127.0.0.1:8000")
        return
    if not shutil.which("docker"):
        raise click.ClickException("docker is not installed (or not in PATH)")
    click.echo("\n🐳 docker compose up -d --build ...")
    subprocess.run(["docker", "compose", "up", "-d", "--build"], cwd=target, check=True)
    click.echo("\nThe API token:  cd " + directory + " && docker compose exec gleitzeit gleitzeit token"
               "\nUI: http://127.0.0.1:8004   API: http://127.0.0.1:8000")
