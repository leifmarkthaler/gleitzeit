"""
Python code execution handler.

Every Python task runs in its own process via the task runner
(handlers/python_runner.py); the handler only decides *how* that process is
started. Configure it in gleitzeit.yaml under handlers.python:

    execution:
      mode: subprocess          # or: container
      container:                # used by mode: container
        image: gleitzeit:<version>
        network: none           # "none" = no network; e.g. "bridge" to allow it
        memory: 512m
        cpus: 1.0
        pids_limit: 128

subprocess (default) - "trusted code"
    A fresh process per task on the worker's machine, with the worker's user
    rights (files, network). It does NOT get the worker's environment (Redis URL,
    API keys, ...): only PATH/HOME/USER/LANG/TMPDIR plus the task's own `env`.

container - "untrusted code"
    A fresh, hardened Docker container per task from the Gleitzeit image: no
    network (unless configured), read-only root filesystem, no capabilities,
    no-new-privileges, unprivileged user, memory/CPU/process limits. If Docker
    or the image is not available the task FAILS - it is never silently run on
    the host instead.

Errors raised by task code fail the task and are not retried (see the retry docs).
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import logging

from . import task_guard
from .base import BaseHandler
from .registry import HandlerRegistry
from ..core import files as run_files
from .python_runner import CODE_FILE, INPUTS_FILE, RESULT_FILE
from .. import __version__
from ..core.models import Task, TaskResult, TaskStatus
from ..core.errors import GleitzeitError, ErrorCode, TaskTimeoutError, HandlerExecutionError

logger = logging.getLogger(__name__)

# Environment variables passed through to task processes in subprocess mode
# GLEITZEIT_API_URL: the API of the serve this task runs under (set by serve) -
# task code using GleitzeitClient() reached localhost:8000 otherwise, another
# Gleitzeit's when this one runs on other ports (found 0.5.9: a planner task of
# a test server on port 8100 called the server on 8000). No credentials.
_PASSTHROUGH_ENV = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TZ", "SYSTEMROOT",
                    "GLEITZEIT_API_URL")

_CONTAINER_DEFAULTS = {
    "image": f"gleitzeit:{__version__}",
    "network": "none",
    "memory": "512m",
    "cpus": 1.0,
    "pids_limit": 128,
}

_MAX_CAPTURED_OUTPUT = 64 * 1024  # bytes of stdout/stderr kept per task


def _read_result(path: Path) -> str:
    """The task's result file - what the task process (in container mode: the
    container, through /work) left there. Not followed if it is a link, not
    waited on if it is a pipe, not read past the largest value a result may
    be: a link to /dev/zero filled the worker's memory, a FIFO blocked it - all
    its tasks and its heartbeat - and a link to a file of the host read that
    file as the worker's user (audit 0.5.6, S3)."""
    import stat
    from ..core.blobs import MAX_VALUE
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError as e:
        raise ValueError(f"the task's result file cannot be read as a file: {e.strerror}")
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("the task's result is not a regular file")
        limit = MAX_VALUE
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"the task's result is larger than {limit // 1048576} MB (storage.max_value_mb)")
    return data.decode("utf-8")


@HandlerRegistry.register
class PythonHandler(BaseHandler):
    """Run Python code (python/execute) and expressions (python/eval)."""

    def __init__(self, config: Optional[Dict] = None):
        super().__init__(config)
        execution = self.config.get('execution') or {}
        # 'execution.mode' (gleitzeit.yaml); 'execution_mode' kept for older configs
        self.mode = execution.get('mode') or self.config.get('execution_mode') or 'subprocess'
        if self.mode not in ('subprocess', 'container'):
            logger.warning(f"Unknown python execution mode '{self.mode}', using 'subprocess'")
            self.mode = 'subprocess'
        self.container = {**_CONTAINER_DEFAULTS, **(execution.get('container') or {})}
        self.default_timeout = self.config.get('default_timeout', 300)
        logger.info(f"Python handler: execution mode '{self.mode}'")

    def replay_defaults(self):
        mode = {"mode": self.mode}
        if self.mode == "container":
            mode["image"] = str(self.container.get("image"))
        return {"always": mode}

    @classmethod
    def get_capabilities(cls) -> Dict[str, Any]:
        """Get Python handler capabilities"""
        return {
            'protocol': 'python/v1',
            'task_types': ['python', 'script', 'py'],  # For backward compatibility
            'methods': {
                'python/execute': {
                    'description': 'Execute Python code block',
                    'required': ['code'],
                    'optional': ['inputs', 'timeout', 'env', 'files']
                },
                'python/eval': {
                    'description': 'Evaluate Python expression',
                    'required': ['expression'],
                    'optional': ['context', 'timeout']
                }
            }
        }

    async def execute(self, task: Task) -> TaskResult:
        """Execute Python task"""
        start_time = asyncio.get_event_loop().time()
        metric_start = None

        try:
            if self.metrics:
                metric_start = await self.metrics.record_task_start()

            await self.validate(task)

            if task.method == 'python/execute':
                code = task.params['code']
                inputs = task.params.get('inputs', {})
            elif task.method == 'python/eval':
                # An expression is evaluated with `context` as its variables
                code = f"result = eval({task.params['expression']!r}, {{}}, dict(inputs))"
                inputs = task.params.get('context', {})
            else:
                raise GleitzeitError(
                    f"Unknown method: {task.method}",
                    code=ErrorCode.METHOD_NOT_SUPPORTED,
                    data={'task_id': task.id, 'method': task.method}
                )

            result, output = await self.run_code(task, code, inputs, task.params.get('env') or {})

            if self.metrics:
                await self.metrics.record_task_end(metric_start, success=True)

            return self.create_result(
                task=task,
                status=TaskStatus.COMPLETED,
                result=result,
                # stdout/stderr of the code - kept out of the result itself
                metadata=output,
                duration_seconds=asyncio.get_event_loop().time() - start_time
            )

        except GleitzeitError as e:
            if self.metrics:
                await self.metrics.record_task_end(metric_start, success=False, error=e)

            if isinstance(e, HandlerExecutionError):
                metadata = {
                    'error_type': 'HandlerExecutionError',
                    'handler_type': e.handler_type,
                    'original_error': e.original_error,
                    'original_error_type': e.original_error_type,
                    'error_code': e.code.value,
                    'error_data': e.data
                }
            else:
                metadata = {'error_code': e.code.value, 'error_data': e.data}

            return self.create_result(
                task=task,
                status=TaskStatus.FAILED,
                error=str(e),
                metadata=metadata,
                duration_seconds=asyncio.get_event_loop().time() - start_time
            )

        except Exception as e:
            if self.metrics:
                await self.metrics.record_task_end(metric_start, success=False, error=e)
            logger.error(f"Python execution failed: {e}", exc_info=True)

            handler_error = HandlerExecutionError(
                message=f"Python handler execution failed: {e}",
                task_id=task.id,
                handler_type="python",
                original_error=str(e),
                original_error_type=type(e).__name__
            )
            return self.create_result(
                task=task,
                status=TaskStatus.FAILED,
                error=str(handler_error),
                metadata={
                    'error_type': 'HandlerExecutionError',
                    'handler_type': 'python',
                    'original_error': str(e),
                    'original_error_type': type(e).__name__
                },
                duration_seconds=asyncio.get_event_loop().time() - start_time
            )

    # ------------------------------------------------------------------ running code

    async def run_code(self, task: Task, code: str, inputs: Dict[str, Any],
                       env: Dict[str, Any]) -> Tuple[Any, Dict[str, str]]:
        """Run code in a fresh process; returns (result, {'stdout':..., 'stderr':...}).

        Raises HandlerExecutionError for errors in the code, TaskTimeoutError on timeout.
        """
        timeout = task.timeout or self.default_timeout

        with tempfile.TemporaryDirectory(prefix="gleitzeit-task-") as tmp:
            work = Path(tmp)
            (work / CODE_FILE).write_text(code)
            (work / INPUTS_FILE).write_text(json.dumps(inputs or {}))

            out_dir = run_files.output_dir_of(task.params)     # files the task writes there are kept
            in_dir = run_files.input_dir_of(task.params)       # files it reads (files:)
            if self.mode == 'container':
                argv, proc_env, cleanup = self._container_command(task, work, env, out_dir, in_dir)
            else:
                argv = [sys.executable, "-m", "gleitzeit.handlers.python_runner", str(work)]
                proc_env, cleanup = self._task_env(env), None
                if out_dir:
                    proc_env[run_files.ENV] = out_dir
                if in_dir:
                    proc_env[run_files.INPUT_ENV] = in_dir

            # under the guard: the task process dies with this worker (handlers/task_guard.py);
            # a container is stopped first - a killed `docker run` leaves it running
            then = getattr(cleanup, "orphan_command", None)
            try:
                process = await task_guard.start(     # own process group: a timeout kills everything
                    argv, then, watches_itself=self.mode != 'container',   # the runner watches itself
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=proc_env,
                )
            except FileNotFoundError as e:
                raise self._error(task, f"Cannot start {argv[0]}: {e}")

            try:
                stdout, stderr = await asyncio.wait_for(
                    task_guard.communicate_capped(process, None, _MAX_CAPTURED_OUTPUT), timeout=timeout)
            except asyncio.TimeoutError:
                await self._kill(process, cleanup)
                raise TaskTimeoutError(task_id=task.id, timeout=timeout, task_name=task.name)
            except asyncio.CancelledError:
                await self._kill(process, cleanup)
                raise

            output = {k: v.decode('utf-8', errors='replace')[-_MAX_CAPTURED_OUTPUT:]
                      for k, v in (('stdout', stdout), ('stderr', stderr)) if v}

            result_path = work / RESULT_FILE
            if not result_path.exists():
                detail = (output.get('stderr') or '').strip().splitlines()
                raise self._error(
                    task,
                    detail[-1] if detail else f"Task process exited with code {process.returncode} without a result",
                    traceback=output.get('stderr', ''))
            try:
                envelope = json.loads(_read_result(result_path))
            except ValueError as e:                     # not a file, too large, not JSON
                raise self._error(task, str(e))

        if not envelope.get('success'):
            raise self._error(task, envelope.get('error') or 'Unknown error',
                              traceback=envelope.get('traceback', ''), output=output)
        return envelope.get('result'), output

    def _task_env(self, task_env: Dict[str, Any]) -> Dict[str, str]:
        """Minimal environment for a task process: no worker secrets."""
        env = {k: os.environ[k] for k in _PASSTHROUGH_ENV if k in os.environ}
        env["PYTHONUNBUFFERED"] = "1"
        env.update({str(k): str(v) for k, v in task_env.items()})
        return env

    def _container_command(self, task: Task, work: Path, task_env: Dict[str, Any],
                           out_dir: Optional[str] = None,
                           in_dir: Optional[str] = None) -> Tuple[List[str], Dict[str, str], Any]:
        """`docker run` command for a hardened, single-use task container."""
        docker = shutil.which("docker")
        if not docker:
            raise self._error(task, "Python execution mode 'container' needs Docker, "
                                    "but the docker command was not found")
        c = self.container
        name = f"gleitzeit-task-{uuid.uuid4().hex[:12]}"
        uid = os.getuid() if hasattr(os, "getuid") else 1000
        user = f"{uid}:{os.getgid()}" if uid != 0 else "65534:65534"
        if uid == 0:
            os.chmod(work, 0o777)  # let the unprivileged container user write result.json

        argv = [
            docker, "run", "--rm", "--name", name,
            "--network", str(c["network"]),
            "--read-only", "--tmpfs", "/tmp:rw,size=64m",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", user,
            "--memory", str(c["memory"]), "--cpus", str(c["cpus"]),
            "--pids-limit", str(c["pids_limit"]),
            "-e", "PYTHONUNBUFFERED=1", "-e", "HOME=/tmp",
            "-v", f"{work}:/work",
            "--entrypoint", "python",
        ]
        if out_dir:                       # the task's output folder, writable inside the read-only container
            argv[-2:-2] = ["-v", f"{out_dir}:/output", "-e", f"{run_files.ENV}=/output"]
        if in_dir:                        # the files it reads, read-only
            argv[-2:-2] = ["-v", f"{in_dir}:/input:ro", "-e", f"{run_files.INPUT_ENV}=/input"]
        for k, v in task_env.items():
            argv += ["-e", f"{k}={v}"]
        argv += [str(c["image"]), "-m", "gleitzeit.handlers.python_runner", "/work"]

        async def cleanup():
            # the docker CLI may be gone while the container still runs
            proc = await asyncio.create_subprocess_exec(
                docker, "kill", name,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await proc.wait()
        cleanup.orphan_command = [docker, "kill", name]   # the guard's, if this worker dies

        # The docker CLI itself needs the real environment (DOCKER_HOST etc.)
        return argv, dict(os.environ), cleanup

    @staticmethod
    async def _kill(process, cleanup) -> None:
        await task_guard.kill(process)           # bounded: a setsid child may hold the pipes
        if cleanup:
            await cleanup()

    @staticmethod
    def _error(task: Task, message: str, traceback: str = "",
               output: Optional[Dict[str, str]] = None) -> HandlerExecutionError:
        return HandlerExecutionError(
            message=f"Python execution failed: {message}",
            task_id=task.id,
            handler_type="python",
            original_error=traceback or message,
            original_error_type=message.split(':', 1)[0],
            data={'error': message, 'traceback': traceback, **(output or {})}
        )
