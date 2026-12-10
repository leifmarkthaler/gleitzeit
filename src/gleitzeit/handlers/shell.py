"""
Shell handler: runs a command-line program as a task.

    - name: hello
      type: shell
      params:
        command: echo
        args: ["Hello", "${previous.stdout}"]

The program is started directly - there is no shell. `command` and `args` are
passed to it as they are, so a value containing `;`, `|`, `$(...)` or quotes is
just text, never interpreted (for a pipeline, run `sh -c "..."` explicitly).

Like Python tasks, the process gets a minimal environment (PATH, HOME, USER,
LANG, TMPDIR, ... plus the task's own `env`), not the worker's, and runs as the
user running Gleitzeit. `handlers.shell.config.allowed_commands` in
gleitzeit.yaml restricts which programs may be run.

Result: {"stdout": ..., "stderr": ..., "exit_code": 0}, stdout without the
trailing newline; with `parse: json` also "json": the parsed stdout. A non-zero
exit code fails the task (not retried: it is the program's answer), unless it
is listed in `ok_exit_codes`.
"""

import asyncio
import json
import logging
import os
import shutil
import signal
from typing import Any, Dict, List, Optional

from . import task_guard
from .base import BaseHandler
from .python import _PASSTHROUGH_ENV
from .registry import HandlerRegistry
from ..core import files as run_files
from ..core.errors import ErrorCode, GleitzeitError, TaskTimeoutError
from ..core.models import Task, TaskResult, TaskStatus

logger = logging.getLogger(__name__)

_MAX_OUTPUT = 10 * 1024 * 1024      # bytes kept per stream (larger values go to the blob store)


def _LOADER_ENV(name: str) -> bool:
    """Variables that make the dynamic loader run code of the task's choosing in
    any program - never taken from a task's `env` (audit 0.5.6, S4)."""
    return name.startswith(("LD_", "DYLD_"))


@HandlerRegistry.register

class ShellHandler(BaseHandler):
    """Run a program (no shell) with arguments, stdin and a minimal environment."""

    def __init__(self, config: Optional[Dict] = None):
        super().__init__(config or {})
        self.default_timeout = self.config.get('default_timeout', 300)
        # Empty: any program. Otherwise program names (or absolute paths) allowed.
        self.allowed_commands = list(self.config.get('allowed_commands') or [])

    @classmethod
    def get_capabilities(cls) -> Dict[str, Any]:
        return {
            'protocol': 'shell/v1',
            'task_types': ['shell', 'cli', 'command'],
            'methods': {
                'shell/exec': {
                    'description': 'Run a program with arguments (no shell)',
                    'required': ['command'],
                    'optional': ['args', 'stdin', 'env', 'cwd', 'parse', 'ok_exit_codes', 'timeout', 'files'],
                },
            },
        }

    async def execute(self, task: Task) -> TaskResult:
        start = asyncio.get_event_loop().time()
        try:
            await self.validate(task)
            if task.method != 'shell/exec':
                raise GleitzeitError(f"Unknown method: {task.method}", code=ErrorCode.METHOD_NOT_SUPPORTED)
            result = await self._run(task)
            return self.create_result(task=task, status=TaskStatus.COMPLETED, result=result,
                                      duration_seconds=asyncio.get_event_loop().time() - start)
        except GleitzeitError as e:
            return self.create_result(task=task, status=TaskStatus.FAILED, error=str(e),
                                      metadata={'error_code': e.code.value, 'error_data': e.data},
                                      duration_seconds=asyncio.get_event_loop().time() - start)

    # ------------------------------------------------------------------ running

    def _argv(self, params: Dict[str, Any], env: Dict[str, str]) -> List[str]:
        command = params['command']
        argv = [str(a) for a in (command if isinstance(command, list) else [command])]
        args = params.get('args') or []
        if not isinstance(args, list):
            raise GleitzeitError("'args' must be a list", code=ErrorCode.TASK_PARAMETER_ERROR)
        argv += [a if isinstance(a, str) else json.dumps(a) for a in args]
        if not argv or not argv[0]:
            raise GleitzeitError("'command' is empty", code=ErrorCode.TASK_PARAMETER_ERROR)

        program = argv[0]
        if self.allowed_commands:
            # The program as it would run - found with the worker's own PATH, links
            # followed - must be one of the allowed programs, found the same way. By
            # name alone, `/tmp/x/jq` passed for an allowed `jq`, and a task's own
            # `env: {PATH: ...}` chose which `jq` that was (audit 0.5.6, S4).
            resolved = shutil.which(os.path.expanduser(program), path=os.environ.get('PATH'))
            if not resolved or os.path.realpath(resolved) not in self._allowed_paths():
                raise GleitzeitError(f"Command '{program}' is not in handlers.shell allowed_commands",
                                     code=ErrorCode.FORBIDDEN)
            return [resolved] + argv[1:]
        resolved = shutil.which(os.path.expanduser(program), path=env.get('PATH'))
        if not resolved:
            raise GleitzeitError(f"Command not found: {program} (PATH={env.get('PATH', '')})",
                                 code=ErrorCode.CONFIGURATION_ERROR)
        return [resolved] + argv[1:]

    def _allowed_paths(self) -> set:
        """The allowed programs as real paths (with the worker's PATH)."""
        paths = set()
        for name in self.allowed_commands:
            found = shutil.which(os.path.expanduser(str(name)), path=os.environ.get('PATH'))
            if found:
                paths.add(os.path.realpath(found))
        return paths

    async def _run(self, task: Task):
        params = task.params
        env = {k: os.environ[k] for k in _PASSTHROUGH_ENV if k in os.environ}
        out_dir = run_files.output_dir_of(params)
        if out_dir:                                  # files the program writes there are kept
            env[run_files.ENV] = out_dir
        in_dir = run_files.input_dir_of(params)
        if in_dir:                                   # the files it reads (files:)
            env[run_files.INPUT_ENV] = in_dir
        env.update({str(k): str(v) for k, v in (params.get('env') or {}).items()
                    if not _LOADER_ENV(str(k))})
        argv = self._argv(params, env)
        cwd = os.path.expanduser(params['cwd']) if params.get('cwd') else None
        stdin = params.get('stdin')
        if stdin is not None and not isinstance(stdin, str):
            stdin = json.dumps(stdin)
        timeout = task.timeout or params.get('timeout') or self.default_timeout

        try:
            process = await task_guard.start(               # under the guard: dies with this worker
                argv, cwd=cwd, env=env,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )                                    # own process group: a timeout kills everything
        except (FileNotFoundError, NotADirectoryError, PermissionError) as e:
            raise GleitzeitError(f"Cannot start {argv[0]}: {e}", code=ErrorCode.CONFIGURATION_ERROR)

        try:
            out, err = await asyncio.wait_for(
                task_guard.communicate_capped(process, stdin.encode() if stdin is not None else None, _MAX_OUTPUT),
                timeout=timeout)
        except asyncio.TimeoutError:
            await self._kill(process)
            raise TaskTimeoutError(task_id=task.id, timeout=timeout, task_name=task.name)
        except asyncio.CancelledError:
            await self._kill(process)
            raise

        stdout = out[-_MAX_OUTPUT:].decode('utf-8', errors='replace').rstrip('\n')
        stderr = err[-_MAX_OUTPUT:].decode('utf-8', errors='replace').rstrip('\n')
        code = process.returncode
        reason = task_guard.cannot_start(stderr) if code == 127 else None
        if reason is not None:                       # as before the guard: not the command's failure
            raise GleitzeitError(f"Cannot start {argv[0]}: {reason}", code=ErrorCode.CONFIGURATION_ERROR)
        if code not in (params.get('ok_exit_codes') or [0]):
            detail = (stderr or stdout).strip()[-1000:]
            raise GleitzeitError(f"{os.path.basename(argv[0])} exited with code {code}: {detail}",
                                 code=ErrorCode.TASK_EXECUTION_FAILED,
                                 data={'exit_code': code, 'stderr': stderr[-5000:]})

        result = {'stdout': stdout, 'stderr': stderr, 'exit_code': code}
        if params.get('parse') == 'json':
            try:
                result['json'] = json.loads(stdout)
            except ValueError as e:
                raise GleitzeitError(f"stdout is not JSON: {e}", code=ErrorCode.TASK_RESULT_INVALID)
        return result

    @staticmethod
    async def _kill(process) -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        await process.wait()
