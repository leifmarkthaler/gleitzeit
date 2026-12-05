"""
Mode detection utilities for Gleitzeit CLI

Detects whether services are running in Docker or native mode
to enable unified commands that work with both implementations.
"""

import subprocess
import psutil
from pathlib import Path
from typing import Optional, List, Dict


def detect_running_mode() -> Optional[str]:
    """
    Detect if services are running in Docker or native mode

    Returns:
        "docker" if Docker containers are running
        "native" if native processes are running
        None if no services are running
    """
    # Check Docker first (more definitive)
    if is_docker_running():
        return "docker"

    # Check native processes
    if is_native_running():
        return "native"

    return None


# The Docker setup (docker/docker-compose.yml, `gleitzeit docker init`) is the
# compose project "gleitzeit" (`name: gleitzeit` in both compose files).
COMPOSE_PROJECT = "gleitzeit"


def compose_command(*args: str) -> List[str]:
    """`docker compose -p gleitzeit ...` - works from any directory, without the compose file."""
    return ["docker", "compose", "-p", COMPOSE_PROJECT, *args]


def is_docker_running() -> bool:
    """Whether containers of the compose project "gleitzeit" are running"""
    try:
        result = subprocess.run(compose_command("ps", "-q"), capture_output=True, text=True, timeout=5)
        return result.returncode == 0 and bool(result.stdout.strip())
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return False


def is_native_running() -> bool:
    """Check if native processes are running"""
    try:
        # Check for gleitzeit processes
        for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
            try:
                cmdline = proc.info.get('cmdline', [])
                if not cmdline:
                    continue

                cmdline_str = ' '.join(cmdline)

                # Check for gleitzeit API, UI, or worker processes
                if 'python' in cmdline_str and 'gleitzeit' in cmdline_str:
                    if any(module in cmdline_str for module in [
                        'gleitzeit.api.main',
                        'gleitzeit.ui.api.app',
                        'gleitzeit.workers.runner'
                    ]):
                        return True

            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        return False

    except Exception:
        return False
