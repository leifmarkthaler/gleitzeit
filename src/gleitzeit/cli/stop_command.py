"""
`gleitzeit stop` - stop the Gleitzeit services running on this machine.

Native services
    Every `gleitzeit serve` process of the current user gets SIGTERM and shuts its
    workers down cleanly (it would otherwise restart them). Workers left without a
    running `serve` (e.g. after a crash) are then stopped directly, per process group.
    Anything still alive after --timeout seconds is killed.

    Processes are identified by their exact arguments (`gleitzeit serve`,
    `-m gleitzeit.workers.<module>`), never by the word "gleitzeit" appearing
    somewhere in a command line, and never by which port they listen on.

Docker services
    Containers named "gleitzeit*" are stopped via docker-compose / docker stop.

Redis
    Registry entries of *this host* whose process is gone are removed. Entries of
    other hosts (multi-machine setups) are left alone.

Examples:
    gleitzeit stop                # graceful (SIGTERM, then SIGKILL after 10s)
    gleitzeit stop --force        # SIGKILL immediately
    gleitzeit stop --timeout 30   # give services 30s to shut down
"""

import os
import subprocess
import sys
from pathlib import Path

import click

from ..core.local_services import clean_local_registry, find_local_processes, stop_local_services


@click.command()
@click.option('--force', is_flag=True, help='Kill immediately (SIGKILL) instead of graceful shutdown (SIGTERM)')
@click.option('--timeout', type=int, default=10, help='Seconds to wait for graceful shutdown before killing (default: 10)')
@click.option('--all', 'stop_all', is_flag=True, hidden=True,
              help='Deprecated: serve processes are now always stopped')
@click.option('--validate/--no-validate', default=True, help='Check that everything stopped')
@click.option('--redis-url', envvar='REDIS_URL', default='redis://localhost:6379',
              help='Redis URL for registry cleanup (also via REDIS_URL)')
def stop(force: bool, timeout: int, stop_all: bool, validate: bool, redis_url: str):
    """Stop all Gleitzeit services on this machine (native and Docker)."""
    has_docker = has_docker_containers()
    has_native = bool(find_local_processes())

    if not has_docker and not has_native:
        click.echo("⚠️  No running services detected")
        _clean_registry(redis_url)
        return

    if has_docker:
        stop_docker_services(force, timeout, stop_all)

    if has_native:
        stop_native_services(force, timeout, redis_url)

    if validate:
        sys.exit(validate_and_report_stop())


def stop_native_services(force: bool, timeout: int, redis_url: str = 'redis://localhost:6379'):
    """Stop all native Gleitzeit processes of this user on this machine."""
    click.echo("🔧 Stopping native services...")
    report = stop_local_services(timeout=timeout, force=force, echo=click.echo)

    if report.stopped:
        click.echo(f"✅ Stopped {len(report.stopped)} process(es)")
    if report.killed:
        click.echo(f"   Killed {len(report.killed)} process(es) that did not stop within {timeout}s")
    _clean_registry(redis_url)


def _clean_registry(redis_url: str):
    try:
        deleted = clean_local_registry(redis_url)
        if deleted:
            click.echo(f"   Removed {deleted} stale registry key(s) of this host")
    except Exception as e:
        click.echo(f"   ⚠️  Redis registry cleanup skipped: {e}")


def has_docker_containers() -> bool:
    """Check if any Gleitzeit Docker containers are running"""
    try:
        result = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode == 0:
            containers = result.stdout.strip().split('\n')
            return any('gleitzeit' in c.lower() for c in containers if c)
        return False
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def stop_docker_services(force: bool, timeout: int, stop_all: bool):
    """Stop Docker services"""
    click.echo("🐳 Stopping Docker services...")

    # Method 1: Stop via compose files
    # Find all compose files (including main ones and observability)
    compose_files = []

    # Check for main compose files in docker/ directory and root
    for main_file in ["docker/docker-compose.yml", "docker/docker-compose.yaml", "docker-compose.yml", "docker-compose.yaml"]:
        main_path = Path(main_file)
        if main_path.exists():
            compose_files.append(main_path)

    # Check for additional compose files in docker/ directory and root (observability, dev, prod, etc.)
    for pattern in ["docker/docker-compose.*.yml", "docker/docker-compose-*.yml", "docker-compose.*.yml", "docker-compose-*.yml"]:
        for f in Path(".").glob(pattern):
            if f not in compose_files:
                compose_files.append(f)

    # Static compose files that should NOT be deleted
    static_compose_files = {
        "docker/docker-compose.yml",
        "docker/docker-compose.yaml",
        "docker/docker-compose.observability.yml",
        "docker/docker-compose.dev.yml",
        "docker/docker-compose.prod.yml",
        "docker-compose.yml",
        "docker-compose.yaml",
        "docker-compose.observability.yml",
        "docker-compose.dev.yml",
        "docker-compose.prod.yml"
    }

    stopped_via_compose = 0
    if compose_files:
        click.echo(f"   Found {len(compose_files)} compose file(s)")
        for compose_file in compose_files:
            try:
                click.echo(f"   Stopping via {compose_file.name}...")
                cmd = ["docker-compose", "-f", str(compose_file), "down"]
                if force:
                    cmd.extend(["-t", "1"])
                else:
                    cmd.extend(["-t", str(timeout)])

                result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 5)
                if result.returncode == 0:
                    stopped_via_compose += 1
                    # Only delete dynamically generated compose files
                    if compose_file.name not in static_compose_files:
                        try:
                            compose_file.unlink()
                        except Exception:
                            pass
            except Exception as e:
                click.echo(f"   ⚠️  Error with {compose_file.name}: {e}")

    # Method 2: Stop containers directly (catches orphaned containers)
    try:
        result = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode == 0:
            containers = [c for c in result.stdout.strip().split('\n')
                         if c and 'gleitzeit' in c.lower()]

            if containers:
                click.echo(f"   Found {len(containers)} running container(s)")
                for container in containers:
                    try:
                        if force:
                            click.echo(f"   Force killing container: {container}")
                            subprocess.run(["docker", "kill", container],
                                         capture_output=True, timeout=5)
                        else:
                            click.echo(f"   Stopping container: {container}")
                            subprocess.run(["docker", "stop", "-t", str(timeout), container],
                                         capture_output=True, timeout=timeout + 5)
                    except Exception as e:
                        click.echo(f"   ⚠️  Error stopping {container}: {e}")

                click.echo(f"✅ Stopped Docker containers")
            elif stopped_via_compose == 0:
                click.echo("   No Docker containers found")
    except Exception as e:
        if stopped_via_compose == 0:
            click.echo(f"   ⚠️  Could not check for containers: {e}")


def check_if_stopped() -> tuple[bool, list[str]]:
    """Check that no Gleitzeit processes or containers are left. Returns (ok, issues)."""
    issues = []

    left = find_local_processes()
    if left:
        issues.append("Still running: " + ", ".join(f"{p.label} (PID {p.pid})" for p in left))

    try:
        result = subprocess.run(
            ["docker", "ps", "--filter", "label=gleitzeit", "--format", "{{.ID}}"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            containers = [c for c in result.stdout.strip().split('\n') if c]
            if containers:
                issues.append(f"Found {len(containers)} running containers: {containers}")
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass  # Docker not available

    return (len(issues) == 0, issues)


def validate_and_report_stop():
    """Validate stop operation and report detailed feedback"""
    success, issues = check_if_stopped()

    if success:
        click.echo("\n✅ All services stopped")
        return 0

    click.echo("\n⚠️  Stop completed with issues:")
    for issue in issues:
        click.echo(f"   - {issue}")
    click.echo("\nRun 'gleitzeit stop --force' to kill the remaining processes")
    return 1
