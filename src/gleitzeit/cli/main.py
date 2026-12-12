#!/usr/bin/env python
"""
Gleitzeit CLI - Worker-based Architecture

Main command-line interface for managing workers and workflows.
"""

import sys
import os

import click
import asyncio
import json
import logging
from typing import Optional
import redis.asyncio as aioredis
import yaml
from .. import __version__
from .serve_unified import serve_unified
from .logs_command import logs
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
@click.option('--redis-url', envvar='REDIS_URL', default='redis://localhost:6379',
              help='Redis connection URL (also via REDIS_URL)')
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
    return {t.get('name') for t in tasks if t.get('name') not in needed}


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
                        if getattr(status, 'error', None):      # e.g. the definition was invalid
                            click.echo(f"   error:  {status.error}")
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
        gleitzeit submit examples/yaml/http.yaml
        gleitzeit submit --wait examples/*.yaml
        gleitzeit submit --show-result examples/yaml/claude_text.yaml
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


@worker.command('list')
@click.pass_context
def worker_list(ctx):
    """List all registered workers"""
    async def list_workers():
        redis = await aioredis.from_url(ctx.obj['redis_url'])

        from ..core.worker_registry import list_workers as list_registered, frozen_workers
        workers = await list_registered(redis)
        frozen = {w.get("worker_id"): w for w in await frozen_workers(redis, workers)}
        workers += [w for w in frozen.values() if w.get("registered") == "no"]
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
            if data.get('worker_id') in frozen:
                click.echo(f"    Status: frozen - stopped by a signal, runs nothing "
                           f"(resume: kill -CONT {data.get('pid', '?')})")
            elif data.get('frozen_task_processes'):
                click.echo(f"    Status: running - task process(es) frozen: PID {data['frozen_task_processes']}")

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


def _run_action(workflow_ids, api_url, call, done) -> None:
    """Call `call(client, id)` for each run; report each; exit 1 if any failed."""
    from ..client import GleitzeitClient

    async def act():
        failed = 0
        async with GleitzeitClient(api_url) as client:
            for wid in workflow_ids:
                try:
                    click.echo(done(wid, await call(client, wid)))
                except Exception as e:
                    failed += 1
                    text = str(getattr(e, "message", "") or e).removeprefix("Client error: ")
                    click.echo(f"❌ {wid}: {text}", err=True)
        return failed
    if asyncio.run(act()):
        raise SystemExit(1)


@workflow.command('cancel')
@click.argument('workflow_ids', nargs=-1, required=True)
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True)
def workflow_cancel(workflow_ids, api_url):
    """Cancel running workflows: their open tasks are cancelled, running tasks stopped.
    A finished workflow stays as it ended."""
    _run_action(workflow_ids, api_url, lambda c, wid: c.cancel_workflow(wid),
                lambda wid, r: f"🛑 {wid}: cancelled ({r.get('tasks_cancelled', 0)} open task(s))")


@workflow.command('pause')
@click.argument('workflow_ids', nargs=-1, required=True)
@click.option('--reason', default=None, help='Why (recorded)')
@click.option('--by', default=None, help='Who pauses it (recorded; default: $USER)')
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True)
def workflow_pause(workflow_ids, reason, by, api_url):
    """Pause running workflows: no new task starts until `workflow resume`.
    Tasks running now finish; timers keep running, signals are received."""
    who = by or os.environ.get("USER")
    _run_action(workflow_ids, api_url, lambda c, wid: c.pause_workflow(wid, reason=reason, by=who),
                lambda wid, r: f"⏸  {wid}: {r.get('message')}")


@workflow.command('resume')
@click.argument('workflow_ids', nargs=-1, required=True)
@click.option('--by', default=None, help='Who resumes it (recorded; default: $USER)')
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True)
def workflow_resume(workflow_ids, by, api_url):
    """Resume paused workflows: tasks that became ready meanwhile start.
    (A failed workflow is run again with POST /workflows/{id}/retry - client.retry_workflow.)"""
    who = by or os.environ.get("USER")
    _run_action(workflow_ids, api_url, lambda c, wid: c.resume_workflow(wid, by=who),
                lambda wid, r: f"▶️  {wid}: resumed" + (f" ({r['parked_tasks_sent']} parked task(s) sent again)"
                                                      if r.get("parked_tasks_sent") else ""))


def _local_time(value: Optional[str]) -> Optional[str]:
    """A time given on the command line (no zone: this machine's local time) as ISO 8601 with its zone."""
    if not value:
        return None
    from datetime import datetime
    try:
        t = datetime.fromisoformat(value)
    except ValueError:
        raise click.BadParameter(f"not a time: {value!r} (e.g. 2026-12-09T04:30 or 2026-12-09)")
    return (t if t.tzinfo else t.astimezone()).isoformat()


def _hours(value: Optional[str]) -> Optional[float]:
    """'90m', '12h', '7d' (or plain hours) -> hours."""
    if not value:
        return None
    unit = {"m": 1 / 60, "h": 1, "d": 24}.get(value[-1].lower())
    try:
        return float(value[:-1]) * unit if unit else float(value)
    except ValueError:
        raise click.BadParameter(f"not a duration: {value!r} (e.g. 90m, 12h, 7d)")


@workflow.command('archive')
@click.argument('workflow_ids', nargs=-1)
@click.option('--finished-after', help='Runs finished at or after this time (local time, e.g. 2026-12-09T01:55)')
@click.option('--finished-before', help='Runs finished at or before this time (local time)')
@click.option('--older-than', help='Runs finished at least this long ago (90m, 12h, 7d)')
@click.option('--status', 'statuses', multiple=True,
              help="Only runs with this final status (repeatable; 'failed' includes cancelled)")
@click.option('--all', 'all_finished', is_flag=True, help='Every finished run')
@click.option('--dry-run', is_flag=True, help='Only show which runs would be archived')
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True)
def workflow_archive(workflow_ids, finished_after, finished_before, older_than, statuses, all_finished, dry_run,
                     api_url):
    """Archive finished runs now, instead of after archive.keep_in_redis_days:
    each is written to the archive, read back, then removed from Redis. They
    stay readable (API, UI, replay). Running runs are never archived.

    \b
      gleitzeit workflow archive workflow-1234...
      gleitzeit workflow archive --finished-after 2026-12-09T01:55 --finished-before 2026-12-09T04:40
      gleitzeit workflow archive --older-than 2d --dry-run
    """
    from ..client import GleitzeitClient
    selection = dict(finished_after=_local_time(finished_after), finished_before=_local_time(finished_before),
                     older_than_hours=_hours(older_than), status=list(statuses) or None, all_finished=all_finished)
    if not workflow_ids and not any(v for v in selection.values()):
        raise click.UsageError("Name runs, or select them: --finished-after/--finished-before/--older-than/"
                               "--status, or --all")
    ids = list(workflow_ids) or None

    async def act():
        archived, skipped, failed = 0, {}, {}
        async with GleitzeitClient(api_url) as client:
            if dry_run:
                r = await client.archive_workflows(ids, dry_run=True, limit=1000, **selection)
                for wid in r["workflow_ids"]:
                    click.echo(wid)
                more = f" (the first {len(r['workflow_ids'])} shown)" if r["remaining"] else ""
                click.echo(f"{r['selected']} run(s) would be archived{more}", err=True)
                return 0
            chunks = [ids[i:i + 100] for i in range(0, len(ids), 100)] if ids else None
            while True:
                r = await client.archive_workflows(chunks.pop(0) if chunks else None, limit=100, **selection)
                archived += len(r["archived"])
                skipped.update(r["skipped"])
                failed.update(r["failed"])
                left = sum(map(len, chunks)) if ids else r["remaining"]
                if r["archived"]:
                    click.echo(f"📦 {archived} archived, {left} left", err=True)
                if (not chunks) if ids else (not r["remaining"] or not r["archived"]):
                    break
        for wid, why in skipped.items():
            click.echo(f"⏭️  {wid}: {why}", err=True)
        for wid, error in failed.items():
            click.echo(f"❌ {wid}: {error} (it stays in Redis)", err=True)
        click.echo(f"📦 {archived} run(s) archived" + (f", {len(skipped)} skipped" if skipped else "")
                   + (f", {len(failed)} failed" if failed else ""))
        return 1 if failed else 0
    try:
        code = asyncio.run(act())
    except Exception as e:
        raise click.ClickException(str(getattr(e, "message", "") or e).removeprefix("Client error: "))
    if code:
        raise SystemExit(code)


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


def _state_text(state: dict, key: str) -> str:
    v = state.get(key)
    return "" if v is None else str(v)


@workflow.command('replay')
@click.argument('workflow_id')
@click.option('--from-task', help='Run this task and everything after it again (forced)')
@click.option('--version', 'version', help="Start from this version of the run's history (a number, or head)")
@click.option('--workflow', 'workflow_file', type=click.Path(exists=True), help='A corrected definition (YAML or JSON)')
@click.option('--reuse-items', is_flag=True,
              help='Map / loop items of forced tasks are reused when their input is the same (default: they run)')
@click.option('--wait', is_flag=True, help='Wait until the replay finishes')
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True)
def workflow_replay(workflow_id, from_task, version, workflow_file, reuse_items, wait, api_url):
    """Replay a finished run as a new run linked to it. Only what receives a
    different input runs again (docs/features/replay.md); the original is not
    changed. Prints what is scheduled to run, what may run (decided by its
    recorded input) and what is reused - read the first two before replaying
    a workflow with side effects.

    \b
      gleitzeit workflow replay workflow-41c0...
      gleitzeit workflow replay workflow-41c0... --workflow fixed.yaml
      gleitzeit workflow replay workflow-41c0... --from-task fetch --wait
      gleitzeit workflow replay workflow-41c0... --version head
    """
    from ..client import GleitzeitClient
    if version is not None and version != "head":
        try:
            version = int(version)
        except ValueError:
            raise click.BadParameter("a number, or head", param_hint="--version")
    definition = _load_workflow_file(workflow_file) if workflow_file else None

    async def act():
        async with GleitzeitClient(api_url) as client:
            r = await client.replay_workflow(workflow_id, from_task=from_task, workflow=definition, version=version,
                                             reuse_items=reuse_items)
            new = r["workflow_id"]
            click.echo(f"🔁 {new}: replay of {workflow_id} from version {r.get('version', 0)}")
            if r.get("changed") or r.get("added") or r.get("removed"):
                click.echo("   definition: " + "; ".join(f"{k} {', '.join(r[k])}" for k in ("changed", "added", "removed")
                                                          if r.get(k)))
            click.echo(f"   scheduled to run ({len(r['rerun'])}): {', '.join(r['rerun']) or '-'}")
            click.echo(f"   may run, by recorded input ({len(r.get('check', []))}): {', '.join(r.get('check', [])) or '-'}")
            click.echo(f"   reused ({len(r['reused'])}): {', '.join(r['reused']) or '-'}")
            if wait:
                status = await client.wait_for_workflow(new)
                final = getattr(status, "status", status)
                click.echo(f"   finished: {final}  (compare: gleitzeit diff {new})")
                return final
            return None
    try:
        final = asyncio.run(act())
    except Exception as e:
        raise click.ClickException(str(getattr(e, "message", "") or e).removeprefix("Client error: "))
    from ..core.statuses import WORKFLOW_SUCCEEDED
    if final is not None and final not in WORKFLOW_SUCCEEDED:
        raise SystemExit(1)


@workflow.command('status')
@click.argument('workflow_id')
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True)
def workflow_status(workflow_id, api_url):
    """Show a workflow: status, times, and each task (live or archived)."""
    from ..client import GleitzeitClient

    async def show():
        async with GleitzeitClient(api_url) as client:
            info = await client.get_workflow(workflow_id)
            tasks = [t if isinstance(t, dict) else t.__dict__ for t in await client.get_workflow_tasks(workflow_id)]
            try:
                versions = await client.get_workflow_history(workflow_id)
            except Exception:
                versions = []
        state = info.get("state") or {}
        click.echo(f"\n📋 {state.get('name') or 'workflow'}  ({workflow_id})")
        click.echo(f"   status:    {state.get('status', 'unknown')}" + ("  (archived)" if info.get("archived") else ""))
        if state.get("error"):          # the run's own error, e.g. an invalid definition
            click.echo(f"   error:     {state['error']}")
        for label, key in (("submitted", "submitted_at"), ("finished", "completed_at")):
            if _state_text(state, key):
                click.echo(f"   {label + ':':10} {_state_text(state, key)[:19].replace('T', ' ')}")
        click.echo(f"   tasks:     {state.get('completed_tasks', 0)}/{state.get('total_tasks', len(tasks))} completed"
                   + "".join(f", {state[k]} {k.replace('_tasks', '')}" for k in
                             ("failed_tasks", "skipped_tasks", "blocked_tasks", "cancelled_tasks")
                             if str(state.get(k, "0")) not in ("0", "")))
        if len(versions) > 1:
            click.echo(f"   versions:  {len(versions)} (tasks added while it ran - see its History in the UI)")
        for task in sorted(tasks, key=lambda t: str(t.get("name"))):
            error = task.get("error") or task.get("blocked_reason") or task.get("skipped_reason") or ""
            click.echo(f"   - {task.get('name')}: {task.get('status')}" + (f"  ({str(error)[:120]})" if error else ""))

    try:
        asyncio.run(show())
    except Exception as e:
        raise click.ClickException(str(e))


@workflow.command('list')
@click.option('--limit', default=10, help='Number of workflows to show')
@click.option('--status', 'status_filter', default=None, help='Only workflows with this status')
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True)
def workflow_list(limit, status_filter, api_url):
    """List recent workflows, newest first (live and archived)."""
    from ..client import GleitzeitClient

    async def show():
        async with GleitzeitClient(api_url) as client:
            return await client.list_workflows(limit=limit, status=status_filter, full_data=True)
    try:
        runs = asyncio.run(show())
    except Exception as e:
        raise click.ClickException(str(e))
    if not runs:
        click.echo("No workflows found")
        return
    for run in runs:
        state = run.get("status") if isinstance(run.get("status"), dict) else run
        status = state.get("status", "unknown")
        when = _state_text(state, "submitted_at")[:19].replace("T", " ")
        click.echo(f"{when:19}  {status:24} {state.get('completed_tasks', '?')}/{state.get('total_tasks', '?'):<4} "
                   f"{state.get('name') or run.get('name') or '':30} {run.get('workflow_id')}")


# `gleitzeit serve` (native supervisor; Docker runs the same command in a container)
CLASS_LABEL = {"only_in_a": "only in A", "only_in_b": "only in B", "local_modification": "definition changed",
               "external_input_change": "a file it read changed", "propagated": "upstream changed",
               "unexplained": "same recorded input, different output", "status_only": "status only",
               "files_only": "written files only", "incomplete": "not finished - unknown"}


def _diff_text(d: dict) -> str:
    """The comparison as text: roots first, then the other differences."""
    a, b = d["a"], d["b"]
    state = "complete" if d["comparison_complete"] else "incomplete"
    lines = [f"A {a['workflow_id']} ({a['status']}, {a['source']})",
             f"B {b['workflow_id']} ({b['status']}, {b['source']})",
             f"scope {d['scope']} - {state} - {d['outcome']}"]
    run = d["run"]
    lines.append("run: " + ", ".join(f"{x} {'differs' if run[x]['differs'] else 'same' if run[x]['differs'] is False else 'unknown'}"
                                     for x in ("status", "result", "checks")))
    tasks = {t["key"]: t for t in d["tasks"]}

    def line(t):
        why = CLASS_LABEL.get(t["classification"], t["classification"])
        if t.get("definition_changes"):
            why += f" ({', '.join(t['definition_changes'])})"
        elif t.get("changed_upstream"):
            why += f": {', '.join(t['changed_upstream'])}"
        mark = " (ignored)" if t["key"] in d["summary"]["ignored"] else ""
        return f"  {t['key']:<24} {why}{mark}"
    roots = [tasks[k] for k in d["roots"] if k in tasks]
    if roots:
        lines += ["", "Root divergences:"] + [line(t) for t in roots]
    rest = [t for t in d["tasks"] if t["key"] not in d["roots"] and t["classification"] != "same"]
    if rest:
        lines += ["", "Other differences:"] + [line(t) for t in rest]
    counts = d["summary"]["counts"]
    lines += ["", f"{d['summary']['tasks']} tasks: " + ", ".join(f"{n} {c}" for c, n in counts.items())
              + (f"; {d['summary']['reused']} reused" if d["summary"]["reused"] else "")]
    return "\n".join(lines)


@cli.command('diff')
@click.argument('run_a')
@click.argument('run_b', required=False)
@click.option('--scope', type=click.Choice(['result', 'checks', 'outputs', 'all']), default='outputs',
              show_default=True, help='Which differences count for the outcome and the exit code')
@click.option('--ignore', 'ignore', multiple=True,
              help="Leave tasks out by name (repeatable; * and ? are wildcards, brackets literal: 'fetch[*]')")
@click.option('--all', 'show_all', is_flag=True, help='List every task, not only those that differ')
@click.option('--task', 'task_key', help='Show the values of one task in both runs and how they differ')
@click.option('--json', 'as_json', is_flag=True, help='The comparison as JSON')
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True)
def diff(run_a, run_b, scope, ignore, show_all, task_key, as_json, api_url):
    """Compare two runs task by task - live or archived. With one run: it
    against the run it replays. Exit code: 0 the same (in --scope), 1
    different, 2 inconclusive or an error.

    \b
      gleitzeit diff workflow-41c0 workflow-9f2a
      gleitzeit diff workflow-9f2a                  # a replay against its original
      gleitzeit diff A B --scope result --ignore 'fetch[*]'
      gleitzeit diff A B --task summarize
    """
    import json as _json
    from ..client import GleitzeitClient

    async def act():
        async with GleitzeitClient(api_url) as client:
            a, b = run_a, run_b
            if b is None:
                ancestors = (await client.get_lineage(run_a)).get("ancestors") or []
                if not ancestors:
                    raise click.UsageError(f"{run_a} is not a replay - name the run to compare it with")
                a, b = ancestors[-1]["workflow_id"], run_a
            if task_key:
                return await client.diff_task(a, b, task_key), None
            d = await client.diff_runs(a, b, scope=scope, ignore=list(ignore), only_changed=not show_all)
            return d, d["exit_code"]
    try:
        result, code = asyncio.run(act())
    except click.UsageError:
        raise
    except Exception as e:
        click.echo(f"❌ {str(getattr(e, 'message', '') or e).removeprefix('Client error: ')}", err=True)
        raise SystemExit(2)
    if as_json or task_key:
        if task_key and not as_json:
            click.echo(_task_diff_text(result))
        else:
            click.echo(_json.dumps(result, indent=2, ensure_ascii=False))
    else:
        click.echo(_diff_text(result))
    raise SystemExit(code or 0)


def _task_diff_text(t: dict) -> str:
    lines = [f"Task {t['key']}"]
    for side in ("a", "b"):
        v = t.get(side) or {}
        out = v.get("output") or {}
        lines.append(f"  {side.upper()}: {v.get('status', v.get('state'))}, output {out.get('state')}"
                     + (f" {out['digest'][:19]}" if out.get("digest") else "")
                     + (f", error: {v['error']}" if v.get("error") else ""))
    d = t.get("diff")
    if d and d["kind"] == "text":
        lines += ["", d["diff"] or "(same text)"] + (["... (cut)"] if d["truncated"] else [])
    elif d:
        for p in d["paths"]:
            lines.append(f"  {p['change']:<8} {p['path']}: "
                         + (f"{p.get('a')!r} -> {p.get('b')!r}" if p["change"] == "changed"
                            else repr(p.get('b') if p["change"] == "added" else p.get('a')))[:200])
        if not d["paths"]:
            lines.append("  (same value)")
    return "\n".join(lines)


@cli.command('export')
@click.argument('workflow_id')
@click.option('--format', 'fmt', type=click.Choice(['prov-json', 'prov-n', 'prov-jsonld', 'prov-o', 'ro-crate']),
              default='prov-json', show_default=True,
              help='A W3C PROV format, or ro-crate: a Workflow Run RO-Crate (a zip, for research repositories)')
@click.option('--license', 'license_', help='ro-crate: its license - a URL (https://spdx.org/licenses/...) or a text')
@click.option('--profile', type=click.Choice(['metadata', 'full', 'redacted']), default='metadata', show_default=True,
              help='metadata: the structure - names as pseudonyms, digests keyed, no values or texts; '
                   'full: everything recorded; redacted: full under --redaction rules')
@click.option('--redaction', 'redaction_file', type=click.Path(exists=True, dir_okay=False),
              help='The redacted profile\'s rules (YAML or JSON): fields, remove_fields, patterns, '
                   'withhold_files, keep_binary_files - docs/features/export.md')
@click.option('--key-file', type=click.Path(exists=True, dir_okay=False),
              help='A key of your own (its bytes, at least 16): exports under one key are comparable '
                   '(default: a fresh key per export)')
@click.option('--out', '-o', 'out', type=click.Path(dir_okay=False), help='Write to this file (default: stdout)')
@click.option('--validate', 'do_validate', is_flag=True,
              help='Also check it formally (PROV-CONSTRAINTS) with the local validator container')
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True)
def export_cmd(workflow_id, fmt, profile, key_file, license_, out, do_validate, api_url, redaction_file=None):
    """A run as W3C PROV - reconstructed from its records, live or archived
    (docs/features/export.md).

    \b
      gleitzeit export workflow-41c0... > run.prov.json
      gleitzeit export workflow-41c0... --format prov-n --profile full -o run.provn
      gleitzeit export workflow-41c0... --key-file experiment.key -o run.json
      gleitzeit export workflow-41c0... --format ro-crate --license https://spdx.org/licenses/CC-BY-4.0
    """
    if do_validate and fmt not in ("prov-json", "prov-n", "ro-crate"):
        raise click.UsageError("--validate checks prov-json, prov-n or the PROV document of an ro-crate")
    from ..client import GleitzeitClient
    key = open(key_file, "rb").read() if key_file else None
    if (profile == "redacted") != bool(redaction_file):
        raise click.UsageError("--profile redacted and --redaction go together")
    redaction = None
    if redaction_file:
        import yaml
        from ..core.redaction import Rules
        with open(redaction_file, encoding="utf-8") as f:
            redaction = yaml.safe_load(f)
        try:
            Rules(redaction)                                  # checked here, before anything is sent
        except ValueError as e:
            raise click.UsageError(str(e))

    async def act():
        async with GleitzeitClient(api_url) as client:
            return await client.export_run(workflow_id, format=fmt, profile=profile, key=key, license=license_,
                                           redaction=redaction)
    try:
        data = asyncio.run(act())
    except Exception as e:
        raise click.ClickException(str(getattr(e, "message", "") or e).removeprefix("Client error: "))
    if fmt == "ro-crate" and not out:                        # a zip does not go to a terminal
        shown = workflow_id
        if profile != "full":                                # the run's id as the crate names it (keyed)
            import io
            import zipfile
            try:
                meta = json.loads(zipfile.ZipFile(io.BytesIO(data)).read("ro-crate-metadata.json"))
                root = next(e for e in meta["@graph"] if e.get("@id") == "./")
                shown = root["identifier"].rsplit(":", 1)[-1]
            except Exception:
                shown = "run"
        out = f"{shown}.{profile}.crate.zip"
    code = 0
    if do_validate:                                          # the exported document - after its profile
        if fmt == "ro-crate":
            import io
            import zipfile
            document, doc_fmt = zipfile.ZipFile(io.BytesIO(data)).read("provenance.json"), "prov-json"
        else:
            document, doc_fmt = data, fmt
        code = _report_validation(document, doc_fmt)
    if out:
        with open(out, "wb") as f:
            f.write(data)
        click.echo(f"📄 {out} ({len(data)} bytes, {fmt}, profile {profile})", err=True)
    else:
        click.echo(data.decode("utf-8"), nl=False)
    if code:
        raise SystemExit(code)


def _report_validation(document: bytes, fmt: str) -> int:
    """Validate, say the outcome on stderr; the exit code: 0 valid, 1 invalid, 2 not checked."""
    from ..core.provvalidate import validate
    result = validate(document, fmt)
    outcome = result["outcome"]
    if outcome == "valid":
        click.echo(f"✅ valid PROV ({result.get('validator')}) - {result.get('note')}", err=True)
        return 0
    if outcome == "invalid":
        click.echo(f"❌ not valid PROV: {'; '.join(result.get('problems') or [])} ({result.get('validator')})", err=True)
        return 1
    if outcome == "unavailable":
        click.echo(f"⚠️  not validated - {result['reason']}: {result['how']}", err=True)
        return 2
    click.echo(f"⚠️  not validated - the validator failed: {result.get('error')}", err=True)
    return 2


@cli.group()
def prov():
    """W3C PROV documents (docs/features/export.md)"""


@prov.command('validate')
@click.argument('path', type=click.Path(exists=True, dir_okay=False))
def prov_validate(path):
    """Check a PROV document formally (PROV-CONSTRAINTS) with the local
    validator container - PROV-JSON (.json) or PROV-N (.provn). Exit code: 0
    valid, 1 invalid, 2 not checked (no validator, or it failed)."""
    fmt = "prov-n" if path.endswith(".provn") else "prov-json"
    with open(path, "rb") as f:
        raise SystemExit(_report_validation(f.read(), fmt))


@cli.command('report')
@click.argument('workflow_id')
@click.option('--json', 'as_json', is_flag=True, help='The report object as JSON (default: Markdown)')
@click.option('--api-url', envvar='GLEITZEIT_API_URL', default='http://127.0.0.1:8000', show_default=True)
def report(workflow_id, as_json, api_url):
    """A run's report: the result, the outcome, every task, the history - as
    Markdown (`> run.md`) or JSON. Live or archived runs."""
    import json as _json
    from ..client import GleitzeitClient

    async def fetch():
        async with GleitzeitClient(api_url) as client:
            return await client.get_workflow_report(workflow_id, format="json" if as_json else "markdown")
    result = asyncio.run(fetch())
    click.echo(_json.dumps(result, indent=2, ensure_ascii=False) if as_json else result)


@cli.command('check-ids')
@click.option('--format', 'fmt', type=click.Choice(['text', 'json']), default='text', show_default=True)
@click.pass_context
def check_ids(ctx, fmt):
    """Report run ids and stored definitions that 0.5.9's stricter identifier
    rules refuse - live runs (Redis) and archived ones. Read only: nothing is
    renamed or rewritten. A live run listed as "refused by the archive"
    cannot be archived and stays in Redis until you decide about it.

    \b
      gleitzeit check-ids
      gleitzeit check-ids --format json
    """
    import json as _json
    import redis.asyncio as aioredis
    from ..core.archive import get_archive
    from ..core.identifier_scan import scan

    async def go():
        redis = aioredis.from_url(ctx.obj['redis_url'])
        try:
            return await scan(redis, get_archive())
        finally:
            await redis.aclose()
    report = asyncio.run(go())
    if fmt == 'json':
        click.echo(_json.dumps(report, indent=2, ensure_ascii=False))
    else:
        for where in ("live", "archived"):
            for entry in report[where]:
                click.echo(f"{where}: {entry['run']!r}")
                for problem in entry["problems"]:
                    click.echo(f"    {problem}")
        n = len(report["live"]) + len(report["archived"])
        click.echo(f"{report['checked']['live']} live and {report['checked']['archived']} archived run(s) checked - "
                   + (f"{n} with identifiers the 0.5.9 rules refuse (nothing changed)" if n else "all pass"))
    if report["live"] or report["archived"]:
        raise SystemExit(1)


@cli.command('doctor')
@click.option('--format', 'fmt', type=click.Choice(['text', 'json']), default='text', show_default=True)
@click.pass_context
def doctor(ctx, fmt):
    """What an operator should know about the archive. Read only: nothing in
    Redis or the archive is changed.

    \b
    - retention (keep_in_archive_days): logical retirement, not erasure
    - the storage: verified, unverified or unsupported (create-only writes;
      the result of the last check by serve or the archive worker)
    - the archive's size - it only grows in 0.5.9
    - runs kept in Redis because their archive was found incomplete
    - the last garbage-collection report, Redis memory

    \b
      gleitzeit doctor
      gleitzeit doctor --format json
    Exits 1 when a problem is found.
    """
    import json as _json
    import redis.asyncio as aioredis
    from ..core import archive_health
    from ..core.archive import archive_settings, get_archive

    async def go():
        redis = aioredis.from_url(ctx.obj['redis_url'])
        try:
            return await archive_health.findings(redis, archive_settings(), get_archive())
        finally:
            await redis.aclose()
    found = asyncio.run(go())
    if fmt == 'json':
        click.echo(_json.dumps([{"level": level, "message": message} for level, message in found], indent=2,
                               ensure_ascii=False))
    else:
        icons = {"ok": "ok     ", "note": "note   ", "warn": "WARN   ", "problem": "PROBLEM"}
        for level, message in found:
            click.echo(f"{icons[level]} {message}")
    if any(level == "problem" for level, _ in found):
        raise SystemExit(1)


@cli.group()
def retired():
    """Run ids that must never be used again (archive retention, deleted runs)"""
    pass


@retired.command('remove')
@click.argument('run_id')
@click.option('--reason', required=True, help='Why the id may be used again (recorded)')
def retired_remove(run_id, reason):
    """Make a retired run id usable again - an administrator's decision: an old
    export naming it can then be confused with a new run. Recorded in the
    archive (audit/retired-removed/).

    \b
      gleitzeit retired remove patient-4711-ct --reason "test data, never published"
    """
    from ..core import retired_ids
    from ..core.archive import get_archive
    archive = get_archive()
    if archive is None:
        raise click.ClickException("No archive configured - nothing is retired")
    n = asyncio.run(retired_ids.remove(archive, run_id, reason))
    click.echo(f"{'Removed' if n else 'Not retired:'} {run_id}" + (f" ({n} marker(s); recorded)" if n else ""))


@retired.command('show')
@click.argument('run_id')
@click.option('--manifest', 'show_manifest', is_flag=True, help='Print the run\'s whole manifest (JSON)')
def retired_show(run_id, show_manifest):
    """Inspect a retired run - administrative access: its content stays in the
    archive (0.5.9 deletes nothing), but the API, the lists and replay refuse
    it. Reads the archive directly (this machine's configured archive).

    \b
      gleitzeit retired show patient-4711-ct
      gleitzeit retired show patient-4711-ct --manifest > run.json
    """
    import json as _json
    from ..core import retired_ids
    from ..core.archive import get_archive

    async def go():
        archive = get_archive()
        if archive is None:
            raise click.ClickException("No archive configured")
        marker = await retired_ids.marker(archive, run_id)
        if marker is None:
            raise click.ClickException(f"{run_id} is not retired")
        return marker, await archive.get_run(run_id, retired_too=True)
    marker, manifest = asyncio.run(go())
    if show_manifest:
        click.echo(_json.dumps(manifest, indent=2, ensure_ascii=False, default=str))
        return
    click.echo(f"{run_id}: retired {marker.get('retired_at')} (archived {marker.get('archived_at')})")
    click.echo(f"  manifest {marker.get('manifest') or 'runs/' + run_id + '.json (before 0.5.9)'}")
    if manifest:
        click.echo(f"  status {manifest.get('status')}, {len(manifest.get('tasks') or [])} task(s), "
                   f"{len(manifest.get('seals') or [])} seal(s), {len(manifest.get('blobs') or [])} blob(s)")
    else:
        click.echo("  its manifest cannot be read (missing or not matching its digest)")


@retired.command('rotate-key')
def retired_rotate_key():
    """Start a new key for retired run ids. Old keys are kept: markers made with
    them are still checked (their plain ids are gone, nothing is re-keyed)."""
    from ..core import retired_ids
    from ..core.archive import archive_settings
    key_id = retired_ids.rotate_key(archive_settings())
    click.echo(f"New key {key_id} in {retired_ids.keys_path(archive_settings())} (earlier keys kept)")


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
cli.add_command(stop)
cli.add_command(clean)
cli.add_command(ps_new, name='ps')
cli.add_command(docker)

# Add process monitoring commands

# The new ps command from ps_command.py replaces this old one
# It provides better mode detection and unified Docker/native support


def main():
    """Main entry point"""
    cli(obj={})


if __name__ == '__main__':
    main()