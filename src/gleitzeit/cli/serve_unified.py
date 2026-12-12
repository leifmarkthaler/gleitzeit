"""
`gleitzeit serve` - start the API, UI and workers as local processes.

serve is the supervisor: it starts every worker from the config as its own
process (group), restarts crashed workers, and stops everything on Ctrl+C /
SIGTERM. The Docker setup (docker/docker-compose.yml) runs this same command
inside a container.
"""

import asyncio
import sys
import os
import logging
from pathlib import Path
from typing import Optional
import click

from ..core.config_manager import ConfigurationManager
from ..core.safe_url import safe_url

logger = logging.getLogger(__name__)


@click.command()
@click.option('--config-file', '-c', default='gleitzeit.yaml', help='Config file path')
@click.option('--api-host', default=None, help='API host (default: from config or 0.0.0.0)')
@click.option('--api-port', type=int, default=None, help='API port (default: from config or 8000)')
@click.option('--ui-host', default=None, help='UI host (default: from config or 0.0.0.0)')
@click.option('--ui-port', type=int, default=None, help='UI port (default: from config or 8004)')
@click.option('--dev-mode', is_flag=True, hidden=True,
              help='No effect (kept so existing scripts still run): restart after code changes')
@click.option('--no-ui', is_flag=True, help='Disable UI service')
@click.option('--no-orchestrator', is_flag=True, hidden=True, help='Deprecated: no effect')
@click.option('--restart', is_flag=True, help='Stop and restart all services')
@click.option('--instance-name', hidden=True, help='Deprecated: no effect')
@click.option('--instance-role', default='standalone', hidden=True, help='Deprecated: no effect')
@click.option('--port-offset', type=int, default=0, help='Add N to the API and UI ports (multi-instance on one machine)')
@click.option('--force-native', is_flag=True, hidden=True,
              help='Deprecated: serve always runs natively (use docker/docker-compose.yml for Docker)')
@click.option('--api-only', is_flag=True, help='Run only API/UI services, no workers')
@click.option('--workers-only', is_flag=True, help='Run only workers, no API/UI')
@click.option('--redis-url', envvar='REDIS_URL', help='Redis URL (also via REDIS_URL env var)')
@click.option('--config-url', envvar='CONFIG_URL', help='Configuration from an http(s) URL')
@click.option('--log-level', type=click.Choice(['DEBUG', 'INFO', 'WARNING', 'ERROR'], case_sensitive=False), help='Override log level (DEBUG, INFO, WARNING, ERROR)')
def serve_unified(
    config_file: str,
    api_host: Optional[str],
    api_port: Optional[int],
    ui_host: Optional[str],
    ui_port: Optional[int],
    dev_mode: bool,
    no_ui: bool,
    no_orchestrator: bool,
    restart: bool,
    instance_name: Optional[str],
    instance_role: str,
    port_offset: int,
    force_native: bool,
    api_only: bool,
    workers_only: bool,
    redis_url: Optional[str],
    config_url: Optional[str],
    log_level: Optional[str]
):
    """
    Start Gleitzeit services (API, UI, workers) on this machine.

    Runs until Ctrl+C / SIGTERM, then stops all workers. To run in Docker,
    use docker/docker-compose.yml (it runs this command in a container).

    \b
    Examples:
        gleitzeit serve                                   # API :8000, UI :8004, all workers
        gleitzeit serve --api-host 127.0.0.1 --ui-host 127.0.0.1
        gleitzeit serve --api-port 8080 --ui-port 8081
        gleitzeit serve --no-ui
        gleitzeit serve --workers-only --redis-url redis://coordinator:6379
        gleitzeit serve --restart                         # stop running services first
    """

    if api_only and workers_only:
        click.echo("❌ Cannot use both --api-only and --workers-only")
        sys.exit(1)

    # Handle remote configuration loading
    if config_url:
        import tempfile
        import urllib.request

        # Download config from remote URL
        click.echo(f"📥 Loading configuration from {config_url}")
        try:
            with urllib.request.urlopen(config_url) as response:
                config_content = response.read()

            # Save to temp file
            with tempfile.NamedTemporaryFile(mode='wb', suffix='.yaml', delete=False) as f:
                f.write(config_content)
                config_file = f.name
            click.echo(f"✅ Loaded config from {config_url}")
        except Exception as e:
            click.echo(f"❌ Failed to load config from {config_url}: {e}")
            sys.exit(1)

    asyncio.run(serve_native_async(
        config_file=config_file,
        api_host=api_host,
        api_port=api_port,
        ui_host=ui_host,
        ui_port=ui_port,
        dev_mode=dev_mode,
        no_ui=no_ui,
        restart=restart,
        api_only=api_only,
        workers_only=workers_only,
        redis_url=redis_url,
        port_offset=port_offset,
        log_level=log_level
    ))


def resolve_endpoints(config: dict, api_host: Optional[str] = None, api_port: Optional[int] = None,
                      ui_host: Optional[str] = None, ui_port: Optional[int] = None,
                      port_offset: int = 0) -> dict:
    """Where the API and UI listen: the option, else `extra` of the `api` / `ui`
    entry in `workers:`, else 0.0.0.0:8000 / 0.0.0.0:8004; --port-offset is
    added to both ports (once)."""
    extra = {w.get('worker_type'): (w.get('extra') or {})
             for w in (config or {}).get('workers') or [] if isinstance(w, dict)}
    api, ui = extra.get('api', {}), extra.get('ui', {})
    return {
        'api_host': api_host or api.get('host') or '0.0.0.0',
        'api_port': int(api_port or api.get('port') or 8000) + port_offset,
        'ui_host': ui_host or ui.get('host') or '0.0.0.0',
        'ui_port': int(ui_port or ui.get('port') or 8004) + port_offset,
    }


async def _archive_startup_notes(redis_url: str) -> None:
    icons = {"ok": "✅ ", "note": "ℹ️  ", "warn": "⚠️  ", "problem": "❌ "}
    try:
        from ..core import archive_health
        from ..core.archive import archive_settings, get_archive
        settings = archive_settings()
        warning = archive_health.retention_warning(settings)
        if warning:
            click.echo(icons["warn"] + warning)
        archive = get_archive()
        if archive is None:
            return
        import redis.asyncio as aioredis
        client = aioredis.from_url(redis_url)
        try:
            ok = await asyncio.wait_for(archive_health.check_store(client, archive), 20)
        finally:
            await client.aclose()
        level, message = archive_health.backend_finding(settings, ok)
        if level != "ok":
            click.echo(icons[level] + message)
    except Exception as e:
        click.echo(f"⚠️  The archive could not be checked: {e}")


async def serve_native_async(
    config_file: str,
    api_host: Optional[str],
    api_port: Optional[int],
    ui_host: Optional[str],
    ui_port: Optional[int],
    dev_mode: bool,
    no_ui: bool,
    restart: bool = False,
    api_only: bool = False,
    workers_only: bool = False,
    redis_url: Optional[str] = None,
    port_offset: int = 0,
    log_level: Optional[str] = None
):
    """Native serve using AsyncProcessManager (fixes subprocess deadlock)"""
    from ..core.async_process_manager import AsyncServiceManager
    import signal
    import logging

    # Apply log level override if provided
    if log_level:
        log_level_upper = log_level.upper()
        numeric_level = getattr(logging, log_level_upper, None)
        if numeric_level:
            # Set root logger level
            logging.getLogger().setLevel(numeric_level)
            # Also set for gleitzeit logger
            logging.getLogger('gleitzeit').setLevel(numeric_level)
            print(f"🔍 Log level set to {log_level_upper}")

    # Load configuration using ConfigurationManager (handles fallback to packaged config)
    config_path = Path(config_file)
    config_manager = ConfigurationManager(str(config_path), {})
    config = config_manager.yaml_config

    # Where the API and UI listen (options, else the config file), offset applied once
    endpoints = resolve_endpoints(config, api_host, api_port, ui_host, ui_port, port_offset)
    api_host, api_port = endpoints['api_host'], endpoints['api_port']
    ui_host, ui_port = endpoints['ui_host'], endpoints['ui_port']

    # Create async service manager with config file path and Redis URL
    manager = AsyncServiceManager(
        config=config,
        log_dir=Path("logs"),
        config_file=config_path,
        redis_url=redis_url
    )

    # --restart: stop the Gleitzeit services already running on this machine first
    # (other serve processes stop their own workers; this process is never affected).
    if restart:
        from ..core.local_services import clean_local_registry, stop_local_services

        click.echo("🔄 Restarting: stopping running services...")
        report = await asyncio.to_thread(stop_local_services, 10.0, False, click.echo)
        if report.still_running:
            click.echo("❌ Could not stop: " + ", ".join(f"{p.label} (PID {p.pid})" for p in report.still_running))
            sys.exit(1)
        click.echo(f"  ✅ Stopped {len(report.stopped) + len(report.killed)} process(es)")
        try:
            await asyncio.to_thread(
                clean_local_registry, redis_url or os.environ.get('REDIS_URL', 'redis://localhost:6379'))
        except Exception as e:
            click.echo(f"  ⚠️  Registry cleanup skipped: {e}")

    from ..core.async_process_manager import ServicesAlreadyRunning

    # Signal handling: the first Ctrl+C / SIGTERM sets `stop_requested` and we shut
    # down gracefully below; a second one force-kills every child process group.
    # (Children run in their own sessions, so they never see the terminal's Ctrl+C -
    # stopping them is entirely our job.)
    loop = asyncio.get_running_loop()
    stop_requested = asyncio.Event()

    def on_signal(signame: str):
        if stop_requested.is_set():
            click.echo(f"\n⚠️  {signame} again - killing all services now")
            manager.kill_all_now()
            os._exit(130)
        click.echo(f"\n🛑 {signame} received - stopping services (press Ctrl+C again to force)...")
        stop_requested.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, on_signal, sig.name)

    click.echo("\n🎯 Starting Gleitzeit in native async mode")
    if restart:
        click.echo("   (Restart mode - stopped existing services)")
    click.echo("=" * 60)

    # Check Redis (the one we were actually told to use)
    import redis
    effective_redis_url = redis_url or os.environ.get('REDIS_URL', 'redis://localhost:6379')
    try:
        redis_client = redis.Redis.from_url(effective_redis_url, socket_connect_timeout=2)
        redis_client.ping()
        click.echo(f"✅ Redis is running ({safe_url(effective_redis_url)})")
        # Redis persistence is Gleitzeit's durability guarantee - say how durable it is
        from ..core import redis_persistence
        level, message = redis_persistence.describe(redis_client)
        click.echo({"ok": "✅ ", "note": "ℹ️  ", "warn": "⚠️  ", "unknown": "ℹ️  "}[level] + message)
    except Exception:
        click.echo(f"❌ Redis is not reachable at {safe_url(effective_redis_url)}")
        click.echo("Please start Redis first:")
        click.echo("  brew services start redis  # macOS")
        click.echo("  sudo systemctl start redis  # Linux")
        click.echo("  redis-server                # Manual")
        sys.exit(1)

    # What an operator should know about the archive (0.5.9): retention is not
    # erasure; a storage without create-only writes is refused (S5, S6, 4.8)
    await _archive_startup_notes(effective_redis_url)

    # The API token (created on first start); API, UI, client and CLI find it the same way
    if not workers_only:
        from ..core.api_token import ensure_token
        _, token_source = ensure_token(config)
        click.echo(f"🔑 API token: {token_source}  (print it with: gleitzeit token)")

    # Start services based on mode
    if api_only:
        click.echo("🎯 Starting API/UI only (no workers)")
    elif workers_only:
        click.echo("🎯 Starting workers only (no API/UI)")

    exit_code = 0
    try:
        startup = asyncio.ensure_future(manager.start_all(
            api_port=api_port,
            ui_port=ui_port,
            api_host=api_host,
            ui_host=ui_host,
            no_ui=no_ui,
            dev_mode=dev_mode,
            restart=restart,
            api_only=api_only,
            workers_only=workers_only
        ))
        stop_wait = asyncio.ensure_future(stop_requested.wait())
        await asyncio.wait({startup, stop_wait}, return_when=asyncio.FIRST_COMPLETED)

        if not startup.done():
            # Ctrl+C during startup: stop what has been started so far
            startup.cancel()
            await asyncio.gather(startup, return_exceptions=True)
        else:
            stop_wait.cancel()
            result = startup.result()  # re-raises startup errors
            failed = result.get('failed', [])

            click.echo("\n" + "=" * 60)
            if failed:
                click.echo(f"⚠️  Gleitzeit is running, but {len(failed)} worker(s) failed to start: {', '.join(failed)}")
            else:
                click.echo(f"✨ Gleitzeit is running! ({len(result.get('started', []))} workers)")
            if not workers_only:
                click.echo(f"   API: http://{api_host}:{api_port}")
                if not no_ui:
                    click.echo(f"   UI:  http://{ui_host}:{ui_port}")
            click.echo(f"   Logs: logs/")
            click.echo("\nPress Ctrl+C to stop all services")
            click.echo("=" * 60)

            # Monitor (and restart crashed workers) until asked to stop
            monitor = asyncio.ensure_future(manager.monitor_loop())
            await asyncio.wait({monitor, asyncio.ensure_future(stop_requested.wait())},
                               return_when=asyncio.FIRST_COMPLETED)
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)

    except ServicesAlreadyRunning as e:
        click.echo(f"\n❌ Gleitzeit is already running on this machine ({len(e.services)} workers):")
        for worker_id, info in sorted(e.services.items()):
            click.echo(f"   - {worker_id} (PID {info.get('pid')})")
        click.echo("   Stop it first (Ctrl+C in its terminal), or use: gleitzeit serve --restart")
        exit_code = 1
    except Exception as e:
        click.echo(f"❌ Error: {e}")
        exit_code = 1
    finally:
        if manager.process_manager.processes:
            click.echo("🛑 Stopping services...")
            await manager.stop_all()
            click.echo("✅ All services stopped")
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)

    if exit_code:
        sys.exit(exit_code)


# Export for use in main.py
__all__ = ['serve_unified']