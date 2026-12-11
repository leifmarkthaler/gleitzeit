"""
Enhanced ps command for Gleitzeit CLI

Shows the running workers from the worker registry (core/worker_registry.py) -
every process of `serve` keeps its entry there by heartbeat.
Also detects Docker containers for complete visibility.
"""

import click
import asyncio
import json
import os
import subprocess
from datetime import datetime, timedelta
from typing import Dict, List, Any
import redis.asyncio as aioredis
from ..core.config_manager import ConfigurationManager
from ..core.worker_registry import list_workers as list_registered, frozen_workers
from ..core.safe_url import safe_url


@click.command(name='ps')
@click.option('--all', '-a', is_flag=True, help='Show all registered services including stale')
@click.option('--format', type=click.Choice(['table', 'json', 'simple']), default='table',
              help='Output format')
@click.option('--services', is_flag=True, help='Group by service type')
@click.option('--redis-url', default=None, help='Redis connection URL (uses gleitzeit.yaml if not provided)')
def ps(all: bool, format: str, services: bool, redis_url: str):
    """
    List the running Gleitzeit processes - from the worker registry in Redis,
    across all machines sharing it.

    Examples:
        gleitzeit ps              # Show healthy services
        gleitzeit ps --all        # Show all registered services including stale
        gleitzeit ps --format json  # Output as JSON
        gleitzeit ps --services   # Group by service type
    """
    # Get Redis URL from ConfigurationManager if not provided
    if not redis_url:
        config_manager = ConfigurationManager(os.environ.get('GLEITZEIT_CONFIG', 'gleitzeit.yaml'), {})
        redis_url = config_manager.get_redis_url()

    try:
        asyncio.run(show_redis_services(all, format, services, redis_url))
    except Exception as e:
        click.echo(f"❌ Error connecting to Redis: {e}")
        click.echo("   Make sure Redis is running and accessible")


async def show_redis_services(all: bool, output_format: str, group_services: bool, redis_url: str):
    """Show the processes from the worker registry"""
    try:
        redis = await aioredis.from_url(redis_url)
        await redis.ping()
    except Exception as e:
        click.echo(f"❌ Failed to connect to Redis at {safe_url(redis_url)}: {e}")
        return

    try:
        # Discover all registered services and workers
        services = []
        service_count = 0
        healthy_services = 0

        # Live workers, from the registry index (see core/worker_registry.py) -
        # and this machine's workers stopped by a signal (frozen): their entry
        # may have expired already, their process is still there
        live = await list_registered(redis)
        frozen = {w.get("worker_id"): w for w in await frozen_workers(redis, live)}
        for worker_info in live + [w for w in frozen.values() if w.get("registered") == "no"]:
            key = worker_info.pop("key").encode()
            worker_type = worker_info.get("worker_type", "unknown")
            service_count += 1

            # Workers have TTL-based health (60s TTL from heartbeat)
            # Check if key has TTL (healthy) or no TTL (stale)
            ttl = await redis.ttl(key)
            is_healthy = ttl > 0 if ttl != -2 else False

            # Also check started_at for consistency
            try:
                started_at = datetime.fromisoformat(worker_info.get('started_at', ''))
                # Use UTC time since workers store timestamps in UTC
                time_since_start = datetime.utcnow() - started_at
                worker_info['uptime_seconds'] = int(time_since_start.total_seconds())
            except:
                worker_info['uptime_seconds'] = 0

            health = 'healthy' if is_healthy else 'stale'
            if worker_info.get('worker_id') in frozen:
                # stopped by a signal (SIGSTOP, a suspended job): runs nothing
                # until resumed - `kill -CONT <pid>` - or stopped for good
                is_healthy, health = False, 'frozen'
            elif worker_info.get('frozen_task_processes'):
                health = 'task frozen'          # a task process of it is stopped
            if is_healthy:
                healthy_services += 1

            # Add consistent fields for display
            worker_info['health_status'] = health
            worker_info['service_type'] = f"worker_{worker_type}"
            worker_info['worker_type'] = worker_type
            # Use mode from worker_info if present, otherwise default to 'native'
            if 'mode' not in worker_info:
                worker_info['mode'] = 'native'

            # Workers don't have port field, set to N/A
            if 'port' not in worker_info:
                worker_info['port'] = 'N/A'

            # Only show healthy workers unless --all is specified (frozen ones always)
            if all or worker_info['health_status'] in ('healthy', 'frozen', 'task frozen'):
                services.append(worker_info)

        # Also check for Docker containers when --all is specified
        if all:
            docker_containers = get_docker_containers()
            services.extend(docker_containers)
            service_count += len(docker_containers)

        if not services:
            if all:
                click.echo("📭 No services registered in Redis")
            else:
                click.echo("📭 No healthy services found")
                click.echo("   Use --all to see stale registrations")
            return

        # Display services based on format
        if output_format == "json":
            if group_services:
                grouped = group_services_by_type(services)
                click.echo(json.dumps(grouped, indent=2))
            else:
                click.echo(json.dumps(services, indent=2))
        else:
            show_services_table(services, output_format, group_services, healthy_services, service_count)

    finally:
        await redis.aclose()


def show_services_table(services: List[Dict[str, Any]], output_format: str, group_services: bool, healthy_count: int, total_count: int):
    """Display services in table format"""
    click.echo("📊 Running processes (worker registry):")
    click.echo("-" * 80)

    if group_services:
        # Group by service type
        grouped = group_services_by_type(services)

        for service_type, service_list in grouped.items():
            click.echo(f"\n🔧 {service_type.upper()} Services:")
            click.echo(f"   {'Service':<15} {'Host':<20} {'Port':<8} {'Mode':<10} {'Status':<10} {'Uptime':<15}")
            click.echo(f"   {'-'*84}")

            for service in service_list:
                uptime = format_uptime(service.get('uptime_seconds', 0))
                health_status = service.get('health_status', 'unknown')
                status_icon = "✅" if health_status == 'healthy' else "🔴" if health_status == 'stopped' else "⚠️"

                click.echo(
                    f"   {service.get('service_type', 'unknown'):<15} "
                    f"{service.get('host', 'unknown'):<20} "
                    f"{service.get('port', 'N/A'):<8} "
                    f"{service.get('mode', 'unknown'):<10} "
                    f"{status_icon} {health_status:<8} "
                    f"{uptime:<15}"
                )
    else:
        # Regular table
        if output_format == "simple":
            for service in services:
                health_status = service.get('health_status', 'unknown')
                status_icon = "✅" if health_status == 'healthy' else "🔴" if health_status == 'stopped' else "⚠️"
                click.echo(f"   {service.get('service_type')}: {status_icon} {health_status} on {service.get('host')}:{service.get('port')} ({service.get('mode')})")
        else:
            click.echo(f"   {'Service':<15} {'Host':<20} {'Port':<8} {'Mode':<10} {'Status':<10} {'Uptime':<15}")
            click.echo(f"   {'-'*84}")

            for service in services:
                uptime = format_uptime(service.get('uptime_seconds', 0))
                health_status = service.get('health_status', 'unknown')
                status_icon = "✅" if health_status == 'healthy' else "🔴" if health_status == 'stopped' else "⚠️"

                click.echo(
                    f"   {service.get('service_type', 'unknown'):<15} "
                    f"{service.get('host', 'unknown'):<20} "
                    f"{service.get('port', 'N/A'):<8} "
                    f"{service.get('mode', 'unknown'):<10} "
                    f"{status_icon} {health_status:<8} "
                    f"{uptime:<15}"
                )

    # Show summary
    stale_count = total_count - healthy_count if total_count > len(services) else 0
    click.echo()
    click.echo(f"   Summary: {healthy_count} healthy, {stale_count} stale | Total registered: {total_count}")
    frozen = [s for s in services if s.get('health_status') == 'frozen']
    for s in frozen:
        click.echo(f"   ⚠️  {s.get('worker_id')} (PID {s.get('pid')}) is frozen - stopped by a signal, it runs "
                   f"nothing; resume it with `kill -CONT {s.get('pid')}`")
    for s in services:
        if s.get('health_status') == 'task frozen':
            click.echo(f"   ⚠️  {s.get('worker_id')}: task process(es) stopped by a signal - PID "
                       f"{s.get('frozen_task_processes')} (they end at their timeout unless resumed)")

    # Show deployment modes
    modes = list(set(s.get('mode', 'unknown') for s in services))
    if modes:
        click.echo(f"   Deployment modes: {', '.join(modes)}")


def group_services_by_type(services: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Group services by type"""
    grouped = {}

    for service in services:
        service_type = service.get('service_type', 'unknown')

        # Group workers by type
        if service_type.startswith('worker-'):
            worker_type = service.get('worker_type', 'unknown')
            key = f"workers-{worker_type}"
        else:
            key = service_type

        if key not in grouped:
            grouped[key] = []
        grouped[key].append(service)

    return grouped


def format_uptime(seconds: int) -> str:
    """Format uptime in human readable format"""
    if seconds < 60:
        return f"{seconds}s"
    elif seconds < 3600:
        return f"{seconds//60}m {seconds%60}s"
    elif seconds < 86400:
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        return f"{hours}h {minutes}m"
    else:
        days = seconds // 86400
        hours = (seconds % 86400) // 3600
        return f"{days}d {hours}h"


def get_docker_containers() -> List[Dict[str, Any]]:
    """Get Docker containers (running or stopped) with gleitzeit in the name"""
    containers = []

    try:
        # Get all containers (including stopped ones)
        result = subprocess.run(
            ["docker", "ps", "-a", "--filter", "name=gleitzeit",
             "--format", "{{.Names}}\t{{.Status}}\t{{.Ports}}"],
            capture_output=True,
            text=True,
            timeout=5
        )

        if result.returncode == 0 and result.stdout.strip():
            for line in result.stdout.strip().split('\n'):
                if not line:
                    continue

                parts = line.split('\t')
                if len(parts) < 2:
                    continue

                name = parts[0]
                status = parts[1]
                ports = parts[2] if len(parts) > 2 else ""

                # Determine if container is running or stopped
                is_running = status.startswith("Up")

                # Parse port if available
                port = "N/A"
                if ports and "->" in ports:
                    # Extract first port mapping (e.g., "0.0.0.0:8000->8000/tcp")
                    port_parts = ports.split("->")[0].split(":")
                    if len(port_parts) > 1:
                        port = port_parts[-1]

                # Determine service type from container name
                service_type = "docker"
                if "_" in name:
                    service_type = name.split("_", 1)[1]  # e.g., gleitzeit_redis -> redis

                containers.append({
                    'service_type': service_type,
                    'host': 'docker',
                    'port': port,
                    'mode': 'docker',
                    'health_status': 'running' if is_running else 'stopped',
                    'uptime_seconds': 0,
                    'container_name': name,
                    'container_status': status
                })

    except (subprocess.TimeoutExpired, FileNotFoundError):
        # Docker not available or timeout
        pass
    except Exception:
        # Other errors, silently ignore
        pass

    return containers