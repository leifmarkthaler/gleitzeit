"""
Writing workflows in Python.

    import gleitzeit
    from gleitzeit import shell

    @gleitzeit.task
    def load():
        return {"rows": [1, 2, 3]}

    @gleitzeit.task
    def total(data):
        return sum(data["rows"])

    @gleitzeit.workflow
    def report():
        t = total(load())                     # passing a result = a dependency
        shell("echo", f"total: {t}", name="say")

    run = report.run()
    print(run["total"], run["say"].stdout)

The workflow function runs once, locally, only to record the graph: calling a
task returns a reference (`${load}`), not a value. The result is the same
definition a YAML file holds (`report.to_dict()`, `report.to_yaml()`), and
Gleitzeit runs it. Inside a workflow function results cannot be used as
values (no `if total(...) > 3`) - decide inside a task instead.

`@gleitzeit.task` functions run on a worker as Python tasks: their source is
sent, so they can use their arguments, builtins and modules imported at module
level (sent as imports) - not other variables of your script.
"""

import ast
import asyncio
import contextvars
import functools
import inspect
import json
import re
import textwrap
import threading
from typing import Any, Callable, Dict, List, Optional, Union, overload

__all__ = ["task", "workflow", "shell", "http", "ollama", "python", "custom",
           "run_file", "run_file_async", "Ref", "Run", "Workflow", "DefinitionError", "TaskFailed"]

_ARGS = "__args__"                     # key of a task function's arguments in `inputs`
_REF = re.compile(r"(?<!\$)\$\{([^}.\[\]]+)")


class DefinitionError(Exception):
    """The workflow cannot be built as written."""


class TaskFailed(Exception):
    """A task of the run did not complete (raised when its result is read)."""


# ---------------------------------------------------------------- references

class Ref:
    """A task's result (or a field of it) inside a workflow function.

    `str(ref)` / f-strings give `${task.field}`, which Gleitzeit replaces with
    the value when the task runs. Using it in other tasks makes them depend on it.
    """

    __slots__ = ("_task", "_path")

    def __init__(self, task_id: str, path: tuple = ()):
        object.__setattr__(self, "_task", task_id)
        object.__setattr__(self, "_path", path)

    def __getattr__(self, name: str) -> "Ref":
        if name.startswith("_"):
            raise AttributeError(name)
        return Ref(self._task, self._path + (name,))

    def __getitem__(self, key) -> "Ref":
        return Ref(self._task, self._path + (str(key),))

    def __str__(self) -> str:
        return "${" + ".".join((self._task,) + self._path) + "}"

    def __format__(self, _spec: str) -> str:
        return str(self)

    def __repr__(self) -> str:
        return f"Ref({self})"

    def _no_value(self, *_):
        raise DefinitionError(
            f"{self} is a reference to a result that does not exist yet: inside a "
            "workflow function results cannot be used as values (compared, tested, "
            "iterated, ...). Pass them to tasks, and decide inside a task.")

    __bool__ = __len__ = __iter__ = __int__ = __float__ = __index__ = _no_value
    __lt__ = __le__ = __gt__ = __ge__ = __contains__ = _no_value
    __add__ = __radd__ = __sub__ = __rsub__ = __mul__ = __rmul__ = __truediv__ = _no_value


class _Graph:
    """The tasks recorded while a workflow function runs."""

    def __init__(self):
        self.tasks: List[Dict[str, Any]] = []
        self.ids = set()

    def new_id(self, wanted: Optional[str], base: str, explicit: bool) -> str:
        if explicit and wanted:
            if wanted in self.ids:
                raise DefinitionError(f"Task name '{wanted}' is used twice")
            return wanted
        name, n = base, 1
        while name in self.ids:
            n += 1
            name = f"{base}_{n}"
        return name

    def add(self, task: Dict[str, Any]) -> Ref:
        self.ids.add(task["name"])
        self.tasks.append(task)
        return Ref(task["name"])


_current: contextvars.ContextVar[Optional[_Graph]] = contextvars.ContextVar("gleitzeit_graph", default=None)


def _graph(what: str) -> _Graph:
    graph = _current.get()
    if graph is None:
        raise DefinitionError(f"{what} can only be used inside a @gleitzeit.workflow function "
                              "(call a task's .fn(...) to run its function directly)")
    return graph


def _plain(value: Any, where: str) -> Any:
    """Refs to strings; everything else must be JSON."""
    if isinstance(value, Ref):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _plain(v, where) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v, where) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise DefinitionError(f"{where}: {type(value).__name__} values cannot be sent to a task "
                          "(only JSON: str, int, float, bool, None, list, dict)")


def _references(value: Any) -> List[str]:
    if isinstance(value, str):
        return _REF.findall(value)
    if isinstance(value, dict):
        return [r for v in value.values() for r in _references(v)]
    if isinstance(value, list):
        return [r for v in value for r in _references(v)]
    return []


def _add_task(graph: _Graph, task_id: str, task_type: str, params: Dict[str, Any], *,
              method: Optional[str] = None, depends_on=None, timeout=None, retry=None) -> Ref:
    params = _plain(params, f"task '{task_id}'")
    explicit = [d._task if isinstance(d, Ref) else str(d) for d in (depends_on or [])]
    deps = []
    for dep in explicit + _references(params):
        if dep != task_id and dep not in deps:
            deps.append(dep)
    task: Dict[str, Any] = {"name": task_id, "type": task_type}
    if explicit:
        task["_explicit"] = explicit
    if method:
        task["method"] = method
    if deps:
        task["depends_on"] = deps
    if timeout is not None:
        task["timeout"] = timeout
    if retry is not None:
        task["retry"] = retry if isinstance(retry, dict) else {"max_attempts": int(retry) + 1}
    task["params"] = params
    return graph.add(task)


# ---------------------------------------------------------------- task types

def _pick_name(name: Optional[str], id: Optional[str], where: str) -> Optional[str]:
    """`name=` is a task's name; `id=` was the old spelling (still works, with a warning)."""
    if id is None:
        return name
    import warnings
    warnings.warn(f"{where}: write name= instead of id=", DeprecationWarning, stacklevel=3)
    if name is not None and name != id:
        raise DefinitionError(f"{where}: give the task one name (name=), not id= and name=")
    return id


def _common(graph: _Graph, name: Optional[str], base: str, id: Optional[str] = None, where: str = "task"):
    name = _pick_name(name, id, where)
    return graph.new_id(name, base, explicit=name is not None)


def shell(command: str, *args, name: Optional[str] = None, id: Optional[str] = None, stdin=None, env=None, cwd=None,
          parse: Optional[str] = None, ok_exit_codes=None, timeout=None, retry=None,
          depends_on=None) -> Ref:
    """A command-line program (`type: shell`). Result: .stdout, .stderr, .exit_code."""
    graph = _graph("shell()")
    params: Dict[str, Any] = {"command": command, "args": list(args)}
    for key, value in (("stdin", stdin), ("env", env), ("cwd", cwd), ("parse", parse),
                       ("ok_exit_codes", ok_exit_codes)):
        if value is not None:
            params[key] = value
    base = re.sub(r"\W", "_", str(command).rsplit("/", 1)[-1]) or "shell"
    return _add_task(graph, _common(graph, name, base, id, "shell()"), "shell", params,
                     depends_on=depends_on, timeout=timeout, retry=retry)


def http(url: str, method: str = "get", *, name: Optional[str] = None, id: Optional[str] = None,
         timeout=None, retry=None,
         depends_on=None, **params) -> Ref:
    """An HTTP request (`type: http`); params as in the HTTP handler (headers, json, ...)."""
    graph = _graph("http()")
    return _add_task(graph, _common(graph, name, "http", id, "http()"), "http", {"url": url, **params},
                     method=f"http/{method.lower()}", depends_on=depends_on, timeout=timeout, retry=retry)


def ollama(prompt, model: str, *, name: Optional[str] = None, id: Optional[str] = None,
           timeout=None, retry=None,
           depends_on=None, **params) -> Ref:
    """A prompt to a local Ollama model (`type: ollama`). Result: .response."""
    graph = _graph("ollama()")
    return _add_task(graph, _common(graph, name, "ollama", id, "ollama()"), "ollama",
                     {"prompt": prompt, "model": model, **params},
                     depends_on=depends_on, timeout=timeout, retry=retry)


def python(code: str, *, name: Optional[str] = None, id: Optional[str] = None, timeout=None,
           retry=None, depends_on=None,
           env=None, **inputs) -> Ref:
    """Python code as text (`type: python`); keyword arguments arrive in `inputs`."""
    graph = _graph("python()")
    params: Dict[str, Any] = {"code": textwrap.dedent(code)}
    if inputs:
        params["inputs"] = inputs
    if env:
        params["env"] = env
    return _add_task(graph, _common(graph, name, "python", id, "python()"), "python", params,
                     depends_on=depends_on, timeout=timeout, retry=retry)


def custom(task_type: str, *, name: Optional[str] = None, id: Optional[str] = None,
           method: Optional[str] = None,
           timeout=None, retry=None, depends_on=None, **params) -> Ref:
    """Any task type, e.g. custom("timer", method="timer/sleep", duration=5)."""
    graph = _graph("custom()")
    return _add_task(graph, _common(graph, name, task_type, id, "custom()"), task_type, params, method=method,
                     depends_on=depends_on, timeout=timeout, retry=retry)


# ---------------------------------------------------------------- @gleitzeit.task

class TaskFunction:
    """A Python function that runs as a Gleitzeit task."""

    def __init__(self, fn: Callable, name: Optional[str] = None, timeout=None, retry=None, env=None):
        if inspect.iscoroutinefunction(fn) or inspect.isgeneratorfunction(fn):
            raise DefinitionError(f"@gleitzeit.task {fn.__name__}: use a plain function "
                                  "(not async, not a generator)")
        self.fn = fn
        self.task_name, self.timeout, self.retry, self.env = name, timeout, retry, env
        self.signature = inspect.signature(fn)
        for p in self.signature.parameters.values():
            if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
                raise DefinitionError(f"@gleitzeit.task {fn.__name__}: *args/**kwargs are not supported")
        self.code = self._code()
        functools.update_wrapper(self, fn)

    def _code(self) -> str:
        """The function's source plus imports of the modules it uses."""
        fn = self.fn
        try:
            source = textwrap.dedent(inspect.getsource(fn))
        except (OSError, TypeError):
            raise DefinitionError(f"@gleitzeit.task {fn.__name__}: its source code is not available "
                                  "(define it in a file, not interactively in a REPL)")
        tree = ast.parse(source)
        node = tree.body[0]
        if not isinstance(node, ast.FunctionDef):
            raise DefinitionError(f"@gleitzeit.task {fn.__name__}: use a function defined with def")
        node.decorator_list = []
        if fn.__code__.co_freevars:
            raise DefinitionError(f"@gleitzeit.task {fn.__name__} uses variables of an enclosing "
                                  f"function ({', '.join(fn.__code__.co_freevars)}) - it runs on a "
                                  "worker: pass them as arguments")
        # Free names: read somewhere in the function, never bound in it
        loaded, bound = set(), {a.arg for a in ast.walk(node.args) if isinstance(a, ast.arg)}
        for n in ast.walk(node):
            if isinstance(n, ast.Name):
                (loaded if isinstance(n.ctx, ast.Load) else bound).add(n.id)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n is not node:
                bound.add(n.name)
            elif isinstance(n, (ast.Import, ast.ImportFrom)):
                bound.update((a.asname or a.name).split(".")[0] for a in n.names)
            elif isinstance(n, ast.ExceptHandler) and n.name:
                bound.add(n.name)
            elif isinstance(n, ast.arg):
                bound.add(n.arg)
        used = {name: fn.__globals__[name] for name in loaded - bound
                if name in fn.__globals__ and name != fn.__name__}
        imports, missing = [], []
        for name, value in sorted(used.items()):
            if inspect.ismodule(value):
                imports.append(f"import {value.__name__}" if value.__name__ == name
                               else f"import {value.__name__} as {name}")
            elif isinstance(value, TaskFunction):
                missing.append(f"{name} (another task - call it in the workflow, pass its result)")
            else:
                missing.append(name)
        if missing:
            raise DefinitionError(f"@gleitzeit.task {fn.__name__} uses {', '.join(missing)} from your "
                                  "script - it runs on a worker and only gets its arguments and "
                                  "modules: pass values as arguments, import inside the function")
        return "\n".join(imports + ["", ast.unparse(node), "",
                                    f"result = {fn.__name__}(**inputs[{_ARGS!r}])", ""]).lstrip()

    def __call__(self, *args, name: Optional[str] = None, id: Optional[str] = None, depends_on=None,
                 **kwargs) -> Ref:
        graph = _graph(f"{self.fn.__name__}()")
        try:
            bound = self.signature.bind(*args, **kwargs)
        except TypeError as e:
            raise DefinitionError(f"{self.fn.__name__}(): {e}")
        bound.apply_defaults()
        wanted = _pick_name(name, id, f"{self.fn.__name__}()") or self.task_name
        task_id = graph.new_id(wanted, self.fn.__name__, explicit=wanted is not None)
        params: Dict[str, Any] = {"code": self.code, "inputs": {_ARGS: dict(bound.arguments)}}
        if self.env:
            params["env"] = self.env
        return _add_task(graph, task_id, "python", params, depends_on=depends_on,
                         timeout=self.timeout, retry=self.retry)

    def __repr__(self):
        return f"<gleitzeit.task {self.fn.__name__}>"


@overload
def task(fn: Callable) -> TaskFunction: ...
@overload
def task(fn: None = None, *, name: Optional[str] = None, id: Optional[str] = None,
         timeout: Optional[int] = None,
         retry: Optional[int] = None, env: Optional[Dict[str, str]] = None) -> Callable[[Callable], TaskFunction]: ...
def task(fn: Optional[Callable] = None, *, name: Optional[str] = None, id: Optional[str] = None,
         timeout: Optional[int] = None,
         retry: Optional[int] = None, env: Optional[Dict[str, str]] = None
         ) -> Union[TaskFunction, Callable[[Callable], TaskFunction]]:
    """Make a function a Gleitzeit task: `@gleitzeit.task` or `@gleitzeit.task(timeout=60)`.

    Called inside a workflow function it adds a Python task (its return value is
    the result); `.fn(...)` runs the plain function, e.g. in tests.
    """
    name = _pick_name(name, id, "@gleitzeit.task")
    if fn is None:
        return lambda f: TaskFunction(f, name=name, timeout=timeout, retry=retry, env=env)
    return TaskFunction(fn, name=name, timeout=timeout, retry=retry, env=env)


# ---------------------------------------------------------------- runs

class Result(dict):
    """A task result dict whose keys are also attributes (`r.stdout`)."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


class Run:
    """A finished (or timed out) run: `run["task_id"]` is that task's result."""

    def __init__(self, workflow_id: str, status: str, tasks: Dict[str, Dict[str, Any]],
                 results: Dict[str, Any]):
        self.workflow_id, self.status, self.tasks = workflow_id, status, tasks
        self._results = results

    @property
    def ok(self) -> bool:
        """Finished without failure - also when a validation skipped a branch
        (completed_with_skips); "completed" only, before."""
        from .core.statuses import WORKFLOW_SUCCEEDED
        return self.status in WORKFLOW_SUCCEEDED

    @property
    def errors(self) -> Dict[str, str]:
        return {k: str(t["error"]) for k, t in self.tasks.items() if t.get("error")}

    @property
    def results(self) -> Dict[str, Any]:
        return dict(self._results)

    def __getitem__(self, task_id: str):
        if task_id in self._results:
            return self._results[task_id]
        task = self.tasks.get(task_id)
        if task is None:
            raise KeyError(f"No task '{task_id}' in this run ({', '.join(self.tasks)})")
        raise TaskFailed(f"Task '{task_id}' is {task.get('status')}"
                         + (f": {task['error']}" if task.get("error") else ""))

    def __repr__(self):
        return f"<Run {self.workflow_id} {self.status}>"


def _client(api_url, api_key):
    from .client import GleitzeitClient
    return GleitzeitClient(api_url or "http://localhost:8000", api_key=api_key)


async def _submit(definition: Dict[str, Any], api_url, api_key) -> str:
    async with _client(api_url, api_key) as client:
        return (await client.submit_workflow(definition)).workflow_id


async def _submit_and_collect(definition: Dict[str, Any], api_url, api_key, timeout) -> Run:
    names = {t["name"]: t["name"] for t in definition.get("tasks", [])}
    async with _client(api_url, api_key) as client:
        wf_id = (await client.submit_workflow(definition)).workflow_id
        try:
            status = (await client.wait_for_workflow(wf_id, timeout=timeout)).status
        except TimeoutError:
            status = "timeout"
        tasks, results = {}, {}
        for t in await client.get_workflow_tasks(wf_id):
            t = t if isinstance(t, dict) else t.__dict__
            key = names.get(t.get("name"), t.get("name") or t["task_id"])
            tasks[key] = t
            if t.get("status") == "completed":
                value = await client.get_task_result(t["task_id"], wf_id)
                results[key] = Result(value) if isinstance(value, dict) else value
        if status != "timeout" and not tasks and status == "failed":
            state = await client.get_workflow_status(wf_id)
            tasks["(workflow)"] = {"status": "failed", "error": getattr(state, "error", None)}
        return Run(wf_id, status, tasks, results)


def _sync(coro):
    """Run a coroutine from sync code, also when an event loop is running (Jupyter)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box: Dict[str, Any] = {}

    def target():
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as e:      # re-raised in the caller's thread
            box["error"] = e
    thread = threading.Thread(target=target)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box["value"]


# ---------------------------------------------------------------- @gleitzeit.workflow

class Workflow:
    """A workflow defined by a Python function (see the module docstring)."""

    def __init__(self, fn: Callable, name: Optional[str] = None, description: Optional[str] = None):
        self.fn, self.name, self.description = fn, name or fn.__name__, description or inspect.getdoc(fn)
        functools.update_wrapper(self, fn)

    def to_dict(self, *args, **kwargs) -> Dict[str, Any]:
        """The workflow definition (as in a YAML file); arguments go to the function."""
        graph = _Graph()
        token = _current.set(graph)
        try:
            self.fn(*args, **kwargs)
        finally:
            _current.reset(token)
        if not graph.tasks:
            raise DefinitionError(f"Workflow '{self.name}' has no tasks")
        for t in graph.tasks:
            # ${name} of no task is plain text (f-strings, shell variables), not a dependency
            t_deps = [d for d in t.get("depends_on", []) if d in graph.ids or d in t.get("_explicit", ())]
            unknown = [d for d in t.pop("_explicit", ()) if d not in graph.ids]
            if unknown:
                raise DefinitionError(f"Task '{t['name']}' depends on unknown task(s): {', '.join(unknown)}")
            if t_deps:
                t["depends_on"] = t_deps
            else:
                t.pop("depends_on", None)
        definition: Dict[str, Any] = {"name": self.name}
        if self.description:
            definition["description"] = self.description
        definition["tasks"] = graph.tasks
        return definition

    def to_yaml(self, *args, **kwargs) -> str:
        """The workflow as YAML - `gleitzeit submit` runs it."""
        import yaml
        return yaml.safe_dump(self.to_dict(*args, **kwargs), sort_keys=False, allow_unicode=True)

    async def run_async(self, *args, api_url: Optional[str] = None, api_key: Optional[str] = None,
                        timeout: int = 300, **kwargs) -> Run:
        return await _submit_and_collect(self.to_dict(*args, **kwargs), api_url, api_key, timeout)

    def run(self, *args, api_url: Optional[str] = None, api_key: Optional[str] = None,
            timeout: int = 300, **kwargs) -> Run:
        """Submit, wait (up to `timeout` s), return the Run with results by task id."""
        return _sync(self.run_async(*args, api_url=api_url, api_key=api_key, timeout=timeout, **kwargs))

    async def submit_async(self, *args, api_url=None, api_key=None, **kwargs) -> str:
        return await _submit(self.to_dict(*args, **kwargs), api_url, api_key)

    def submit(self, *args, api_url: Optional[str] = None, api_key: Optional[str] = None, **kwargs) -> str:
        """Submit without waiting; returns the workflow id."""
        return _sync(self.submit_async(*args, api_url=api_url, api_key=api_key, **kwargs))

    def __call__(self, *args, **kwargs):
        raise DefinitionError(f"Use {self.name}.run(...) to run the workflow "
                              f"(or {self.name}.to_dict(...) to see it)")

    def __repr__(self):
        return f"<gleitzeit.workflow {self.name}>"


@overload
def workflow(fn: Callable) -> Workflow: ...
@overload
def workflow(fn: None = None, *, name: Optional[str] = None,
             description: Optional[str] = None) -> Callable[[Callable], Workflow]: ...
def workflow(fn: Optional[Callable] = None, *, name: Optional[str] = None,
             description: Optional[str] = None) -> Union[Workflow, Callable[[Callable], Workflow]]:
    """Make a function a workflow: `@gleitzeit.workflow` or `@gleitzeit.workflow(name=...)`."""
    if fn is None:
        return lambda f: Workflow(f, name=name, description=description)
    return Workflow(fn, name=name, description=description)


# ---------------------------------------------------------------- files

def _load_file(path: str) -> Dict[str, Any]:
    import yaml
    with open(path) as f:
        return json.load(f) if str(path).endswith(".json") else yaml.safe_load(f)


async def run_file_async(path: str, *, api_url: Optional[str] = None, api_key: Optional[str] = None,
                         timeout: int = 300) -> Run:
    return await _submit_and_collect(_load_file(path), api_url, api_key, timeout)


def run_file(path: str, *, api_url: Optional[str] = None, api_key: Optional[str] = None,
             timeout: int = 300) -> Run:
    """Run a workflow file (YAML/JSON), wait, return the Run."""
    return _sync(run_file_async(path, api_url=api_url, api_key=api_key, timeout=timeout))
