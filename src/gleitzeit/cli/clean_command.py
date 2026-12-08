"""
Clean command for Gleitzeit CLI

Removes local files of a native setup: logs and Python caches. (The Docker
setup is cleaned with docker compose itself: `docker compose down -v` removes
its containers and data volumes.)
"""

import click
import shutil
from pathlib import Path
from typing import List
from .mode_utils import detect_running_mode


@click.command()
@click.option('--logs', is_flag=True, help='Remove log files (./logs/)')
@click.option('--cache', is_flag=True, help='Remove cache files (__pycache__, .pytest_cache, ...)')
@click.option('--all', is_flag=True, help='Remove logs and cache files')
@click.option('--force', is_flag=True, help='Force removal without confirmation')
@click.option('--old-redis-logs', is_flag=True,
              help='Remove the log keys of Gleitzeit 0.5.2 and before from Redis (they expire within '
                   '48 h by themselves; safe while running)')
@click.option('--redis-url', envvar='REDIS_URL', default='redis://localhost:6379', show_default=True)
def clean(logs: bool, cache: bool, all: bool, force: bool, old_redis_logs: bool, redis_url: str):
    """
    Clean up local Gleitzeit files: logs and Python caches.

    For the Docker setup use `docker compose down -v` (removes its data).

    Examples:
        gleitzeit clean --logs        # Remove log files
        gleitzeit clean --all         # Remove logs and caches
        gleitzeit clean --all --force # ... without confirmation
    """
    if old_redis_logs:
        removed = clean_old_redis_logs(redis_url)
        click.echo(f"✅ Removed {removed} log keys of the old format from Redis")
        if not any([logs, cache, all]):
            return

    if all:
        logs = cache = True

    if not any([logs, cache]):
        click.echo("ℹ️  No cleanup options specified. Use --help to see available options.")
        return

    # Check if services are running
    mode = detect_running_mode()
    if mode and not force:
        click.echo("⚠️  Services are currently running")
        click.echo("   Stop services first: gleitzeit stop")
        click.echo("   Or use --force to clean anyway")
        return

    # Confirm cleanup
    if not force:
        items_to_clean = []
        if logs:
            items_to_clean.append("log files")
        if cache:
            items_to_clean.append("cache files")

        click.echo(f"🗑️  This will remove: {', '.join(items_to_clean)}")
        if not click.confirm("   Continue?"):
            click.echo("   Cleanup cancelled")
            return

    # Perform cleanup
    success = True

    if logs:
        success = clean_log_files() and success

    if cache:
        success = clean_cache_files() and success

    if success:
        click.echo("✅ Cleanup completed successfully")
    else:
        click.echo("⚠️  Some cleanup operations failed. Check messages above.")


def clean_old_redis_logs(redis_url: str) -> int:
    """Delete the log keys of 0.5.2 and before - `{shard:N}:log:...` (entries,
    metadata, indexes). The streams since 0.5.3 are `...:logs:...` and are not
    touched. Returns how many keys were deleted."""
    import redis
    r = redis.Redis.from_url(redis_url)
    removed, batch = 0, []
    for key in r.scan_iter(match="{shard:*}:log:*", count=5000):
        batch.append(key)
        if len(batch) >= 1000:
            removed += r.delete(*batch)
            batch = []
    if batch:
        removed += r.delete(*batch)
    return removed


def clean_log_files() -> bool:
    """Remove log files"""
    log_dir = Path("logs")

    if not log_dir.exists():
        click.echo("📁 No logs directory found")
        return True

    click.echo("🗑️  Removing log files...")

    try:
        # Count files before removal
        log_files = list(log_dir.glob("*"))
        file_count = len(log_files)

        if file_count == 0:
            click.echo("   No log files to remove")
            return True

        # Remove all files in logs directory
        for log_file in log_files:
            try:
                if log_file.is_file():
                    log_file.unlink()
                elif log_file.is_dir():
                    shutil.rmtree(log_file)
            except Exception as e:
                click.echo(f"   ✗ Failed to remove {log_file.name}: {e}")

        # Count remaining files
        remaining = len(list(log_dir.glob("*")))
        removed = file_count - remaining

        if removed > 0:
            click.echo(f"   ✓ Removed {removed} log files")

        if remaining > 0:
            click.echo(f"   ⚠️ {remaining} files could not be removed")

        return remaining == 0

    except Exception as e:
        click.echo(f"   ✗ Error removing log files: {e}")
        return False


def clean_cache_files() -> bool:
    """Remove cache files"""
    cache_locations = [
        Path("__pycache__"),
        Path(".pytest_cache"),
        Path(".mypy_cache"),
        Path(".ruff_cache"),
    ]

    # Find all __pycache__ directories
    pycache_dirs: List[Path] = []
    for root_dir in [Path("."), Path("src")]:
        if root_dir.exists():
            pycache_dirs.extend(root_dir.rglob("__pycache__"))

    all_cache_dirs = cache_locations + pycache_dirs
    existing_dirs = [d for d in all_cache_dirs if d.exists()]

    if not existing_dirs:
        click.echo("📁 No cache directories found")
        return True

    click.echo("🗑️  Removing cache files...")

    removed_count = 0
    for cache_dir in existing_dirs:
        try:
            shutil.rmtree(cache_dir)
            removed_count += 1
        except Exception as e:
            click.echo(f"   ✗ Failed to remove {cache_dir}: {e}")

    if removed_count > 0:
        click.echo(f"   ✓ Removed {removed_count} cache directories")

    # Also clean .pyc files
    pyc_files = []
    for root_dir in [Path("."), Path("src")]:
        if root_dir.exists():
            pyc_files.extend(root_dir.rglob("*.pyc"))
            pyc_files.extend(root_dir.rglob("*.pyo"))

    if pyc_files:
        pyc_removed = 0
        for pyc_file in pyc_files:
            try:
                pyc_file.unlink()
                pyc_removed += 1
            except Exception:
                pass

        if pyc_removed > 0:
            click.echo(f"   ✓ Removed {pyc_removed} compiled Python files")

    return True
