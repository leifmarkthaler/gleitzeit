#!/usr/bin/env python
"""
Gleitzeit CLI - Worker-based Architecture

Main command-line interface for managing workers and workflows.
"""

import sys
import os
from pathlib import Path

import click
import asyncio
import json
import subprocess
import logging
import uuid
from typing import Optional
from datetime import datetime
import redis.asyncio as aioredis
import yaml
from .. import __version__
from ..core.sharding import default_sharding
from .serve_unified import serve_unified
from .process_commands import add_process_commands
from .logs_command import logs
from .scale_command import scale
from .stop_command import stop
from .clean_command import clean
from .ps_command import ps as ps_new

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


@click.group(help=f"Gleitzeit {__version__} - Distributed Workflow Orchestration")
@click.version_option(__version__, prog_name="gleitzeit")
@click.option('--redis-url', default='redis://localhost:6379', help='Redis connection URL')
@click.pass_context
def cli(ctx, redis_url):
    ctx.ensure_object(dict)
    ctx.obj['redis_url'] = redis_url


# ============= Orchestrator Commands =============

# Removed: Use 'gleitzeit serve' instead
# Start command removed in favor of unified 'serve' command


def _load_workflow_file(path: str, file_format: Optional[str] = None) -> dict:
    """Read a workflow definition (YAML or JSON) from a local file."""
    fmt = file_format or ('json' if path.endswith('.json') else 'yaml')
    with open(path) as f:
        return json.load(f) if fmt == 'json' else yaml.safe_load(f)


async def _submit_files(api_url: str, files, file_format=None, wait: bool = False, timeout: int = 300):
    """Submit workflow files through the API (the same way the Python client does)."""
    from ..client import GleitzeitClient
    import aiohttp

    try:
        async with GleitzeitClient(api_url) as client:
            for path in files:
                try:
                    workflow = _load_workflow_file(path, file_format)
                except (OSError, ValueError, yaml.YAMLError) as e:
                    click.echo(f"❌ {path}: cannot read workflow: {e}")
                    continue
                response = await client.submit_workflow(workflow)
                click.echo(f"✅ {path} -> {response.workflow_id}")
                if wait:
                    try:
                        status = await client.wait_for_workflow(response.workflow_id, timeout=timeout)
                        click.echo(f"   status: {getattr(status, 'status', status)}")
                    except TimeoutError:
                        click.echo(f"   still running after {timeout}s")
                    for task in await client.get_workflow_tasks(response.workflow_id):
                        task = task if isinstance(task, dict) else task.__dict__
                        error = task.get('error')
                        click.echo(f"   - {task.get('name')}: {task.get('status')}"
                                   + (f"  ({str(error)[:120]})" if error else ""))
    except aiohttp.ClientConnectorError:
        click.echo(f"❌ Cannot reach the Gleitzeit API at {api_url}")
        click.echo("   Start it with: gleitzeit serve")
        sys.exit(1)


@cli.command('submit')
@click.argument('workflow_files', nargs=-1, type=click.Path(exists=True, dir_okay=False))
@click.option('--format', 'file_format', type=click.Choice(['yaml', 'json']), help='Workflow format (default: from the file extension)')
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True, help='Gleitzeit API (also via GLEITZEIT_API_URL)')
@click.option('--wait', is_flag=True, help='Wait for each workflow to finish and show its task statuses')
@click.option('--timeout', type=int, default=300, show_default=True, help='Seconds to wait with --wait')
def submit(workflow_files, file_format, api_url, wait, timeout):
    """Submit workflow files (YAML/JSON) to a running Gleitzeit.

    \b
    Examples:
        gleitzeit submit examples/http_workflow.yaml
        gleitzeit submit --wait examples/*.yaml
    """
    if not workflow_files:
        click.echo("❌ No workflow files given")
        sys.exit(1)
    asyncio.run(_submit_files(api_url, workflow_files, file_format, wait, timeout))


@cli.group()
@click.pass_context
def worker(ctx):
    """Manage individual workers"""
    pass


@worker.command('start')
@click.option('--type', 'worker_type', required=True,
              type=click.Choice(['task_execution', 'dependency', 'workflow_loader']),
              help='Type of worker to start')
@click.option('--id', 'worker_id', help='Worker ID (auto-generated if not provided)')
@click.option('--shards', help='Comma-separated shard numbers')
@click.option('--count', default=1, help='Number of workers to start')
@click.pass_context
def worker_start(ctx, worker_type, worker_id, shards, count):
    """Start worker instances directly"""
    async def run():
        from ..workers.runner import run_worker
        import uuid

        # Map worker types to classes
        worker_classes = {
            'task_execution': 'gleitzeit.workers.task_execution_worker.TaskExecutionWorker',
            'dependency': 'gleitzeit.workers.dependency_worker.DependencyWorker',
            'workflow_loader': 'gleitzeit.workers.workflow_loader_worker.WorkflowLoaderWorker'
        }

        worker_class = worker_classes[worker_type]

        if count > 1:
            # Start multiple workers
            tasks = []
            for i in range(count):
                wid = f"{worker_type}-{i}"
                args = type('Args', (), {
                    'worker_class': worker_class,
                    'worker_id': wid,
                    'worker_type': worker_type,
                    'redis_url': ctx.obj['redis_url'],
                    'shards': shards,
                    'consumer_group': f"{worker_type}-group",
                    'max_concurrent': 10,
                    'batch_size': 10,
                    'block_timeout': 5000,
                    'heartbeat_interval': 30
                })()
                tasks.append(run_worker(args))

            click.echo(f"🚀 Starting {count} {worker_type} workers...")
            await asyncio.gather(*tasks)
        else:
            # Start single worker
            wid = worker_id or f"{worker_type}-{uuid.uuid4().hex[:8]}"
            args = type('Args', (), {
                'worker_class': worker_class,
                'worker_id': wid,
                'worker_type': worker_type,
                'redis_url': ctx.obj['redis_url'],
                'shards': shards,
                'consumer_group': f"{worker_type}-group",
                'max_concurrent': 10,
                'batch_size': 10,
                'block_timeout': 5000,
                'heartbeat_interval': 30
            })()

            click.echo(f"🚀 Starting {worker_type} worker: {wid}")
            await run_worker(args)

    asyncio.run(run())


@worker.command('list')
@click.pass_context
def worker_list(ctx):
    """List all registered workers"""
    async def list_workers():
        redis = await aioredis.from_url(ctx.obj['redis_url'])

        # Find all worker registry keys
        # Worker registry is on shard 0
        pattern = b"{shard:0}:worker:registry:*"
        keys = []
        cursor = b"0"
        while cursor != b"0" or not keys:
            cursor, batch = await redis.scan(cursor, match=pattern)
            keys.extend(batch)
            if cursor == b"0":
                break

        if not keys:
            click.echo("No workers found")
            return

        click.echo("\n🔧 Registered Workers:")
        click.echo("-" * 70)

        for key in keys:
            data = await redis.hgetall(key)
            if data:
                worker_type = data.get(b"worker_type", b"unknown").decode()
                worker_id = data.get(b"worker_id", b"unknown").decode()
                state = data.get(b"state", b"unknown").decode()
                shards = data.get(b"shards", b"[]").decode()
                started = data.get(b"started_at", b"").decode()

                click.echo(f"\n  Worker: {worker_id}")
                click.echo(f"    Type: {worker_type}")
                click.echo(f"    State: {state}")
                click.echo(f"    Shards: {shards}")
                click.echo(f"    Started: {started}")

        await redis.aclose()

    asyncio.run(list_workers())


@worker.command('stop')
@click.argument('worker_name', required=True)
@click.option('--force', is_flag=True, help='Force kill immediately (SIGKILL) instead of graceful shutdown')
@click.option('--timeout', type=int, default=10, help='Timeout for graceful shutdown in seconds')
@click.pass_context
def worker_stop(ctx, worker_name: str, force: bool, timeout: int):
    """
    Stop a specific worker by name or type.

    Works for both Docker and native workers.

    \b
    Examples:
        gleitzeit worker stop worker_api              # Stop API worker
        gleitzeit worker stop task_execution          # Stop all task_execution workers
        gleitzeit worker stop worker_task_execution-1 # Stop specific worker instance
        gleitzeit worker stop api --force             # Force kill API worker

    \b
    Arguments:
        WORKER_NAME: Worker name (e.g., 'api', 'worker_api') or type (e.g., 'task_execution')
    """
    import subprocess
    import psutil
    from pathlib import Path

    stopped_count = 0

    # Normalize worker name (handle both 'api' and 'worker_api' formats)
    if not worker_name.startswith('worker_'):
        worker_search = f"worker_{worker_name}"
    else:
        worker_search = worker_name

    # Also search for the base name without 'worker_' prefix
    base_name = worker_name.replace('worker_', '')

    click.echo(f"🔍 Searching for workers matching: {worker_name}")

    # 1. Check for Docker containers
    docker_stopped = 0
    try:
        result = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode == 0:
            containers = [c for c in result.stdout.strip().split('\n') if c]
            matching_containers = [
                c for c in containers
                if worker_search.lower() in c.lower() or base_name.lower() in c.lower()
            ]

            if matching_containers:
                click.echo(f"\n🐳 Found {len(matching_containers)} Docker container(s):")
                for container in matching_containers:
                    click.echo(f"   - {container}")
                    try:
                        if force:
                            click.echo(f"   Force killing: {container}")
                            subprocess.run(["docker", "kill", container],
                                         capture_output=True, timeout=5)
                        else:
                            click.echo(f"   Stopping: {container}")
                            subprocess.run(["docker", "stop", "-t", str(timeout), container],
                                         capture_output=True, timeout=timeout + 5)
                        docker_stopped += 1
                    except Exception as e:
                        click.echo(f"   ⚠️  Error: {e}")
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass  # Docker not available

    # 2. Check for native processes
    native_stopped = 0
    processes_to_stop = []

    for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
        try:
            cmdline = proc.info.get('cmdline', [])
            if not cmdline:
                continue

            cmdline_str = ' '.join(cmdline)

            # Check if it's a matching gleitzeit worker process
            if 'python' in cmdline_str and 'gleitzeit.workers.runner' in cmdline_str:
                # Check if worker name matches in the command line
                if (worker_search.lower() in cmdline_str.lower() or
                    base_name.lower() in cmdline_str.lower()):
                    processes_to_stop.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    if processes_to_stop:
        click.echo(f"\n🔧 Found {len(processes_to_stop)} native process(es):")
        for proc in processes_to_stop:
            click.echo(f"   - PID {proc.pid}")
            try:
                if force:
                    click.echo(f"   Force killing PID {proc.pid}")
                    proc.kill()
                else:
                    click.echo(f"   Terminating PID {proc.pid}")
                    proc.terminate()
                native_stopped += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
                click.echo(f"   ⚠️  Error: {e}")

        # Wait for graceful shutdown if not forcing
        if not force and processes_to_stop:
            click.echo(f"\n⏳ Waiting up to {timeout}s for graceful shutdown...")
            gone, alive = psutil.wait_procs(processes_to_stop, timeout=timeout)

            if alive:
                click.echo(f"   {len(alive)} process(es) still running, force killing...")
                for proc in alive:
                    try:
                        proc.kill()
                        click.echo(f"   Force killed PID {proc.pid}")
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass

    # 3. Clean up Redis registry for stopped workers
    if native_stopped > 0 or docker_stopped > 0:
        try:
            import redis
            r = redis.Redis(host='localhost', port=6379, decode_responses=True)

            cleaned = 0
            # Scan for all worker registry keys
            for key in r.scan_iter(match="{shard:0}:worker:registry:*"):
                try:
                    # Get worker info
                    worker_data = r.hgetall(key)
                    if not worker_data:
                        continue

                    worker_id = worker_data.get('worker_id', '')
                    worker_type = worker_data.get('worker_type', '')
                    pid_str = worker_data.get('pid', '')

                    # Check if this worker matches our search
                    matches = (worker_search.lower() in worker_id.lower() or
                              worker_search.lower() in worker_type.lower() or
                              base_name.lower() in worker_type.lower())

                    if not matches:
                        continue

                    # Check if the process is still running
                    process_dead = True
                    if pid_str:
                        try:
                            pid = int(pid_str)
                            psutil.Process(pid)  # Will raise NoSuchProcess if dead
                            process_dead = False  # Process still alive
                        except (psutil.NoSuchProcess, ValueError, OverflowError):
                            process_dead = True

                    # Only clean up if process is confirmed dead
                    if process_dead:
                        r.delete(key)
                        cleaned += 1
                        click.echo(f"   Cleaned registry: {worker_id}")

                except Exception as e:
                    # Skip individual key errors but continue cleanup
                    continue

            if cleaned > 0:
                click.echo(f"✅ Cleaned {cleaned} registry entry(ies)")

        except Exception as e:
            click.echo(f"⚠️  Registry cleanup failed: {e}")

    # Summary
    stopped_count = docker_stopped + native_stopped
    if stopped_count > 0:
        click.echo(f"\n✅ Stopped {stopped_count} worker(s)")
        if docker_stopped > 0:
            click.echo(f"   - Docker: {docker_stopped}")
        if native_stopped > 0:
            click.echo(f"   - Native: {native_stopped}")
    else:
        click.echo(f"\n⚠️  No workers found matching: {worker_name}")
        click.echo("   Use 'gleitzeit worker list' to see available workers")
        click.echo("   Use 'gleitzeit ps' to see all services")


# ============= Workflow Commands =============

@cli.group()
@click.pass_context
def workflow(ctx):
    """Manage workflows"""
    pass


@workflow.command('submit')
@click.argument('workflow_file', type=click.Path(exists=True, dir_okay=False))
@click.option('--format', 'file_format', type=click.Choice(['yaml', 'json']))
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True)
@click.option('--wait', is_flag=True, help='Wait for the workflow to finish')
def workflow_submit(workflow_file, file_format, api_url, wait):
    """Submit a workflow file (same as `gleitzeit submit`)."""
    asyncio.run(_submit_files(api_url, [workflow_file], file_format, wait))


@workflow.command('status')
@click.argument('workflow_id')
@click.pass_context
def workflow_status(ctx, workflow_id):
    """Check workflow status"""
    async def check():
        redis = await aioredis.from_url(ctx.obj['redis_url'])

        # Get workflow data first to check if workflow exists
        workflow_data = await redis.hget(
            default_sharding.get_workflow_key("data", workflow_id).encode(),
            b"workflow"
        )

        if not workflow_data:
            click.echo(f"❌ Workflow not found: {workflow_id}")
            await redis.aclose()
            return

        # Parse workflow data
        data = json.loads(workflow_data)

        # Get workflow status
        status_data = await redis.hgetall(default_sharding.get_workflow_key("status", workflow_id).encode())

        # Display workflow info
        click.echo(f"\n📋 Workflow: {workflow_id}")
        click.echo("-" * 50)
        click.echo(f"  Name: {data.get('name', 'N/A')}")
        click.echo(f"  Tasks: {len(data.get('tasks', []))}")

        # Display status if available
        if status_data:
            click.echo("\n  Status:")
            for key, value in status_data.items():
                k = key.decode()
                v = value.decode()
                click.echo(f"    {k}: {v}")
        else:
            click.echo("\n  Status: No status data available (workflow may be completed)")

        await redis.aclose()

    asyncio.run(check())


@workflow.command('list')
@click.option('--limit', default=10, help='Number of workflows to show')
@click.pass_context
def workflow_list(ctx, limit):
    """List recent workflows"""
    async def list_workflows():
        redis = await aioredis.from_url(ctx.obj['redis_url'])

        # Find workflow state keys (consolidated)
        # For listing workflows, we need to scan all shards
        pattern = b"*:workflow:state:*"
        keys = []
        cursor = b"0"
        while cursor != b"0" or not keys:
            cursor, batch = await redis.scan(cursor, match=pattern, count=limit)
            keys.extend(batch)
            if len(keys) >= limit or cursor == b"0":
                break

        if not keys:
            click.echo("No workflows found")
            return

        click.echo("\n📚 Recent Workflows:")
        click.echo("-" * 70)

        for key in keys[:limit]:
            workflow_id = key.decode().split(':')[-1]
            status_data = await redis.hgetall(key)

            if status_data:
                status = status_data.get(b"status", b"unknown").decode()
                total = status_data.get(b"total_tasks", b"0").decode()
                completed = status_data.get(b"completed_tasks", b"0").decode()

                # Get workflow name
                workflow_data = await redis.hget(
                    default_sharding.get_workflow_key("data", workflow_id).encode(),
                    b"workflow"
                )
                name = "N/A"
                if workflow_data:
                    data = json.loads(workflow_data)
                    name = data.get('name', 'N/A')

                click.echo(f"\n  {workflow_id}")
                click.echo(f"    Name: {name}")
                click.echo(f"    Status: {status}")
                click.echo(f"    Progress: {completed}/{total} tasks")

        await redis.aclose()

    asyncio.run(list_workflows())


# ============= Admin Commands =============

@cli.group()
@click.pass_context
def admin(ctx):
    """Administrative commands"""
    pass


@admin.command('clear-streams')
@click.option('--confirm', is_flag=True, help='Confirm stream clearing')
@click.pass_context
def clear_streams(ctx, confirm):
    """Clear all Redis streams (WARNING: destructive)"""
    if not confirm:
        click.echo("⚠️  This will clear all streams! Use --confirm to proceed")
        return

    async def clear():
        redis = await aioredis.from_url(ctx.obj['redis_url'])

        # Find all stream keys
        patterns = [
            b"task:*",
            b"workflow:*",
            b"dependency:*"
        ]

        total_deleted = 0
        for pattern in patterns:
            cursor = b"0"
            while True:
                cursor, keys = await redis.scan(cursor, match=pattern)
                if keys:
                    await redis.delete(*keys)
                    total_deleted += len(keys)
                if cursor == b"0":
                    break

        click.echo(f"✅ Cleared {total_deleted} stream keys")
        await redis.aclose()

    asyncio.run(clear())


@admin.command('metrics')
@click.pass_context
def show_metrics(ctx):
    """Show system metrics"""
    async def metrics():
        redis = await aioredis.from_url(ctx.obj['redis_url'])

        # Count streams by type
        stream_counts = {}
        for base in ['task:ready', 'task:completed', 'workflow:submitted']:
            total = 0
            for shard in range(16):
                length = await redis.xlen(f"{base}:{shard}".encode())
                total += length
            stream_counts[base] = total

        click.echo("\n📊 System Metrics:")
        click.echo("-" * 50)
        click.echo("\nStream Depths:")
        for stream, count in stream_counts.items():
            click.echo(f"  {stream}: {count}")

        # Worker metrics
        pattern = b"worker:metrics:*"
        cursor = b"0"
        keys = []
        while cursor != b"0" or not keys:
            cursor, batch = await redis.scan(cursor, match=pattern)
            keys.extend(batch)
            if cursor == b"0":
                break

        total_processed = 0
        total_failed = 0
        for key in keys:
            metrics = await redis.hgetall(key)
            if metrics:
                processed = int(metrics.get(b"processed", b"0").decode())
                failed = int(metrics.get(b"failed", b"0").decode())
                total_processed += processed
                total_failed += failed

        click.echo("\nWorker Totals:")
        click.echo(f"  Tasks Processed: {total_processed}")
        click.echo(f"  Tasks Failed: {total_failed}")

        if total_processed > 0:
            success_rate = ((total_processed - total_failed) / total_processed) * 100
            click.echo(f"  Success Rate: {success_rate:.1f}%")

        await redis.aclose()

    asyncio.run(metrics())


# `gleitzeit serve` (native supervisor; Docker runs the same command in a container)
cli.add_command(serve_unified, name='serve')
cli.add_command(logs)
cli.add_command(scale)
cli.add_command(stop)
cli.add_command(clean)
cli.add_command(ps_new, name='ps')

# Add process monitoring commands
add_process_commands(cli)

# The new ps command from ps_command.py replaces this old one
# It provides better mode detection and unified Docker/native support


def main():
    """Main entry point"""
    cli(obj={})


if __name__ == '__main__':
    main()