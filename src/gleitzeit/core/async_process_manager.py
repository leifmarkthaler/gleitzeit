"""
Async Process Manager for Gleitzeit - Fixes subprocess deadlock issue

This implementation uses asyncio.create_subprocess_exec instead of subprocess.Popen
to properly handle process I/O without deadlocking.
"""

import asyncio
import contextlib
import os
import sys
import signal
import logging
from typing import Dict, Optional, List, Any
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime
import json
import yaml
import uuid
import socket
import redis
from .sharding import validate_sharding_config, ShardingConfigurationError
from .worker_commands import EXIT_STOPPED
from .worker_registry import list_workers as list_registered

logger = logging.getLogger(__name__)


def _classify_log_line(line: str) -> int:
    """Return the log level a child's output line should be surfaced at (NOTSET = don't surface)."""
    if ' - CRITICAL - ' in line or ' - ERROR - ' in line or line.startswith('Traceback'):
        return logging.ERROR
    if ' - WARNING - ' in line:
        return logging.WARNING
    return logging.NOTSET


class ServicesAlreadyRunning(RuntimeError):
    """Raised when serve finds live Gleitzeit services registered in Redis."""

    def __init__(self, services: Dict[str, Dict[str, Any]]):
        self.services = services
        super().__init__(f"{len(services)} Gleitzeit service(s) already running")


@dataclass
class ProcessInfo:
    """Information about a running process"""
    pid: int
    name: str
    command: List[str]
    process: asyncio.subprocess.Process
    stdout_task: Optional[asyncio.Task] = None
    stderr_task: Optional[asyncio.Task] = None
    log_file: Optional[Path] = None
    started_at: datetime = None
    port: Optional[int] = None
    env: Optional[Dict[str, str]] = None      # as given to start_process - restart uses them again
    cwd: Optional[Path] = None


class RotatingLogFile:
    """A process's log file, shared by its stdout and stderr drains (one writer,
    so a rotation moves the file once): at `max_bytes` the file becomes
    `<file>.1` (`.1` -> `.2` ..., at most `backups`) and a new one is started.
    The files used to grow without limit (one 40 MB, 4,428 files in a
    developer's logs/)."""

    def __init__(self, path: Path, max_bytes: int = 10 * 1024 * 1024, backups: int = 3):
        self.path, self.max_bytes, self.backups = Path(path), max_bytes, backups
        self.f = open(self.path, "a")

    def write(self, text: str) -> None:
        self.f.write(text)
        self.f.flush()
        if self.max_bytes and self.f.tell() >= self.max_bytes:
            self.rotate()

    def rotate(self) -> None:
        self.f.close()
        if self.backups > 0:
            for i in range(self.backups - 1, 0, -1):
                older = Path(f"{self.path}.{i}")
                if older.exists():
                    older.replace(f"{self.path}.{i + 1}")
            self.path.replace(f"{self.path}.1")
        else:
            self.path.unlink(missing_ok=True)
        self.f = open(self.path, "a")

    def flush(self) -> None:
        self.f.flush()                   # write() flushes already

    def close(self) -> None:
        try:
            self.f.close()
        except Exception:
            pass


def prune_log_files(log_dir: Path, name: str, keep: int) -> int:
    """Keep the newest `keep` log files of a process name (each start makes a
    new one, named by its start time; their rotated parts go with them).
    Returns how many files were deleted."""
    if keep <= 0:
        return 0
    starts = sorted(log_dir.glob(f"{name}_2*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    deleted = 0
    for old in starts[keep:]:
        for part in [old, *log_dir.glob(f"{old.name}.*")]:
            try:
                part.unlink()
                deleted += 1
            except OSError:
                pass
    return deleted


class AsyncProcessManager:
    """
    Async process manager that fixes the subprocess deadlock issue.

    Key improvements:
    - Uses asyncio.create_subprocess_exec instead of subprocess.Popen
    - Streams output asynchronously to avoid buffer deadlock
    - Proper process lifecycle management
    - Health monitoring without blocking
    """

    def __init__(self, log_dir: Path = None, file_logging_enabled: bool = False,
                 file_max_bytes: int = 10 * 1024 * 1024, file_backups: int = 3, file_keep: int = 5):
        self.processes: Dict[str, ProcessInfo] = {}
        self.log_dir = log_dir or Path("logs")
        self.file_logging_enabled = file_logging_enabled
        # rotation (logging.file_max_bytes / file_backups) and how many starts'
        # files are kept per process (logging.file_keep)
        self.file_max_bytes, self.file_backups, self.file_keep = file_max_bytes, file_backups, file_keep

        # Only create log directory if file logging is enabled
        if self.file_logging_enabled:
            self.log_dir.mkdir(exist_ok=True, parents=True)

        self._running = True

    MAX_LOG_LINE = 16 * 1024  # longer lines are cut (with a note) in the log file

    async def _stream_output(self, stream, name: str, log_file: "RotatingLogFile", prefix: str = ""):
        """Copy a worker's output to its log file until the process closes it.

        Reads in chunks, not readline(): a line longer than the stream limit (64 KB)
        made readline() raise and ended this task - nobody drained the pipe any
        more, so the worker blocked on its next write and stood still.
        """
        try:
            with contextlib.nullcontext(log_file) as f:     # shared with the other drain: not closed here
                pending = b""
                while True:
                    chunk = await stream.read(64 * 1024)
                    if not chunk:
                        if pending:
                            self._write_log_line(f, name, prefix, pending)
                        break
                    pending += chunk
                    *lines, pending = pending.split(b"\n")
                    for line in lines:
                        self._write_log_line(f, name, prefix, line + b"\n")
                    if len(pending) > self.MAX_LOG_LINE:
                        # an endless line: write what we have, drop the rest of it
                        self._write_log_line(f, name, prefix, pending + b"\n")
                        pending = b""
        except Exception as e:
            logger.error(f"Error streaming output for {name}: {e}")
            # keep draining, or the worker blocks once the pipe buffer is full
            try:
                while await stream.read(64 * 1024):
                    pass
            except Exception:
                pass

    def _write_log_line(self, f, name: str, prefix: str, line: bytes):
        try:
            if len(line) > self.MAX_LOG_LINE:
                line = line[:self.MAX_LOG_LINE] + f" ... [{len(line) - self.MAX_LOG_LINE} more bytes cut]\n".encode()
            decoded_line = line.decode('utf-8', errors='replace')
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            f.write(f"[{timestamp}] {prefix}{decoded_line}")
            f.flush()

            # Surface real errors/warnings only. Matching bare words like
            # "error" mislabels normal lines (e.g. uvicorn's "uvicorn.error" logger).
            level = _classify_log_line(decoded_line)
            if level == logging.ERROR:
                logger.error(f"{name}: {decoded_line.strip()}")
            elif level == logging.WARNING:
                logger.warning(f"{name}: {decoded_line.strip()}")
        except Exception as e:
            logger.error(f"Could not write a log line of {name}: {e}")

    async def start_process(
        self,
        name: str,
        command: List[str],
        env: Optional[Dict[str, str]] = None,
        port: Optional[int] = None,
        cwd: Optional[Path] = None,
        restart_on_failure: bool = True
    ) -> ProcessInfo:
        """
        Start a process asynchronously with proper I/O handling.

        This fixes the subprocess deadlock by:
        1. Using asyncio.create_subprocess_exec
        2. Streaming output to files asynchronously
        3. Never blocking on pipe reads
        """

        # Check if already running
        if name in self.processes:
            existing = self.processes[name]
            if existing.process.returncode is None:  # Still running
                logger.info(f"Process {name} already running (PID: {existing.pid})")
                return existing
            else:
                # Clean up dead process
                del self.processes[name]

        # Create log file (and drop this process's oldest ones)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_file = self.log_dir / f"{name}_{timestamp}.log"
        if self.file_logging_enabled:
            prune_log_files(self.log_dir, name, max(0, self.file_keep - 1))

        logger.info(f"Starting {name}: {' '.join(command)}")

        # Prepare environment
        process_env = os.environ.copy()
        if env:
            process_env.update(env)

        # CRITICAL: Set REDIS_CLUSTER_NODES for workers
        if 'REDIS_CLUSTER_NODES' not in process_env:
            process_env['REDIS_CLUSTER_NODES'] = 'localhost:6379'

        # Pass instance ID to worker processes
        from .instance import get_current_instance
        current_instance = get_current_instance()
        if current_instance:
            process_env['GLEITZEIT_INSTANCE_ID'] = current_instance.instance_id
            logger.debug(f"Passing instance ID to worker: {current_instance.instance_id}")

        # Create process with asyncio
        # Only use PIPEs if file logging is enabled, otherwise redirect to DEVNULL
        # to prevent pipe buffer deadlock when no drain tasks are created
        try:
            if self.file_logging_enabled:
                # Use PIPEs - we will create drain tasks to prevent deadlock
                stdout_dest = asyncio.subprocess.PIPE
                stderr_dest = asyncio.subprocess.PIPE
            else:
                # No file logging - redirect to DEVNULL to prevent pipe deadlock
                stdout_dest = asyncio.subprocess.DEVNULL
                stderr_dest = asyncio.subprocess.DEVNULL

            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=stdout_dest,
                stderr=stderr_dest,
                env=process_env,
                cwd=cwd,
                start_new_session=True  # Create new process group
            )

            # Create process info
            info = ProcessInfo(
                pid=process.pid,
                name=name,
                command=command,
                process=process,
                log_file=log_file if self.file_logging_enabled else None,
                started_at=datetime.now(),
                port=port,
                env=dict(env) if env else None,
                cwd=cwd,
            )

            # Start streaming output only if file logging is enabled (this prevents deadlock!)
            if self.file_logging_enabled:
                shared = RotatingLogFile(log_file, self.file_max_bytes, self.file_backups)
                info.stdout_task = asyncio.create_task(
                    self._stream_output(process.stdout, name, shared, "[STDOUT] ")
                )
                info.stderr_task = asyncio.create_task(
                    self._stream_output(process.stderr, name, shared, "[STDERR] ")
                )

            self.processes[name] = info

            # Wait a moment to check if it started successfully
            await asyncio.sleep(0.5)

            if process.returncode is not None:
                # Process died immediately
                logger.error(f"Process {name} died immediately with code {process.returncode}")
                del self.processes[name]
                raise RuntimeError(f"Process {name} failed to start")

            # Log message with or without log file reference
            if self.file_logging_enabled:
                logger.info(f"✅ Started {name} (PID: {process.pid}, Log: {log_file})")
            else:
                logger.info(f"✅ Started {name} (PID: {process.pid}, Logs: Redis only)")
            return info

        except Exception as e:
            logger.error(f"Failed to start {name}: {e}")
            raise

    @staticmethod
    def _signal_group(info: ProcessInfo, sig: int) -> None:
        """Send a signal to the child's whole process group.

        Children are started with start_new_session=True, so each one leads its own
        process group (pgid == pid). Signalling the group also reaches grandchildren
        such as subprocess-pool executors or uvicorn reloaders, which would otherwise
        be orphaned.
        """
        if info.process is not None and info.process.returncode is not None and AsyncProcessManager._pid_in_use(info.pid):
            # The process has exited and been reaped, and its PID belongs to another
            # process now - which may lead a process group of that number (every
            # worker does). Signalling "the group" would hit it. While the PID is
            # free, a group of that number can only be this process's leftovers.
            logger.debug(f"{info.name}: PID {info.pid} is in use by another process - not signalling its group")
            return
        try:
            os.killpg(info.pid, sig)
        except ProcessLookupError:
            pass  # Group already gone
        except PermissionError:
            # Not our group (should not happen) - fall back to the direct child only
            try:
                info.process.send_signal(sig)
            except ProcessLookupError:
                pass

    @staticmethod
    def _pid_in_use(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True                       # exists, someone else's
        return True

    async def stop_process(self, name: str, timeout: float = 10.0) -> bool:
        """Stop a process (and its process group) gracefully, killing it after `timeout`."""
        if name not in self.processes:
            return True

        info = self.processes[name]
        if info.process.returncode is not None:
            # Already dead - still clean up anything left in its group
            self._signal_group(info, signal.SIGKILL)
            del self.processes[name]
            return True

        logger.info(f"Stopping {name} (PID: {info.pid})")

        try:
            # Try graceful termination of the whole group
            self._signal_group(info, signal.SIGTERM)

            # Wait for termination with timeout
            try:
                await asyncio.wait_for(info.process.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                # Force kill if needed
                logger.warning(f"Process {name} didn't terminate within {timeout}s, killing...")
                self._signal_group(info, signal.SIGKILL)
                await info.process.wait()

            # Reap stragglers in the group (e.g. grandchildren that ignored SIGTERM)
            self._signal_group(info, signal.SIGKILL)

            # Cancel output streaming tasks
            if info.stdout_task:
                info.stdout_task.cancel()
            if info.stderr_task:
                info.stderr_task.cancel()

            del self.processes[name]
            logger.info(f"Stopped {name}")
            return True

        except Exception as e:
            logger.error(f"Error stopping {name}: {e}")
            return False

    async def stop_all(self, timeout: float = 10.0):
        """Stop all processes in parallel"""
        tasks = [self.stop_process(name, timeout=timeout) for name in list(self.processes.keys())]

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def kill_all_now(self):
        """Synchronously SIGKILL every managed process group (used on a second Ctrl+C)."""
        for info in list(self.processes.values()):
            if info.process is not None:
                self._signal_group(info, signal.SIGKILL)

    async def monitor_processes(self) -> Dict[str, Any]:
        """Monitor process health"""
        status = {}

        for name, info in list(self.processes.items()):
            # Handle attached processes (no subprocess object)
            if info.process is None:
                # Check if process is still running via PID
                try:
                    import psutil
                    if psutil.pid_exists(info.pid):
                        proc = psutil.Process(info.pid)
                        if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                            status[name] = {
                                'status': 'running',
                                'pid': info.pid,
                                'uptime': (datetime.now() - info.started_at).total_seconds(),
                                'port': info.port
                            }
                        else:
                            status[name] = {
                                'status': 'dead',
                                'exit_code': -1,
                                'died_at': datetime.now().isoformat()
                            }
                            logger.error(f"Attached process {name} is dead/zombie")
                            del self.processes[name]
                    else:
                        status[name] = {
                            'status': 'dead',
                            'exit_code': -1,
                            'died_at': datetime.now().isoformat()
                        }
                        logger.error(f"Attached process {name} no longer exists")
                        del self.processes[name]
                except Exception:
                    # If we can't check, assume running
                    status[name] = {
                        'status': 'running',
                        'pid': info.pid,
                        'uptime': (datetime.now() - info.started_at).total_seconds(),
                        'port': info.port
                    }
            else:
                # Handle normal subprocess objects
                returncode = info.process.returncode

                if returncode is None:
                    # Still running
                    status[name] = {
                        'status': 'running',
                        'pid': info.pid,
                        'uptime': (datetime.now() - info.started_at).total_seconds(),
                        'port': info.port
                    }
                else:
                    # Process died
                    status[name] = {
                        'status': 'dead',
                        'exit_code': returncode,
                        'died_at': datetime.now().isoformat()
                    }

                    if returncode == EXIT_STOPPED:
                        logger.info(f"Process {name} stopped on request")
                    else:
                        logger.error(f"Process {name} died with code {returncode}")

                    # Clean up
                    del self.processes[name]

        return status

    async def restart_process(self, name: str) -> bool:
        """Restart a process"""
        if name not in self.processes:
            logger.error(f"Process {name} not found")
            return False

        info = self.processes[name]

        # Stop it first
        await self.stop_process(name)

        # Start it again - with the environment and directory it was started with
        # (they used to be dropped)
        try:
            await self.start_process(name, info.command, env=info.env, port=info.port, cwd=info.cwd)
            return True
        except Exception as e:
            logger.error(f"Failed to restart {name}: {e}")
            return False

    def get_process_info(self, name: str) -> Optional[ProcessInfo]:
        """Get information about a process"""
        return self.processes.get(name)

    def list_processes(self) -> List[str]:
        """List all managed processes"""
        return list(self.processes.keys())


class AsyncServiceManager:
    """High-level service management using AsyncProcessManager"""

    def __init__(self, config: dict = None, log_dir: Path = None, config_file: str = None, redis_url: str = None):
        self.config = config or {}
        self.config_file = config_file or 'gleitzeit.yaml'
        self.redis_url = redis_url or os.environ.get('REDIS_URL', 'redis://localhost:6379')

        # Use ConfigurationManager as per the plan!
        from .config_manager import ConfigurationManager
        self.config_manager = ConfigurationManager(
            config_file=self.config_file,
            cli_args={}  # Could be populated from CLI
        )

        # Get file logging configuration
        logging_config = self.config_manager.get_all_config().get('logging', {})
        file_logging_enabled = logging_config.get('file_logging_enabled', False)

        def setting(key, default):
            try:
                return int(logging_config.get(key, default))
            except (TypeError, ValueError):
                return default
        self.process_manager = AsyncProcessManager(
            log_dir, file_logging_enabled=file_logging_enabled,
            file_max_bytes=setting('file_max_bytes', 10 * 1024 * 1024),
            file_backups=setting('file_backups', 3), file_keep=setting('file_keep', 5))
        self.python_path = sys.executable

        # Load handler configurations using ConfigurationManager
        self.handler_configs = {}
        self._load_handler_configs()

        # Initialize Redis client for config storage
        self.redis_client = None
        self._init_redis()

        # Initialize SmartProcessManager for service registry
        self.smart_manager = None
        self.existing_services = {}

        # process name -> (effective worker config, instance index), used for restarts
        self.worker_specs: Dict[str, tuple] = {}

    def _init_redis(self):
        """Initialize Redis client for configuration storage"""
        try:
            self.redis_client = redis.Redis.from_url(self.redis_url, decode_responses=True)
            self.redis_client.ping()
        except Exception as e:
            logger.warning(f"Failed to connect to Redis: {e}")
            self.redis_client = None

    def _is_port_in_use(self, port: int, host: str = '0.0.0.0') -> bool:
        """Check if a port is already in use"""
        import socket as sock_module
        try:
            with sock_module.socket(sock_module.AF_INET, sock_module.SOCK_STREAM) as s:
                s.setsockopt(sock_module.SOL_SOCKET, sock_module.SO_REUSEADDR, 1)
                s.bind((host, port))
                return False
        except OSError:
            return True

    def _get_network_hostname(self, bind_host: str) -> str:
        """Get network-accessible hostname for service registration"""
        # If explicitly binding to localhost/127.0.0.1, use that
        if bind_host in ['127.0.0.1', 'localhost']:
            return bind_host

        # If binding to 0.0.0.0, determine the best network address
        if bind_host == '0.0.0.0':
            try:
                # Try to get the hostname that other machines can use to reach us
                hostname = socket.gethostname()
                # Verify it resolves to a real IP
                socket.gethostbyname(hostname)
                return hostname
            except (socket.gaierror, OSError):
                try:
                    # Fallback: get local IP by connecting to a remote address
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                        s.connect(('8.8.8.8', 80))
                        local_ip = s.getsockname()[0]
                        return local_ip
                except OSError:
                    # Final fallback
                    return 'localhost'

        # For any other specific IP, use as-is
        return bind_host

    async def _init_smart_manager(self):
        """Initialize SmartProcessManager for service registry"""
        from .process_manager import SmartProcessManager
        from .instance import initialize_instance, get_current_instance

        try:
            # Initialize instance if not already done
            if not get_current_instance():
                initialize_instance(
                    instance_name="gleitzeit-native",
                    role="standalone",
                    port_offset=0
                )
                logger.info("Initialized instance identity for service registry")

            self.smart_manager = SmartProcessManager(config=self.config, redis_url=self.redis_url)
            await self.smart_manager.initialize()

            self.existing_services = await self._find_running_local_workers()
            for name, info in self.existing_services.items():
                logger.info(f"  - already running: {name} (PID {info.get('pid')})")
        except Exception as e:
            import traceback
            logger.warning(f"Failed to initialize SmartProcessManager: {e}")
            logger.warning(f"Traceback: {traceback.format_exc()}")
            self.smart_manager = None

    async def _find_running_local_workers(self) -> Dict[str, Dict[str, Any]]:
        """Return workers registered in Redis that are live Gleitzeit processes on this host.

        Workers refresh `{shard:0}:worker:registry:{type}:{id}` every heartbeat (60s TTL)
        with their hostname and OS pid. Entries from other hosts are ignored (multi-machine
        setups), and a pid only counts if that process is really a Gleitzeit worker, so a
        reused pid can't block startup.
        """
        import psutil
        import redis.asyncio as aioredis

        from .worker_registry import node_id
        this_host = socket.gethostname()
        this_node = node_id()
        running: Dict[str, Dict[str, Any]] = {}
        client = aioredis.from_url(self.redis_url, decode_responses=True)
        try:
            for info in await list_registered(client):
                key = info["key"]
                if info.get('host') != this_host:
                    continue
                # another node on this host (GLEITZEIT_NODE_ID) is not "already running"
                node = (info.get('worker_id') or '').partition('@')[2]
                if node and node != this_node:
                    continue
                try:
                    pid = int(info.get('pid', 0))
                    proc = psutil.Process(pid)
                    cmdline = ' '.join(proc.cmdline())
                except (ValueError, psutil.Error):
                    continue
                if proc.status() == psutil.STATUS_ZOMBIE or 'gleitzeit.workers' not in cmdline:
                    continue
                running[info.get('worker_id', key)] = info
        finally:
            await client.aclose()
        return running

    def _load_handler_configs(self):
        """Load handler configurations from gleitzeit.yaml"""
        try:
            # Use ConfigurationManager's loaded config instead of opening file again
            full_config = self.config_manager.yaml_config

            # Extract handler configurations
            handlers_section = full_config.get('handlers', {})

            for handler_name, handler_config in handlers_section.items():
                if handler_name == 'global':
                    continue

                protocol = f"{handler_name}/v1"
                # Store the FULL handler configuration, not just the 'config' section
                # This includes 'execution', 'config', and any other sections
                self.handler_configs[protocol] = handler_config.copy()

                # For backward compatibility, if there's a config section, merge it at the top level
                if 'config' in handler_config:
                    # Merge config section keys into top level for backward compatibility
                    config_section = handler_config['config']
                    for key, value in config_section.items():
                        # Don't override execution or other top-level sections
                        if key not in self.handler_configs[protocol]:
                            self.handler_configs[protocol][key] = value

            if self.handler_configs:
                logger.info(f"Loaded handler configs for: {list(self.handler_configs.keys())}")
            else:
                logger.info("No handler configurations found in config file")

        except Exception as e:
            logger.warning(f"Failed to load handler configs from {self.config_file}: {e}")
            self.handler_configs = {}

    async def start_worker(self, worker_config: dict, index: int = 0):
        """Start one instance of a worker from its (already CLI-overridden) configuration.

        `index` distinguishes instances when a worker type has `count > 1`:
        process name `worker_{type}-{index}`, worker id `{type}-{index}`.
        """
        worker_type = worker_config.get('worker_type')
        worker_class = worker_config.get('worker_class')
        from .worker_registry import make_worker_id
        worker_id = make_worker_id(worker_type, index)     # distinct per machine (consumer names)
        process_name = f"worker_{worker_type}-{index}"

        # Remember the effective config so monitor_loop restarts the worker identically
        # (including CLI overrides such as --api-host / --api-port).
        self.worker_specs[process_name] = (worker_config, index)

        from .redis_cluster import redis_node
        redis_nodes = redis_node(self.redis_url)     # host:port; workers connect with the full URL

        # Build complete configuration including handler configs
        full_config = {
            'worker_type': worker_type,
            'worker_class': worker_class,
            'worker_id': worker_id,
            'max_concurrent': worker_config.get('max_concurrent', 10),
            'batch_size': worker_config.get('batch_size', 10),
            'block_timeout': worker_config.get('block_timeout', 5000),
            'shards': list(range(16)),  # All shards
            'redis_url': self.redis_url,
            'redis_cluster_nodes': [redis_nodes],
            'extra': worker_config.get('extra', {})  # Include extra config (e.g., host/port for API worker)
        }

        # Add handler configurations if available
        if self.handler_configs:
            # Deep copy to avoid modifying original
            full_config['handler_configs'] = {
                protocol: config.copy() for protocol, config in self.handler_configs.items()
            }

        # Merge worker-specific handler configs if present
        if 'handler_configs' in worker_config:
            if 'handler_configs' not in full_config:
                full_config['handler_configs'] = {}
            # Deep merge worker configs with global configs
            for protocol, worker_handler_config in worker_config['handler_configs'].items():
                if protocol in full_config['handler_configs']:
                    # Merge worker config with global config (worker overrides specific keys)
                    merged_config = full_config['handler_configs'][protocol].copy()
                    merged_config.update(worker_handler_config)
                    full_config['handler_configs'][protocol] = merged_config
                else:
                    # New protocol config from worker
                    full_config['handler_configs'][protocol] = worker_handler_config

        # Store configuration in Redis if available
        if self.redis_client:
            try:
                config_key = f"worker:config:{worker_id}:{uuid.uuid4().hex[:8]}"
                config_json = json.dumps(full_config)
                self.redis_client.setex(config_key, 3600, config_json)  # 1 hour expiry

                # Use config-key based startup (preferred)
                command = [
                    self.python_path, "-m", "gleitzeit.workers.runner",
                    "--config-key", config_key,
                    "--redis-url", self.redis_url
                ]

                logger.info(f"Starting worker {worker_id} with config key {config_key}")
                if self.handler_configs:
                    logger.info(f"  Handler configs included for: {list(self.handler_configs.keys())}")

            except Exception as e:
                logger.warning(f"Failed to store config in Redis: {e}, falling back to CLI args")
                # Fall back to CLI arguments
                command = self._build_fallback_command(worker_config, worker_class, worker_id)
        else:
            # No Redis available, use CLI arguments
            command = self._build_fallback_command(worker_config, worker_class, worker_id)

        env = {
            'REDIS_URL': self.redis_url,
            'REDIS_CLUSTER_NODES': redis_nodes,
            'LOG_LEVEL': 'INFO'
        }
        # Every worker reads the same config file serve loaded (e.g. `serve -c x.yaml`)
        if self.config_file and os.path.isfile(str(self.config_file)):
            env['GLEITZEIT_CONFIG'] = os.path.abspath(str(self.config_file))

        result = await self.process_manager.start_process(
            process_name, command, env=env
        )

        # Register in service registry
        if result and self.smart_manager:
            await self.smart_manager.register_service(process_name, {
                "pid": str(result.pid),
                "worker_type": worker_type,
                "worker_id": worker_id,
                "started_at": datetime.now().isoformat(),
                "mode": "native"
            })

        return result

    def _build_fallback_command(self, worker_config, worker_class, worker_id):
        """Build fallback command using CLI arguments"""
        return [
            self.python_path, "-m", "gleitzeit.workers.runner",
            "--worker-class", worker_class,
            "--worker-id", worker_id,
            "--worker-type", worker_config.get('worker_type'),
            "--redis-url", self.redis_url,
            "--shards", "0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15",
            "--max-concurrent", str(worker_config.get('max_concurrent', 10)),
            "--batch-size", str(worker_config.get('batch_size', 10)),
            "--block-timeout", str(worker_config.get('block_timeout', 5000))
        ]

    async def start_loki_exporter(self, loki_config: dict):
        """Start the Loki exporter worker as a standalone process"""
        redis_url = self.redis_url       # the Redis serve uses (--redis-url / REDIS_URL)
        loki_url = loki_config.get('url', 'http://localhost:3100')
        batch_size = loki_config.get('batch_size', 100)
        poll_interval = loki_config.get('poll_interval', 5)

        command = [
            sys.executable, "-m", "gleitzeit.workers.loki_exporter_worker",
            "--redis-url", redis_url,
            "--loki-url", loki_url,
            "--batch-size", str(batch_size),
            "--poll-interval", str(poll_interval)
        ]

        logger.info(f"Starting loki_exporter: {' '.join(command)}")

        result = await self.process_manager.start_process(
            name="loki_exporter",
            command=command,
            port=None  # Loki exporter doesn't need a port
        )

        # Register in service registry
        if result and self.smart_manager:
            await self.smart_manager.register_service("loki_exporter", {
                "pid": str(result.pid),
                "worker_type": "loki_exporter",
                "worker_id": "loki_exporter",
                "started_at": datetime.now().isoformat(),
                "mode": "native"
            })

    async def start_redis_monitor(self, monitor_config: dict):
        """Start the Redis monitor worker as a standalone process"""
        redis_url = self.redis_url       # the Redis serve uses (--redis-url / REDIS_URL)
        # interval and history from redis.monitoring (the monitor reads the file;
        # given here only when set)
        command = [sys.executable, "-m", "gleitzeit.workers.redis_monitor_worker", "--redis-url", str(redis_url),
                   "--config", str(self.config_file)]
        interval = monitor_config.get('interval_seconds') or monitor_config.get('check_interval')
        if interval:
            command += ["--interval", str(interval)]
        if monitor_config.get('keep_hours'):
            command += ["--keep-hours", str(monitor_config['keep_hours'])]

        logger.info(f"Starting redis_monitor: {' '.join(command)}")

        result = await self.process_manager.start_process(
            name="redis_monitor",
            command=command,
            port=None  # Redis monitor doesn't need a port
        )

        # Register in service registry
        if result and self.smart_manager:
            await self.smart_manager.register_service("redis_monitor", {
                "pid": str(result.pid),
                "worker_type": "redis_monitor",
                "worker_id": "redis_monitor",
                "started_at": datetime.now().isoformat(),
                "mode": "native"
            })

    def _apply_overrides(self, worker_config: dict, cli_overrides: dict) -> Optional[dict]:
        """
        Apply CLI flags to worker configuration.

        Returns None if worker should be skipped based on CLI flags.
        """
        config = worker_config.copy()
        config['extra'] = dict(config.get('extra') or {})  # don't mutate the shared YAML dict
        worker_type = config.get('worker_type')

        # Filter workers based on mode flags
        if cli_overrides.get('api_only') and worker_type not in ['api', 'ui']:
            return None  # Skip non-API/UI workers
        if cli_overrides.get('workers_only') and worker_type in ['api', 'ui']:
            return None  # Skip API/UI workers
        if cli_overrides.get('no_ui') and worker_type == 'ui':
            return None  # Skip UI worker
        if cli_overrides.get('no_api') and worker_type == 'api':
            return None  # Skip API worker
        if cli_overrides.get('no_workers') and worker_type not in ['api', 'ui']:
            return None  # Skip processing workers

        # Apply type-specific overrides
        if 'extra' not in config:
            config['extra'] = {}

        if worker_type == 'api':
            if cli_overrides.get('api_port'):
                config['extra']['port'] = cli_overrides['api_port']
            if cli_overrides.get('api_host'):
                config['extra']['host'] = cli_overrides['api_host']
            if cli_overrides.get('dev_mode'):
                config['extra']['dev_mode'] = True

        elif worker_type == 'ui':
            if cli_overrides.get('ui_port'):
                config['extra']['port'] = cli_overrides['ui_port']
            if cli_overrides.get('ui_host'):
                config['extra']['host'] = cli_overrides['ui_host']
            if cli_overrides.get('api_port'):
                config['extra']['api_port'] = cli_overrides['api_port']
            if cli_overrides.get('api_host'):
                # The UI proxies to the API; tell it where the API actually listens
                config['extra']['api_host'] = cli_overrides['api_host']
            if cli_overrides.get('dev_mode'):
                config['extra']['dev_mode'] = True

        return config

    async def start_essential_workers(self, cli_overrides: dict = None):
        """
        Start all configured workers from YAML.

        This is the NEW unified approach - treats API, UI, and processing
        workers all the same way!
        """
        workers = self.config.get('workers', [])

        if cli_overrides is None:
            cli_overrides = {}

        # Track which workers failed to start
        failed_workers = []
        started_workers = []

        # Start ALL workers defined in configuration (including API/UI!)
        for worker_config in workers:
            worker_type = worker_config.get('worker_type')

            # Skip loki_exporter worker type - it's handled separately as a standalone process
            if worker_type == 'loki_exporter':
                continue

            # Apply CLI overrides and check if worker should be started
            config = self._apply_overrides(worker_config, cli_overrides)
            if config is None:
                logger.info(f"Skipping worker {worker_type} due to CLI flags")
                continue

            count = int(config.get('count', 1) or 1)
            if worker_type in ('api', 'ui') and count > 1:
                # Several instances would compete for the same port
                logger.warning(f"Ignoring count={count} for {worker_type}: it binds a fixed port")
                count = 1

            for index in range(count):
                name = f"{worker_type}-{index}"
                try:
                    await self.start_worker(config, index)
                    started_workers.append(name)
                except Exception as e:
                    logger.error(f"Failed to start worker {name}: {e}")
                    failed_workers.append(name)
                    # Continue with next worker instead of failing completely

        # Log summary of startup results
        if started_workers:
            logger.info(f"✅ Successfully started {len(started_workers)} worker(s): {', '.join(started_workers)}")
        if failed_workers:
            logger.warning(f"⚠️  Failed to start {len(failed_workers)} worker(s): {', '.join(failed_workers)}")
            logger.warning("   Other workers will continue running")

        return started_workers, failed_workers

    async def start_all(self, api_port: int = 8000, ui_port: int = 8004, no_ui: bool = False,
                        dev_mode: bool = False, restart: bool = False, no_workers: bool = False,
                        no_api: bool = False, api_host: str = "0.0.0.0", ui_host: str = "0.0.0.0",
                        api_only: bool = False, workers_only: bool = False):
        """
        Start all services using unified worker architecture.

        This simplified version treats API, UI, and processing workers uniformly!
        """
        # Initialize SmartProcessManager for service registry
        await self._init_smart_manager()

        # Validate sharding configuration consistency across instances
        try:
            await validate_sharding_config(self.smart_manager.redis)
            logger.info("✅ Sharding configuration validated")
        except ShardingConfigurationError as e:
            logger.error(f"❌ {e}")
            raise SystemExit(1)

        # Refuse to start a second set of workers next to a running one on this host.
        # (--restart has already stopped the old services before we get here.)
        if self.existing_services:
            raise ServicesAlreadyRunning(self.existing_services)

        # Build CLI overrides dict (the effective ports: serve applied --port-offset)
        cli_overrides = {
            'api_port': api_port,
            'ui_port': ui_port,
            'api_host': api_host,
            'ui_host': ui_host,
            'dev_mode': dev_mode,
            'no_ui': no_ui,
            'no_api': no_api,
            'no_workers': no_workers,
            'api_only': api_only,
            'workers_only': workers_only,
        }

        # Start ALL workers from config (API, UI, and processing workers!)
        # This is the new unified approach - no special cases!
        started, failed = await self.start_essential_workers(cli_overrides)

        await self.start_optional_processes()

        # NOTE: serve no longer launches the Component Orchestrator. It started a second,
        # complete set of workers (bound to 0.0.0.0, using whatever `python` was on PATH)
        # next to the ones started above.

        return {'started': started, 'failed': failed}

    async def start_optional_processes(self) -> Dict[str, str]:
        """The processes that are not workers: the Loki exporter (if enabled) and
        the Redis monitor (unless disabled). One that fails to start is reported;
        the server runs on - a bad argument to the Redis monitor once stopped every
        service. Returns {name: "started" | "off" | "failed: ..."}."""
        result: Dict[str, str] = {}
        logging_config = self.config_manager.get_value('logging') or {}
        loki_config = logging_config.get('loki', {})
        if loki_config.get('enabled', False):
            logger.info("🚀 Starting Loki exporter...")
            try:
                await self.start_loki_exporter(loki_config)
                result["loki_exporter"] = "started"
            except Exception as e:
                logger.error(f"The Loki exporter did not start: {e}", exc_info=True)
                result["loki_exporter"] = f"failed: {e}"
        else:
            result["loki_exporter"] = "off"

        redis_config = self.config_manager.get_value('redis') or {}
        monitor_config = redis_config.get('monitoring') or {}
        if monitor_config.get('enabled', True):
            logger.info("🚀 Starting Redis monitor...")
            try:
                await self.start_redis_monitor(monitor_config)
                result["redis_monitor"] = "started"
            except Exception as e:
                logger.error(f"The Redis monitor did not start: {e}", exc_info=True)
                result["redis_monitor"] = f"failed: {e}"
        else:
            result["redis_monitor"] = "off"
        return result

    async def stop_all(self, timeout: float = 10.0):
        """Stop all services we started and remove them from the service registry"""
        # Collect names BEFORE stopping: stop_process removes entries from `processes`.
        started_services = [
            name for name, info in self.process_manager.processes.items()
            if info.process is not None
        ]

        await self.process_manager.stop_all(timeout=timeout)

        if self.smart_manager:
            for service_name in started_services:
                try:
                    await self.smart_manager.unregister_service(service_name)
                except Exception as e:
                    logger.warning(f"Failed to unregister {service_name}: {e}")

    def kill_all_now(self):
        """Immediately SIGKILL all managed process groups (second Ctrl+C)."""
        self.process_manager.kill_all_now()

    # waits between attempts to bring back a worker that keeps failing to start
    RESTART_BACKOFF_START = 5.0
    RESTART_BACKOFF_MAX = 300.0

    async def monitor_loop(self, auto_restart=True, max_restarts: int = 3, window_seconds: float = 300):
        """
        Monitor worker processes and restart dead ones - until they are back.

        A worker is restarted with the exact configuration it was started with
        (including CLI overrides): at once for its first `max_restarts` deaths
        within `window_seconds`, then with growing waits (5 s, 10 s, 20 s, ... up
        to 5 min) - it is never given up. It used to be: a restart that failed
        (the worker died at once - Redis refusing writes for a while) dropped the
        worker from the watched processes, so it was never tried again; after 3
        deaths in 5 minutes it was left down. The reconciliation worker stayed
        down that way, and with it the detection of lost tasks.
        """
        state = {"restarts": {}, "down": {}}
        loop = asyncio.get_running_loop()
        while True:
            await self._monitor_once(state, loop.time(), auto_restart, max_restarts, window_seconds)
            await asyncio.sleep(5)

    async def _monitor_once(self, state: Dict[str, Any], now: float, auto_restart: bool = True,
                            max_restarts: int = 3, window_seconds: float = 300) -> None:
        """One round: note the workers that died, start those whose time has come.

        state["restarts"]: name -> times it was restarted; state["down"]: name ->
        (when to try next, the wait after a failed try) for workers to bring back."""
        restarts: Dict[str, List[float]] = state["restarts"]
        down: Dict[str, Any] = state["down"]
        status = await self.process_manager.monitor_processes()
        for name, info in status.items():
            if info.get('status') != 'dead' or name in down:
                continue
            if info.get('exit_code') == EXIT_STOPPED:
                logger.info(f"Worker {name} was stopped on request - not restarting it")
                continue
            logger.error(f"Worker {name} died with exit code {info.get('exit_code')}")
            if not auto_restart or name not in self.worker_specs:
                continue
            recent = [t for t in restarts.get(name, []) if now - t < window_seconds]
            restarts[name] = recent
            if len(recent) < max_restarts:
                down[name] = (now, self.RESTART_BACKOFF_START)
            else:
                logger.error(f"{name} died {len(recent)} times within {window_seconds:.0f}s - "
                             f"restarting it in {self.RESTART_BACKOFF_START:.0f}s")
                down[name] = (now + self.RESTART_BACKOFF_START, self.RESTART_BACKOFF_START * 2)

        for name, (when, wait) in list(down.items()):
            if when > now:
                continue
            worker_config, index = self.worker_specs[name]
            restarts.setdefault(name, []).append(now)
            logger.info(f"Restarting {name}")
            try:
                await self.start_worker(worker_config, index)
                del down[name]
            except Exception as e:
                logger.error(f"Failed to restart {name}: {e} - trying again in {wait:.0f}s")
                down[name] = (now + wait, min(wait * 2, self.RESTART_BACKOFF_MAX))


# Export for use in CLI
__all__ = ['AsyncProcessManager', 'AsyncServiceManager']