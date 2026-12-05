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
from .docker_command import docker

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


def _final_task_names(workflow: dict) -> set:
    """Names of the tasks no other task depends on (as the API lists them)."""
    tasks = workflow.get('tasks') or []
    needed = {dep for t in tasks for dep in (t.get('depends_on') or t.get('dependencies') or [])}
    named = [(t.get('name') or t.get('id')) for t in tasks]           # id: is the old spelling
    return {n for n in named if n not in needed}


def _final_task_names_at_head(graph: dict) -> set:
    """The final tasks of a run's graph (GET /workflows/{id}/graph) - map and
    loop instances excluded (their map / loop task stands for them)."""
    tasks = [t for t in graph.get('tasks') or [] if not t.get('instance_of')]
    needed = {dep for t in tasks for dep in t.get('depends_on') or []}
    return {t['name'] for t in tasks if t['name'] not in needed}


def _show_result(result) -> str:
    """A result for the terminal: a command's output as text, anything else as JSON."""
    if isinstance(result, dict) and 'stdout' in result and 'exit_code' in result:
        return result['stdout']
    if isinstance(result, dict) and isinstance(result.get('response'), str):   # LLM handlers
        return result['response'].strip()
    return result if isinstance(result, str) else json.dumps(result, indent=2, default=str)


async def _submit_files(api_url: str, files, file_format=None, wait: bool = False, timeout: int = 300,
                        show_result: bool = False):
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
                    tasks = [t if isinstance(t, dict) else t.__dict__
                             for t in await client.get_workflow_tasks(response.workflow_id)]
                    for task in tasks:
                        error = task.get('error')
                        click.echo(f"   - {task.get('name')}: {task.get('status')}"
                                   + (f"  ({str(error)[:120]})" if error else ""))
                    if show_result:
                        try:            # the graph at its latest version: tasks added while it ran too
                            final = _final_task_names_at_head(await client.get_workflow_graph(response.workflow_id))
                        except Exception:
                            final = _final_task_names(workflow)
                        for task in tasks:
                            if task.get('name') in final and task.get('status') == 'completed':
                                result = await client.get_task_result(task['task_id'], response.workflow_id)
                                click.echo(f"\n── {task.get('name')} ──\n{_show_result(result)}\n")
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
@click.option('--show-result', is_flag=True, help='Print the result of the final tasks (implies --wait)')
def submit(workflow_files, file_format, api_url, wait, timeout, show_result):
    """Submit workflow files (YAML/JSON) to a running Gleitzeit.

    \b
    Examples:
        gleitzeit submit examples/http_workflow.yaml
        gleitzeit submit --wait examples/*.yaml
        gleitzeit submit --show-result examples/claude_text_workflow.yaml
    """
    if not workflow_files:
        click.echo("❌ No workflow files given")
        sys.exit(1)
    asyncio.run(_submit_files(api_url, workflow_files, file_format, wait or show_result, timeout, show_result))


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

        from ..core.worker_registry import list_workers as list_registered
        workers = await list_registered(redis)
        if not workers:
            click.echo("No workers found")
            await redis.aclose()
            return

        click.echo("\n🔧 Registered Workers:")
        click.echo("-" * 70)
        for data in workers:
            click.echo(f"\n  Worker: {data.get('worker_id', 'unknown')}")
            click.echo(f"    Type: {data.get('worker_type', 'unknown')}")
            click.echo(f"    Host: {data.get('host', '?')}  PID: {data.get('pid', '?')}")
            click.echo(f"    Shards: {data.get('shards', '[]')}")
            click.echo(f"    Started: {data.get('started_at', '')}")

        await redis.aclose()

    asyncio.run(list_workers())


@worker.command('stop')
@click.argument('worker_id')
@click.option('--restart', is_flag=True, help='Restart it instead (gleitzeit serve starts it again)')
@click.pass_context
def worker_stop(ctx, worker_id: str, restart: bool):
    """
    Stop one worker by its exact id (see `gleitzeit worker list`).

    The worker shuts down cleanly and `gleitzeit serve` does not restart it
    (with --restart it does). Works wherever the worker runs. The API and UI
    are stopped with `gleitzeit stop`.

    \b
    Examples:
        gleitzeit worker stop timer-0
        gleitzeit worker stop task_execution-1 --restart
    """
    from ..core.worker_commands import send_worker_command

    async def send():
        redis = aioredis.from_url(ctx.obj['redis_url'])
        try:
            return await send_worker_command(redis, worker_id, "restart" if restart else "stop",
                                             "requested via the CLI")
        finally:
            await redis.aclose()

    try:
        result = asyncio.run(send())
    except (LookupError, ValueError) as e:
        raise click.ClickException(str(e))
    click.echo(f"{'Restart' if restart else 'Stop'} sent to {worker_id} "
               f"({result['worker_type']}); it acts on it within one heartbeat")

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


@cli.group()
def signal():
    """Send signals to running workflows"""
    pass


@signal.command('send')
@click.argument('workflow_id')
@click.argument('name')
@click.option('--payload', default='{}', help='JSON the waiting task receives, e.g. \'{"approved": true}\'')
@click.option('--sender', default=None, help='Who sends it (recorded)')
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True)
def signal_send(workflow_id, name, payload, sender, api_url):
    """Send signal NAME to a running workflow (a signal/wait task waits for it)."""
    from ..client import GleitzeitClient
    try:
        data = json.loads(payload)
    except ValueError as e:
        raise click.BadParameter(f"not JSON: {e}", param_hint="--payload")
    if not isinstance(data, dict):
        raise click.BadParameter("must be a JSON object", param_hint="--payload")

    async def send():
        async with GleitzeitClient(api_url) as client:
            return await client.send_signal(workflow_id, name, data, sender=sender or os.environ.get("USER"))
    try:
        result = asyncio.run(send())
    except Exception as e:
        raise click.ClickException(str(e))
    click.echo(f"✅ Signal '{name}' sent to {workflow_id}: {result.get('message')}")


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
@cli.command('token')
@click.option('--create', is_flag=True, help='Create the token file if no token is configured yet')
def token(create: bool):
    """
    Print the API token (for the UI login, curl, other machines).

    \b
    Taken from: $GLEITZEIT_API_TOKEN, `auth.token` in gleitzeit.yaml, or the
    token file ~/.gleitzeit/api_token (created by `gleitzeit serve`).
    Use it as:  curl -H "X-API-Key: $(gleitzeit token)" http://localhost:8000/...
    """
    from ..core.api_token import ensure_token, find_token

    value, source = ensure_token() if create else find_token()
    if not value:
        raise click.ClickException(
            f"No API token yet - `gleitzeit serve` creates one ({source}), or use --create")
    click.echo(value)
    click.echo(f"(from {source})", err=True)


cli.add_command(serve_unified, name='serve')
cli.add_command(logs)
cli.add_command(scale)
cli.add_command(stop)
cli.add_command(clean)
cli.add_command(ps_new, name='ps')
cli.add_command(docker)

# Add process monitoring commands
add_process_commands(cli)

# The new ps command from ps_command.py replaces this old one
# It provides better mode detection and unified Docker/native support


def main():
    """Main entry point"""
    cli(obj={})


if __name__ == '__main__':
    main()