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

Docker
    Not handled here - the Docker setup is stopped with
    `docker compose -f docker/docker-compose.yml down` (or `make down`).
    `gleitzeit stop` only prints that hint when the stack is running.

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
    """Stop all Gleitzeit services running natively on this machine."""
    if docker_stack_running():
        click.echo("🐳 The Docker stack is running - stop it with:")
        click.echo("   docker compose -f docker/docker-compose.yml down   (or: make down)")

    if not find_local_processes():
        click.echo("⚠️  No native Gleitzeit services running")
        _clean_registry(redis_url)
        return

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


def docker_stack_running() -> bool:
    """True if containers of the `gleitzeit` compose project are running."""
    try:
        result = subprocess.run(
            ["docker", "ps", "-q", "--filter", "label=com.docker.compose.project=gleitzeit"],
            capture_output=True, text=True, timeout=5
        )
        return result.returncode == 0 and bool(result.stdout.strip())
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def check_if_stopped() -> tuple[bool, list[str]]:
    """Check that no native Gleitzeit processes are left. Returns (ok, issues)."""
    left = find_local_processes()
    if left:
        return False, ["Still running: " + ", ".join(f"{p.label} (PID {p.pid})" for p in left)]
    return True, []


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
