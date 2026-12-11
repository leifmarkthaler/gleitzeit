"""
A task's process must not outlive its worker.

Python and shell tasks run in their own process group (`start_new_session`) so
a timeout can kill everything a task started. But when the worker dies hard -
SIGKILL, a crash, `serve`'s second Ctrl+C, `stop` after its grace period - no
code of the worker runs: the task process went on, reparented to init, with
no timeout left (its timeout was the worker's). And with at-least-once
delivery another worker takes the task over: the same task ran twice at once.

The guard closes that, without a timer: it leads the task's process group,
starts the task in it, and holds the read end of a pipe whose write end only
the worker holds (the **lifeline**). It blocks on that pipe - no polling,
no CPU. When the worker dies, for whatever reason, the operating system
closes the write end; the guard wakes on end-of-file, runs `--then` (e.g.
`docker kill <container>`, which a killed `docker run` leaves running) and
kills its group - the task with everything it started.

Otherwise transparent: stdin, stdout, stderr, working directory and
environment are inherited, the exit code is the task's, a task killed by a
signal makes the guard die by the same signal. Plain standard-library
Python, run as `python -I -S -c` - independent of the task's environment.
"""

import asyncio
import os
import sys
from typing import List, Optional, Sequence

CANNOT_START = "gleitzeit-guard: cannot start: "   # first line on stderr, exit 127

GUARD = r'''
import os, signal, subprocess, sys, threading
lifeline = int(sys.argv[1])
args = sys.argv[2:]
cut = args.index("--")
then, cmd = args[:cut], args[cut + 1:]

def worker_gone():
    while True:
        try:
            if not os.read(lifeline, 1):        # end of file: the worker's end is closed
                break
        except InterruptedError:
            continue
        except OSError:
            break
    if then:
        try:
            subprocess.run(then, timeout=30, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    os.killpg(0, signal.SIGKILL)

try:
    child = subprocess.Popen(cmd, pass_fds=())  # the task does not get the lifeline
except (FileNotFoundError, NotADirectoryError, PermissionError) as e:
    sys.stderr.write("%s%s\n" % (CANNOT_START, e))
    sys.exit(127)
threading.Thread(target=worker_gone, daemon=True).start()
code = child.wait()
if code < 0:                                     # died by a signal: so does the guard
    signal.signal(-code, signal.SIG_DFL)
    os.kill(os.getpid(), -code)
sys.exit(code)
'''.replace("CANNOT_START", repr(CANNOT_START))


def guarded(argv: Sequence[str], lifeline: int, then: Optional[Sequence[str]] = None) -> List[str]:
    """The command line that runs `argv` under the guard, `lifeline` the read
    end of the worker's pipe (passed to the guard only)."""
    return [sys.executable, "-I", "-S", "-c", GUARD, str(lifeline), *(then or []), "--", *argv]


LIFELINE_ENV = "GLEITZEIT_LIFELINE"     # a process that watches the lifeline itself (python_runner)


async def start(argv: Sequence[str], then: Optional[Sequence[str]] = None, watches_itself: bool = False,
                **kwargs) -> asyncio.subprocess.Process:
    """Start `argv` in its own process group (a timeout kills the group),
    tied to this worker by the lifeline: under the guard - or, with
    `watches_itself`, directly, the read end's number in its environment
    (`GLEITZEIT_LIFELINE`; it calls `watch()` - no second process). The
    worker keeps the write end until the process has exited; if the worker
    dies first, the OS closes it."""
    read_end, write_end = os.pipe()
    try:
        if watches_itself:
            env = dict(kwargs.pop("env", None) or os.environ)
            env[LIFELINE_ENV] = str(read_end)
            command = list(argv)
        else:
            env, command = kwargs.pop("env", None), guarded(argv, read_end, then)
        process = await asyncio.create_subprocess_exec(
            *command, pass_fds=(read_end,), start_new_session=True, env=env, **kwargs)
    except BaseException:
        os.close(write_end)
        raise
    finally:
        os.close(read_end)
    asyncio.ensure_future(process.wait()).add_done_callback(lambda _: os.close(write_end))
    return process


def watch() -> None:
    """In a process started with `watches_itself`: a thread that blocks on
    the lifeline and kills the process group when the worker is gone. The
    descriptor is not inherited by what the process starts."""
    raw = os.environ.pop(LIFELINE_ENV, None)
    if not raw:
        return
    import signal
    import threading
    fd = int(raw)
    os.set_inheritable(fd, False)

    def worker_gone():
        while True:
            try:
                if not os.read(fd, 1):
                    break
            except InterruptedError:
                continue
            except OSError:
                break
        os.killpg(0, signal.SIGKILL)
    threading.Thread(target=worker_gone, daemon=True).start()


def cannot_start(stderr: str) -> Optional[str]:
    """The reason the guard could not start the command, or None."""
    first = (stderr or "").lstrip().splitlines()[:1]
    return first[0][len(CANNOT_START):] if first and first[0].startswith(CANNOT_START) else None


# how long the output is still read once the task's process has ended: what is
# left holding its pipes has left the process group (`setsid`) - it is not
# waited for (adversarial audit E10: a cancel or timeout waited for it forever)
OUTPUT_GRACE_SECONDS = 2.0


async def communicate_capped(process, stdin: Optional[bytes], keep: int):
    """(stdout, stderr) of a process - only the last `keep` bytes of each are
    held, however much it writes: `communicate()` buffered everything on the
    host before it was trimmed, and a container's memory limit did not protect
    the worker from a task that wrote without end (audit 0.5.6, S3)."""
    kept = {"out": bytearray(), "err": bytearray()}   # what arrived - kept if reading is cut short

    async def drain(stream, name):
        if stream is None:
            return
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            buf = kept[name]
            buf += chunk
            if len(buf) > keep:
                del buf[:len(buf) - keep]

    async def feed():
        if process.stdin is None:
            return
        try:
            if stdin:
                process.stdin.write(stdin)
                await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()

    reading = asyncio.gather(drain(process.stdout, "out"), drain(process.stderr, "err"), feed())
    try:
        # the task is over when its process is: what it left running in its
        # group (`nohup x &`, a Popen not waited for) ends with it - it ran on
        # unwatched, and one holding stdout kept the task waiting until its
        # timeout (audit 0.5.6, E7). `setsid` leaves the group - not caught.
        # (process.wait() returns only once the pipes are closed too - the
        # exit code is there as soon as the process ended)
        while process.returncode is None and not reading.done():
            await asyncio.wait({reading}, timeout=0.1)
        while process.returncode is None:       # its output closed first: it may still work
            await asyncio.sleep(0.1)
        end_group(process.pid)
        await finish(process, reading)
    except BaseException:
        await finish(process, reading, cancelled=True)
        raise
    return bytes(kept["out"]), bytes(kept["err"])


async def finish(process, reading=None, cancelled: bool = False) -> None:
    """Done with a process whose group was ended: the rest of its output for
    a moment, then its pipes are closed - one that left the group may hold them
    open for as long as it likes."""
    if reading is not None and not cancelled:
        await asyncio.wait({reading}, timeout=OUTPUT_GRACE_SECONDS)
    if reading is not None and not reading.done():
        reading.cancel()
        try:
            await reading
        except BaseException:
            pass
    transport = getattr(process, "_transport", None)
    if transport is not None and process.returncode is not None:
        transport.close()                        # the pipes: process.wait() can return now
    try:
        await asyncio.wait_for(process.wait(), OUTPUT_GRACE_SECONDS)
    except asyncio.TimeoutError:
        pass


async def kill(process) -> None:
    """A timeout or cancel: the whole group, bounded - the handlers' _kill."""
    end_group(process.pid)
    for _ in range(int(OUTPUT_GRACE_SECONDS * 20)):
        if process.returncode is not None:
            break
        await asyncio.sleep(0.05)
    await finish(process)


def end_group(pid: int) -> None:
    """Kill what is left of a finished task's process group."""
    import signal
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
