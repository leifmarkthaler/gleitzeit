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
from typing import Any, Callable, Dict, List, Optional, Tuple, Union, overload

__all__ = ["task", "workflow", "shell", "http", "ollama", "python", "custom", "map_", "loop",
           "first", "quorum", "all_", "approval", "when",
           "item_index", "iteration",
           "run_file", "run_file_async", "Ref", "Run", "Workflow", "DefinitionError", "TaskFailed"]

_ARGS = "__args__"                     # key of a task function's arguments in `inputs`
_REF = re.compile(r"(?<!\$)\$\{([^}.\[\]]+)")


# A task's own time limit (timeout=), as core.models.Task allows it; a longer
# wait is a handler's parameter (e.g. signal/wait's timeout: gz.approval).
TASK_TIMEOUT_LIMIT = 3600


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


class _Placeholder(Ref):
    """`${item}`, `${item_index}`, `${iteration}`, `${previous}` - filled in by
    Gleitzeit per map item / loop iteration; never a dependency."""
    __slots__ = ()

    def __getattr__(self, name: str) -> "Ref":
        if name.startswith("_"):
            raise AttributeError(name)
        return _Placeholder(self._task, self._path + (name,))

    def __getitem__(self, key) -> "Ref":
        return _Placeholder(self._task, self._path + (str(key),))


item = _Placeholder("item")                 # in a map: the element (item.title: a field of it)
item_index = _Placeholder("item_index")     # in a map: its position, 0, 1, ...
iteration = _Placeholder("iteration")       # in a loop body: 1, 2, 3, ...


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


def _options(join=None, optional=None, cancel_remaining=None) -> Dict[str, Any]:
    """Join rules beside the parameters (docs/patterns/join_rules.md)."""
    return {key: value for key, value in (("join", join), ("optional", optional),
                                          ("cancel_remaining", cancel_remaining)) if value is not None}


def _map_options(items, max_items) -> Dict[str, Any]:
    """`map` / `max_items` of a task made by gz.map (docs/patterns/map.md)."""
    if isinstance(items, Ref) and not isinstance(items, _Placeholder):
        spec: Any = str(items)
    elif isinstance(items, (list, tuple)):
        spec = _plain(list(items), "gz.map items")
    else:
        raise DefinitionError("gz.map: items must be a task's result (or a field of it) or a list")
    return {"map": spec, **({"max_items": max_items} if max_items is not None else {})}


def _add_task(graph: _Graph, task_id: str, task_type: str, params: Dict[str, Any], *,
              method: Optional[str] = None, depends_on=None, timeout=None, retry=None,
              options: Optional[Dict[str, Any]] = None) -> Ref:
    params = _plain(params, f"task '{task_id}'")
    options = options or {}
    explicit = [d._task if isinstance(d, Ref) else str(d) for d in (depends_on or [])]
    deps = []
    for dep in explicit + _references(params) + _references(options.get("map")):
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
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > TASK_TIMEOUT_LIMIT:
            hint = (" - the wait for a signal has its own timeout: gz.approval(signal, timeout=...) "
                    "(a parameter of signal/wait, a day by default)") if method == "signal/wait" else ""
            raise DefinitionError(f"task '{task_id}': timeout={timeout:g} s is the task's time limit, at most "
                                  f"{TASK_TIMEOUT_LIMIT} s{hint}")
        task["timeout"] = timeout
    if retry is not None:
        task["retry"] = retry if isinstance(retry, dict) else {"max_attempts": int(retry) + 1}
    task.update(options)
    task["params"] = params
    return graph.add(task)


def _files(files, where: str):
    """`files=`: what a task reads of the run's files (core/files.py) - a task's
    result (`fetch`: all its files, `fetch["*.pdf"]`: some) or "fetch/*.pdf".
    Returns (the specs, the tasks they make it depend on)."""
    if files is None:
        return None, []
    specs, deps = [], []
    for f in (files if isinstance(files, (list, tuple)) else [files]):
        if isinstance(f, Ref):
            specs.append("/".join((f._task,) + tuple(f._path)))
            deps.append(f._task)
        elif isinstance(f, str) and f.strip():
            specs.append(f.strip())
            deps.append(f.strip().split("/", 1)[0])
        else:
            raise DefinitionError(f"{where}: files= takes tasks' results or 'task/pattern' strings, not {f!r}")
    return specs, deps


# ---------------------------------------------------------------- task types

def _common(graph: _Graph, name: Optional[str], base: str):
    return graph.new_id(name, base, explicit=name is not None)


def shell(command: str, *args, name: Optional[str] = None, stdin=None, env=None, cwd=None,
          parse: Optional[str] = None, ok_exit_codes=None, timeout=None, retry=None,
          extract: Optional[str] = None, invalid_json=None, files=None,
          depends_on=None, join=None, optional=None, cancel_remaining=None) -> Ref:
    """A command-line program (`type: shell`). Result: .stdout, .stderr, .exit_code.

    `extract="json"`: the JSON in stdout as .json - tolerant of text around it,
    for a model run as a program (`claude -p`); `invalid_json="fail"` (default)
    or `{"retry": n}` when there is none. (`parse="json"`: stdout must be JSON
    as a whole, no retry - for programs that write JSON.)

    `files=`: files of the run it reads, in $GLEITZEIT_INPUT_DIR/<task>/<name>
    (docs/features/files.md)."""
    graph = _graph("shell()")
    params: Dict[str, Any] = {"command": command, "args": list(args)}
    specs, file_deps = _files(files, "shell()")
    if specs:
        params["files"] = specs
        depends_on = list(depends_on or []) + [d for d in file_deps if d not in (depends_on or [])]
    for key, value in (("stdin", stdin), ("env", env), ("cwd", cwd), ("parse", parse),
                       ("ok_exit_codes", ok_exit_codes), ("extract", extract),
                       ("invalid_json", invalid_json)):
        if value is not None:
            params[key] = value
    base = re.sub(r"\W", "_", str(command).rsplit("/", 1)[-1]) or "shell"
    return _add_task(graph, _common(graph, name, base), "shell", params,
                     depends_on=depends_on, timeout=timeout, retry=retry, options=_options(join, optional, cancel_remaining))


def http(url: str, method: str = "get", *, name: Optional[str] = None,
         timeout=None, retry=None,
         depends_on=None, join=None, optional=None, cancel_remaining=None, **params) -> Ref:
    """An HTTP request (`type: http`); params as in the HTTP handler (headers, json, ...).

    Files of the run: `body_file=page["report.pdf"]` sends one as the body,
    `files=[render]` sends them as multipart/form-data (`file_field=`, form
    fields in `data=`); `save_as="name"` keeps the response as a file."""
    graph = _graph("http()")
    for key in ("files", "body_file"):
        specs, file_deps = _files(params.pop(key, None), "http()")
        if specs:
            params[key] = specs[0] if key == "body_file" and len(specs) == 1 else specs
            depends_on = list(depends_on or []) + [d for d in file_deps if d not in (depends_on or [])]
    return _add_task(graph, _common(graph, name, "http"), "http", {"url": url, **params},
                     method=f"http/{method.lower()}", depends_on=depends_on, timeout=timeout, retry=retry,
                     options=_options(join, optional, cancel_remaining))


def ollama(prompt, model: str, *, name: Optional[str] = None,
           timeout=None, retry=None, tools=None,
           depends_on=None, join=None, optional=None, cancel_remaining=None, **params) -> Ref:
    """A prompt to a local Ollama model (`type: ollama`). Result: .response.

    With `tools` (task functions, see tool_specs) the prompt goes to the chat
    API, which lets the model call them: the result is .message, with
    .message.tool_calls when it asks for a tool, .message.content when it
    answers - what gz.agent reads. `system` becomes the system message.

    `images=`: images of the run it looks at - a task's result (`scan`: all
    its files, `scan["*.png"]`) or "scan/*.png" - for a model with vision."""
    graph = _graph("ollama()")
    specs, image_deps = _files(params.pop("images", None), "ollama()")
    if specs:
        params["images"] = specs
        depends_on = list(depends_on or []) + [d for d in image_deps if d not in (depends_on or [])]
    if tools:
        system = params.pop("system", None)
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        return _add_task(graph, _common(graph, name, "ollama"), "ollama",
                         {"messages": messages, "model": model, "tools": tool_specs(tools), **params},
                         method="ollama/chat", depends_on=depends_on, timeout=timeout, retry=retry,
                         options=_options(join, optional, cancel_remaining))
    return _add_task(graph, _common(graph, name, "ollama"), "ollama",
                     {"prompt": prompt, "model": model, **params},
                     depends_on=depends_on, timeout=timeout, retry=retry, options=_options(join, optional, cancel_remaining))


class _PubMed:
    """PubMed and PMC as steps (`type: pubmed`, docs/handlers/pubmed.md):
    `gz.pubmed.search(query, open_access=True, limit=50)` -> .records
    ([{pmid, pmcid, doi}]), `gz.pubmed.fulltext(record.pmcid)` -> the paper's
    metadata, its text as files of the run (paper.xml, paper.json),
    `gz.pubmed.summary(pmids)`, `gz.pubmed.abstract(pmids)`."""

    @staticmethod
    def _task(method: str, base: str, params: Dict[str, Any], name, timeout, retry, depends_on,
              join, optional, cancel_remaining) -> Ref:
        graph = _graph(f"pubmed.{base}()")
        return _add_task(graph, _common(graph, name, base), "pubmed", params, method=f"pubmed/{method}",
                         depends_on=depends_on, timeout=timeout, retry=retry,
                         options=_options(join, optional, cancel_remaining))

    def search(self, query, *, open_access: bool = False, limit: int = 20, sort: Optional[str] = None,
               min_date=None, max_date=None, name: Optional[str] = None, timeout=None, retry=None,
               depends_on=None, join=None, optional=None, cancel_remaining=None) -> Ref:
        """A PubMed query; `open_access=True`: only papers in the PMC open-access subset."""
        params = {"query": query, "open_access": open_access, "limit": limit}
        for key, value in (("sort", sort), ("min_date", min_date), ("max_date", max_date)):
            if value is not None:
                params[key] = value
        return self._task("search", "search", params, name, timeout, retry, depends_on, join, optional,
                          cancel_remaining)

    def fulltext(self, pmcid, *, name: Optional[str] = None, timeout=None, retry=None,
                 depends_on=None, join=None, optional=None, cancel_remaining=None) -> Ref:
        """An open-access full text from PMC - kept as paper.xml and paper.json."""
        return self._task("fulltext", "fulltext", {"pmcid": pmcid}, name, timeout, retry, depends_on, join,
                          optional, cancel_remaining)

    def summary(self, pmids, *, name: Optional[str] = None, timeout=None, retry=None,
                depends_on=None, join=None, optional=None, cancel_remaining=None) -> Ref:
        """Title, journal, year, authors, DOI per PubMed id."""
        return self._task("summary", "summary", {"pmids": pmids}, name, timeout, retry, depends_on, join,
                          optional, cancel_remaining)

    def abstract(self, pmids, *, name: Optional[str] = None, timeout=None, retry=None,
                 depends_on=None, join=None, optional=None, cancel_remaining=None) -> Ref:
        """Title and abstract per PubMed id - also for papers that are not open access."""
        return self._task("abstract", "abstract", {"pmids": pmids}, name, timeout, retry, depends_on, join,
                          optional, cancel_remaining)


pubmed = _PubMed()


class _Source:
    """A scholarly source's methods as steps - gz.openalex, gz.arxiv, gz.crossref,
    gz.academic (docs/handlers/academic.md). Each method takes its parameters by
    name, e.g. gz.openalex.search("workflow provenance", limit=20),
    gz.academic.lookup(doi="10.1145/...", title="...")."""

    def __init__(self, source: str, methods: Dict[str, Optional[str]]):
        self._source, self._methods = source, methods       # method -> its first positional parameter

    def __getattr__(self, method: str):
        if method.startswith("_") or method not in self._methods:
            raise AttributeError(f"gz.{self._source} has no method {method} "
                                 f"(it has: {', '.join(self._methods)})")
        first = self._methods[method]

        def step(*args, name: Optional[str] = None, timeout=None, retry=None, depends_on=None, join=None,
                 optional=None, cancel_remaining=None, **params) -> Ref:
            if args:
                if not first or len(args) > 1:
                    raise DefinitionError(f"gz.{self._source}.{method}: give its parameters by name")
                params = {first: args[0], **params}
            graph = _graph(f"{self._source}.{method}()")
            return _add_task(graph, _common(graph, name, method if method != "search" else self._source), self._source,
                             params, method=f"{self._source}/{method}", depends_on=depends_on, timeout=timeout,
                             retry=retry, options=_options(join, optional, cancel_remaining))
        step.__name__ = method
        return step

    def __repr__(self):
        return f"<gz.{self._source}: {', '.join(self._methods)}>"


openalex = _Source("openalex", {"search": "query", "work": None})
arxiv = _Source("arxiv", {"search": "query", "paper": "id", "pdf": "id"})
crossref = _Source("crossref", {"search": "query", "work": "doi"})
academic = _Source("academic", {"search": "query", "lookup": None})


class _Kev:
    """Kev, a decision model with calibrated probabilities, as steps (`type: kev`,
    docs/handlers/kev.md): `gz.kev.decide(state, questions)` -> .answers
    ({id: {choice, probabilities, ...}}), .response (the answers as a line),
    .model (the checkpoint that answered); `gz.kev.permute(state, questions,
    question)` - does the option order change a choice?; `gz.kev.models()`.

    A question: {"type": "choice", "instructions": "...", "criteria": {option:
    description}} - or "noul" (yes/no: the probability of yes), or "score"
    (criteria: ordered levels)."""

    @staticmethod
    def _task(method: str, params: Dict[str, Any], name, timeout, retry, depends_on, join, optional,
              cancel_remaining) -> Ref:
        graph = _graph(f"kev.{method}()")
        return _add_task(graph, _common(graph, name, "kev" if method == "decide" else method), "kev", params,
                         method=f"kev/{method}", depends_on=depends_on, timeout=timeout, retry=retry,
                         options=_options(join, optional, cancel_remaining))

    def decide(self, state, questions, *, model: Optional[str] = None, separate: bool = False,
               name: Optional[str] = None, timeout=None, retry=None, depends_on=None, join=None,
               optional=None, cancel_remaining=None) -> Ref:
        """Typed questions about `state` (a text, an object or a list - or a task's result)."""
        params = {"state": state, "questions": questions}
        if model:
            params["model"] = model
        if separate:
            params["separate"] = True
        return self._task("decide", params, name, timeout, retry, depends_on, join, optional, cancel_remaining)

    def permute(self, state, questions, question: str, *, n_perm: int = 6, seed: int = 0,
                model: Optional[str] = None, name: Optional[str] = None, timeout=None, retry=None,
                depends_on=None, join=None, optional=None, cancel_remaining=None) -> Ref:
        """One choice question (its id in `questions`) under `n_perm` option orders."""
        params = {"state": state, "questions": questions, "question": question, "n_perm": n_perm, "seed": seed}
        if model:
            params["model"] = model
        return self._task("permute", params, name, timeout, retry, depends_on, join, optional, cancel_remaining)

    def models(self, *, name: Optional[str] = None, timeout=None, retry=None, depends_on=None, join=None,
               optional=None, cancel_remaining=None) -> Ref:
        """The Kev server's model record: checkpoint, base model, calibration temperature."""
        return self._task("models", {}, name, timeout, retry, depends_on, join, optional, cancel_remaining)

    def __repr__(self):
        return "<gz.kev: decide, permute, models>"


kev = _Kev()


def embed(texts, model: str, *, name: Optional[str] = None, timeout=None, retry=None,
          depends_on=None, join=None, optional=None, cancel_remaining=None, **params) -> Ref:
    """Embeddings from a local Ollama model (`ollama/embeddings`, one call):
    `texts` is a text, a list of texts or a task's result (a list). Result:
    .embeddings - one vector per text, in order (normalised) - .model,
    .dimensions. Other keyword arguments: truncate, keep_alive, options."""
    graph = _graph("embed()")
    if isinstance(texts, (list, tuple)) and not texts:
        raise DefinitionError("gz.embed: give at least one text")
    return _add_task(graph, _common(graph, name, "embed"), "ollama",
                     {"input": list(texts) if isinstance(texts, tuple) else texts, "model": model, **params},
                     method="ollama/embeddings", depends_on=depends_on, timeout=timeout, retry=retry,
                     options=_options(join, optional, cancel_remaining))


def openai(prompt, model: str, *, endpoint: Optional[str] = None, name: Optional[str] = None,
           timeout=None, retry=None, tools=None, system=None,
           depends_on=None, join=None, optional=None, cancel_remaining=None, **params) -> Ref:
    """A prompt to an OpenAI-compatible service (`type: openai`): Gemini /
    Gemma, OpenAI, vLLM, ... - `endpoint` names one configured in
    gleitzeit.yaml (handlers.openai.config.endpoints; default: the configured
    default). Result: .response (the text), .message (with .tool_calls when
    `tools` - task functions, see tool_specs - are given). Other keyword
    arguments: temperature, max_tokens, top_p, stop, seed, response_format.
    `images=`: images of the run it looks at (as for gz.ollama)."""
    graph = _graph("openai()")
    specs, image_deps = _files(params.pop("images", None), "openai()")
    if specs:
        params["images"] = specs
        depends_on = list(depends_on or []) + [d for d in image_deps if d not in (depends_on or [])]
    payload: Dict[str, Any] = {"prompt": prompt, "model": model, **params}
    for key, value in (("endpoint", endpoint), ("system", system),
                       ("tools", tool_specs(tools) if tools else None)):
        if value is not None:
            payload[key] = value
    return _add_task(graph, _common(graph, name, "openai"), "openai", payload, method="openai/chat",
                     depends_on=depends_on, timeout=timeout, retry=retry,
                     options=_options(join, optional, cancel_remaining))


def repair_json(text, *, name: Optional[str] = None, depends_on=None, join=None, optional=None,
                cancel_remaining=None) -> Ref:
    """Repair almost-valid JSON in a text, as a step of its own (`type: json`,
    `json/repair`): a trailing comma, single quotes, a comment, True/None, a
    line break or quote inside a text. Result: .json, .repaired, .changes
    (what was changed, with lines). A truncated answer, prose or several JSON
    values fail the task - nothing is made up.

        verdict = gz.repair_json(critique.response)
        fix(draft, verdict.json.fixes)
    """
    graph = _graph("repair_json()")
    return _add_task(graph, _common(graph, name, "repair_json"), "json", {"text": text},
                     method="json/repair", depends_on=depends_on,
                     options=_options(join, optional, cancel_remaining))


def validate_json(data, schema, *, on_invalid: Optional[str] = None, name: Optional[str] = None,
                  depends_on=None, join=None, optional=None, cancel_remaining=None) -> Ref:
    """Check data against a JSON Schema, as a step of its own (`type: json`,
    `json/validate`) - whether a model's answer has the fields and values it
    should. `schema`: a JSON Schema (a dict) or a pydantic model class (its
    schema is used - the checks a JSON Schema can express: types, required
    fields, lengths, ranges, patterns; not the class's own validators) or a
    task's result that is a JSON Schema at run time (e.g. loaded from a file:
    `gz.repair_json(gz.custom("file", method="file/load", path=...).content).json`).
    Result: .valid, .json (the data), .errors. Not valid: the task fails
    (on_invalid="fail", default) - or completes with valid False
    (on_invalid="keep").

        checked = gz.validate_json(verdict.json, Verdict)
    """
    graph = _graph("validate_json()")
    if isinstance(schema, type) and hasattr(schema, "model_json_schema"):
        schema = schema.model_json_schema()
    if not isinstance(schema, (dict, Ref)):
        raise DefinitionError(f"gz.validate_json: schema must be a JSON Schema (a dict), a pydantic "
                              f"model class or a task's result (e.g. a schema loaded from a file), "
                              f"not {type(schema).__name__}")
    params: Dict[str, Any] = {"data": data, "schema": schema}
    if on_invalid is not None:
        params["on_invalid"] = on_invalid
    return _add_task(graph, _common(graph, name, "validate_json"), "json", params,
                     method="json/validate", depends_on=depends_on,
                     options=_options(join, optional, cancel_remaining))


# the decision contract every gz.model_decision names in its definition and its record
# (core/decision_reader.py, core/decision_record.py); a decision without one is the earlier form
DECISION_CONTRACT = 2


def model_decision(model: str, prompt, schema, *, options=None, reader: str = "strict-v1",
                   constraints: str = "require", system=None, name: Optional[str] = None,
                   timeout=None, retry=None, depends_on=None, join=None, optional=None) -> Ref:
    """One structured decision from a local or hosted model, as ordinary tasks of this workflow.

    `model`: "ollama:<model>" or "openai:<endpoint>/<model>" (an endpoint configured on the worker,
    by its alias). `prompt`, `schema` (a JSON Schema object, a pydantic model class or a task's
    result) and `options` (per-invocation settings, e.g. {"temperature": 0, "seed": 1,
    "num_predict": 64} for Ollama, {"max_tokens": 128} hosted) may be references - in a map body
    each item's own. `reader`: the primary whole-message reader, "strict-v1" (default) or
    "compat-v0"; both are recorded. `constraints`: "require" (default) sends the schema as the
    provider's structured-output constraint; "omit" is an explicit, recorded choice not to.

    Tasks: the request (checked before inference), the model call (the existing Ollama generate or
    OpenAI-compatible chat task), the whole-message reading, gz.validate_json against the original
    schema (on_invalid="keep"), and the decision. Result (the decision task's whole result):
    .status "accepted" (with .proposal) or "rejected" (with .rejection.stage "completion" |
    "syntax" | "schema" and .rejection.reason) - never a proposal from a rejected answer - and the
    evidence: .format (the decision contract, 2), .readings, .validation, .model, .completion,
    .completion_check, .answer, .request, .hashes, .decision_id. Both readers read the visible
    content exactly as delivered; an explicit completion failure (refusal, length stop, content
    filter, not done) rejects at stage "completion" whichever reader governs
    (docs/patterns/model_decision.md).
    An execution failure (the model call fails) fails that task as any task fails: the tasks after
    it do not run, and gleitzeit.decisions.check reports the decision missing. No repair, no
    fallback reader, no second model call.

        decision = gz.model_decision("ollama:qwen3:4b", prompt, CHOICE, options={"temperature": 0})
    """
    from .core import decision_answer, model_request
    graph = _graph("model_decision()")
    try:
        target = model_request.parse_selector(model)
        if options is not None and not isinstance(options, Ref):
            model_request.check_options(str(target["provider"]), _plain(options, "gz.model_decision options"))
    except model_request.RequestError as e:
        raise DefinitionError(f"gz.model_decision: {e}") from None
    if reader not in ("strict-v1", "compat-v0"):
        raise DefinitionError(f"gz.model_decision: reader must be 'strict-v1' or 'compat-v0', not {reader!r}")
    if constraints not in model_request.CONSTRAINTS:
        raise DefinitionError(f"gz.model_decision: constraints must be 'require' or 'omit', not {constraints!r}")
    if isinstance(schema, type) and hasattr(schema, "model_json_schema"):
        schema = schema.model_json_schema()
    if isinstance(schema, dict):
        try:
            model_request.wire_schema(schema)
        except model_request.RequestError as e:
            raise DefinitionError(f"gz.model_decision: {e}") from None
    elif not isinstance(schema, Ref):
        raise DefinitionError("gz.model_decision: schema must be a JSON Schema (a dict), a pydantic model "
                              f"class or a task's result, not {type(schema).__name__}")
    base = name or "decision"
    explicit = name is not None
    request = _add_task(graph, graph.new_id(f"{base}_request" if explicit else None, f"{base}_request", explicit),
                        "json", {"model": model, "schema": schema, "options": options if options is not None else {},
                                 "constraints": constraints},
                        method="json/model_request", depends_on=depends_on,
                        options=_options(join, optional))
    # the decision's model call, marked so: its handler keeps the visible content as delivered
    call: Dict[str, Any] = {"prompt": prompt, "model": target["model"], "options": request.options,
                            "answer_evidence": decision_answer.EVIDENCE}
    if system is not None:
        call["system"] = system
    if target["provider"] == "ollama":
        call.update(format=request.format, think=request.think, stream=False)
        answer = _add_task(graph, graph.new_id(f"{base}_model" if explicit else None, f"{base}_model", explicit),
                           "ollama", call, method="ollama/generate", timeout=timeout, retry=retry)
    else:
        call.update(endpoint=target["endpoint"], response_format=request.response_format)
        answer = _add_task(graph, graph.new_id(f"{base}_model" if explicit else None, f"{base}_model", explicit),
                           "openai", call, method="openai/chat", timeout=timeout, retry=retry)
    reading = _add_task(graph, graph.new_id(f"{base}_read" if explicit else None, f"{base}_read", explicit),
                        "json", {"visible": answer.visible, "completion": answer.completion, "reader": reader,
                                 "contract": DECISION_CONTRACT},
                        method="json/read")
    checked = _add_task(graph, graph.new_id(f"{base}_check" if explicit else None, f"{base}_check", explicit),
                        "json", {"data": reading.value, "schema": schema, "on_invalid": "keep"},
                        method="json/validate")
    return _add_task(graph, graph.new_id(name, base, explicit), "json",
                     {"request": request, "answer": answer, "read": reading, "validation": checked,
                      "prompt": prompt, "reader": reader, "contract": DECISION_CONTRACT},
                     method="json/decision")


def python(code: str, *, name: Optional[str] = None, timeout=None,
           retry=None, depends_on=None,
           env=None, join=None, optional=None, cancel_remaining=None, **inputs) -> Ref:
    """Python code as text (`type: python`); keyword arguments arrive in `inputs`."""
    graph = _graph("python()")
    params: Dict[str, Any] = {"code": textwrap.dedent(code)}
    if inputs:
        params["inputs"] = inputs
    if env:
        params["env"] = env
    return _add_task(graph, _common(graph, name, "python"), "python", params,
                     depends_on=depends_on, timeout=timeout, retry=retry, options=_options(join, optional, cancel_remaining))


def custom(task_type: str, *, name: Optional[str] = None,
           method: Optional[str] = None,
           timeout=None, retry=None, depends_on=None, join=None, optional=None, cancel_remaining=None, **params) -> Ref:
    """Any task type, e.g. custom("timer", method="timer/sleep", duration=5)."""
    graph = _graph("custom()")
    return _add_task(graph, _common(graph, name, task_type), task_type, params, method=method,
                     depends_on=depends_on, timeout=timeout, retry=retry, options=_options(join, optional, cancel_remaining))


# ---------------------------------------------------------------- map

def map_(fn: Callable, items, *args, max_items: Optional[int] = None, name: Optional[str] = None,
         join=None, cancel_remaining=None, depends_on=None, **kwargs) -> Ref:
    """`gz.map(fn, items)`: `fn` per element of `items` (a task's result, a
    field of it, or a list), run in parallel; the result is the list of the
    elements' results, in order (docs/patterns/map.md). Further arguments are
    the same for every element.

    `fn` is a @gz.task function (the element goes to its first parameter not
    given here) or any function adding tasks for one element - one, e.g.
    `lambda doc: gz.shell("claude", "-p", f"Summarise {doc}")`, or several
    (a body: `research(q)` -> `write(notes)`), also a `gz.loop` / `gz.map`
    (nesting, up to 3 levels). It returns the element's result: its last
    task. `gz.item_index` is the element's position. At most `max_items`
    elements (default 100, up to 1000); `join=` / `cancel_remaining=` apply
    to the elements - with a tolerant join a failure stays in its element.

    In a map nested in `fn`, `gz.item` is the inner map's element.
    """
    outer = _graph("gz.map()")
    options = {**_map_options(items, max_items), **_options(join, None, cancel_remaining)}
    if isinstance(fn, TaskFunction):
        given = set(fn.signature.bind_partial(*args, **kwargs).arguments)
        free = [p for p in fn.signature.parameters if p not in given]
        if not free:
            raise DefinitionError(f"gz.map({fn.fn.__name__}): no parameter left for the element")
        bound = fn.signature.bind_partial(*args, **kwargs).arguments
        return fn._task((), {**bound, free[0]: item}, name, depends_on, options, f"gz.map({fn.fn.__name__})")
    # any function adding tasks: record them with the element as its argument
    recorder = _Graph()
    recorder.ids = set(outer.ids)
    token = _current.set(recorder)
    try:
        returned = fn(item, *args, **kwargs)
    finally:
        _current.reset(token)
    where = f"gz.map({getattr(fn, '__name__', 'fn')})"
    local = {t["name"] for t in recorder.tasks}
    if not recorder.tasks or not isinstance(returned, Ref) or isinstance(returned, _Placeholder) \
            or returned._task not in local or returned._path:
        raise DefinitionError(f"{where}: the function must add tasks and return the element's result - "
                              f"its last task (not a field of it)")
    single = recorder.tasks[0]
    if len(recorder.tasks) > 1 or "loop" in single or "map" in single:
        return _map_body(outer, recorder, returned, fn, where, name, options, depends_on)
    task = single
    if name is not None:
        if name in outer.ids:
            raise DefinitionError(f"Task name '{name}' is used twice")
        task["name"] = name
    task.update(options)
    explicit = [d._task if isinstance(d, Ref) else str(d) for d in (depends_on or [])]
    deps = list(task.get("depends_on", []))
    for dep in explicit + _references(options["map"]):
        if dep != task["name"] and dep not in deps:
            deps.append(dep)
    if deps:
        task["depends_on"] = deps
    if explicit:
        task["_explicit"] = list(task.get("_explicit", [])) + explicit
    params = task.pop("params")
    task["params"] = params                       # keep params last, as _add_task does
    return outer.add(task)


def _map_body(outer: _Graph, recorder: _Graph, returned: Ref, fn, where: str, name: Optional[str],
              options: Dict[str, Any], depends_on) -> Ref:
    """gz.map over a function adding several tasks (or a loop / map): a map
    with a body - `map:` + `tasks:`; the returned task is each element's
    result (docs/patterns/map.md, docs/decisions/control-flow.md 2d)."""
    tasks = recorder.tasks
    local = {t["name"] for t in tasks}
    for t in tasks:
        # the body's own tasks, the workflow's (and enclosing bodies') tasks, explicit ones;
        # ${item} / ${previous} / text are no dependencies
        deps = [d for d in t.get("depends_on", []) if d in local or d in outer.ids or d in t.get("_explicit", ())]
        unknown = [d for d in t.pop("_explicit", ()) if d not in local and d not in outer.ids]
        if unknown:
            raise DefinitionError(f"{where}: task '{t['name']}' depends on unknown task(s): {', '.join(unknown)}")
        if deps:
            t["depends_on"] = deps
        else:
            t.pop("depends_on", None)
    ends = [t["name"] for t in tasks if not any(t["name"] in o.get("depends_on", []) for o in tasks)]
    if ends != [returned._task]:
        others = [e for e in ends if e != returned._task]
        raise DefinitionError(f"{where}: return the element's last task - every other task must lead to it "
                              f"({', '.join(others) or returned._task} does not)")
    base = getattr(fn, "__name__", "map")
    base = "map" if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", base) else base
    if name is None and base in local:
        base = f"{base}_map"
    map_name = outer.new_id(name, base, explicit=name is not None)
    explicit = [d._task if isinstance(d, Ref) else str(d) for d in (depends_on or [])]
    deps = [d for d in dict.fromkeys(explicit + _references(options["map"])) if d != map_name]
    task: Dict[str, Any] = {"name": map_name}
    if explicit:
        task["_explicit"] = explicit
    if deps:
        task["depends_on"] = deps
    task.update(options)
    task["tasks"] = tasks
    outer.ids |= recorder.ids                  # body names (at every depth) are unique in the run
    return outer.add(task)


# ---------------------------------------------------------------- combinators

def _collect(refs: List[Ref], body: str, *, base: str, name: Optional[str], join=None,
             cancel_remaining=None) -> Ref:
    """A small Python task over other tasks' results - those that completed are
    in its `inputs` (by task name), the others are missing: `values` is the
    list in the given order (None for a missing one), `done` says which
    completed. `body` sets `result`."""
    graph = _graph(f"gz.{base}()")
    spec = [(r._task, list(r._path)) for r in refs]
    code = textwrap.dedent(f'''
        _REFS = {spec!r}
        def _get(task, path):
            value = inputs.get(task)
            for key in path:
                if isinstance(value, dict):
                    value = value.get(key)
                elif isinstance(value, list) and key.lstrip("-").isdigit() and -len(value) <= int(key) < len(value):
                    value = value[int(key)]
                else:
                    value = None
            return value
        done = [task in inputs for task, _ in _REFS]
        values = [_get(task, path) if ok else None for (task, path), ok in zip(_REFS, done)]
        ''').lstrip() + body + "\n"
    task_name = graph.new_id(name, base, explicit=name is not None)
    deps = list(dict.fromkeys(r._task for r in refs))
    return _add_task(graph, task_name, "python", {"code": code}, depends_on=deps,
                     options=_options(join, None, cancel_remaining))


def _refs(values, where: str) -> List[Ref]:
    refs = list(values)
    if not refs or not all(isinstance(r, Ref) and not isinstance(r, _Placeholder) for r in refs):
        raise DefinitionError(f"{where}: give tasks' results (or a function and items)")
    return refs


def _fn_name(fn) -> str:
    """A function's name for task names - "" for a lambda (`<lambda>` is no valid name)."""
    fn_name = getattr(getattr(fn, "fn", fn), "__name__", "")
    return fn_name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", fn_name or "") else ""


def first(fn_or_result, *rest, name: Optional[str] = None, max_items: Optional[int] = None, **kwargs) -> Ref:
    """The first result that completes; the others are stopped.

        gz.first(ask, ["haiku", "sonnet"])          # the same task over items (a race)
        gz.first(ask_claude(q), ask_ollama(q))      # different tasks

    The result is the winner's result (not a list)."""
    if callable(fn_or_result) and not isinstance(fn_or_result, Ref):
        if len(rest) < 1:
            raise DefinitionError("gz.first(fn, items): give the items")
        base = name or "_".join(filter(None, ("first", _fn_name(fn_or_result))))
        candidates = map_(fn_or_result, rest[0], *rest[1:], max_items=max_items, name=f"{base}_candidates",
                          join="first_succeeded", cancel_remaining=True, **kwargs)
        return _collect([candidates], "result = next((v for v in values[0] or [] if v is not None), None)",
                        base="first", name=base)
    refs = _refs((fn_or_result,) + rest, "gz.first")
    return _collect(refs, "result = next(v for v, ok in zip(values, done) if ok)", base="first", name=name,
                    join="first_succeeded", cancel_remaining=True)


def quorum(n: int, fn_or_result, *rest, name: Optional[str] = None, cancel_remaining: bool = True,
           max_items: Optional[int] = None, **kwargs) -> Ref:
    """The first `n` results that complete (a list); by default the others are
    stopped then (cancel_remaining=False lets them finish).

        gz.quorum(2, judge, [draft, draft, draft])   # three judgements, two are enough
        gz.quorum(2, a(), b(), c())"""
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        raise DefinitionError("gz.quorum(n, ...): n must be a whole number >= 1")
    if callable(fn_or_result) and not isinstance(fn_or_result, Ref):
        if len(rest) < 1:
            raise DefinitionError("gz.quorum(n, fn, items): give the items")
        base = name or "_".join(filter(None, ("quorum", _fn_name(fn_or_result))))
        candidates = map_(fn_or_result, rest[0], *rest[1:], max_items=max_items, name=f"{base}_candidates",
                          join={"min_succeeded": n}, cancel_remaining=cancel_remaining or None, **kwargs)
        return _collect([candidates], f"result = [v for v in values[0] or [] if v is not None][:{n}]",
                        base="quorum", name=base)
    refs = _refs((fn_or_result,) + rest, "gz.quorum")
    if n > len(refs):
        raise DefinitionError(f"gz.quorum({n}, ...): only {len(refs)} results given")
    return _collect(refs, f"result = [v for v, ok in zip(values, done) if ok][:{n}]", base="quorum", name=name,
                    join={"min_succeeded": n}, cancel_remaining=cancel_remaining or None)


def all_(*results, tolerate: bool = False, name: Optional[str] = None) -> Ref:
    """The results as one list, in order. With tolerate=True it waits for all
    of them however they end, and a failed one is None (the run continues -
    completed_with_failures); without, a failure fails the run as usual."""
    refs = _refs(results, "gz.all")
    return _collect(refs, "result = values", base="all", name=name, join="all_done" if tolerate else None)


def approval(signal: str, *, after=None, timeout: int = 86400, name: Optional[str] = None) -> Ref:
    """Wait for a person (or another system): the run is `waiting` until the
    signal arrives - `gleitzeit signal send <run> <signal> --payload '{...}'`.
    The result is the signal's payload. `after`: tasks to wait for first."""
    after = after if isinstance(after, (list, tuple)) else ([after] if after is not None else [])
    graph = _graph("gz.approval()")
    base = re.sub(r"[^A-Za-z0-9_-]", "_", f"approval_{signal}")
    # the wait's own timeout is a parameter of signal/wait (seconds, a day by
    # default) - not the task's timeout, which limits handlers to an hour
    ref = _add_task(graph, graph.new_id(name, base, explicit=name is not None), "signal",
                    {"signal_name": signal, "timeout": timeout}, method="signal/wait", depends_on=list(after))
    return ref.payload


def _branch(fn, value, check: Ref, where: str) -> Ref:
    """Record what `fn(value)` adds; every task of it waits for `check` (skipped
    with it when the condition does not hold)."""
    outer = _graph(where)
    recorder = _Graph()
    recorder.ids = set(outer.ids)
    token = _current.set(recorder)
    try:
        returned = fn(value)
    finally:
        _current.reset(token)
    local = {t["name"] for t in recorder.tasks}
    if not recorder.tasks or not isinstance(returned, Ref) or returned._task not in local:
        raise DefinitionError(f"{where}: the branch must add tasks and return a task's result")
    for t in recorder.tasks:
        deps = [d for d in t.get("depends_on", []) if d in local or d in outer.ids or d in t.get("_explicit", ())]
        t["depends_on"] = list(dict.fromkeys(deps + [check._task]))
        params = t.pop("params")
        t["params"] = params
        outer.add(t)
    return returned


def when(condition: str, value, then: Callable, otherwise: Optional[Callable] = None,
         name: Optional[str] = None) -> Ref:
    """Decide at run time: `then(value)` if `condition` holds for `value`, else
    `otherwise(value)`; the result is the branch that ran. The condition is an
    expression over the value's fields (`"score > 0.8"`) or `value` itself
    (`"value > 3"`). Without `otherwise` the result is skipped when the
    condition does not hold (and so is what depends on it).

        reply = gz.when("category == 'bug'", ticket, then=file_bug, otherwise=answer)"""
    if not isinstance(value, Ref) or isinstance(value, _Placeholder):
        raise DefinitionError("gz.when(condition, value, ...): value must be a task's result")
    graph = _graph("gz.when()")
    base = name or "when"

    def check(expression, suffix):
        return custom("validation", method="validation/evaluate", name=graph.new_id(None, f"{base}_{suffix}", False),
                      conditions=[{"name": suffix, "expression": expression}], mode="all", on_failure="skip",
                      context=value)
    yes = check(condition, "yes")
    results = [_branch(then, value, yes, "gz.when(then=...)")]
    if otherwise is not None:
        no = check(f"not ({condition})", "no")
        results.append(_branch(otherwise, value, no, "gz.when(otherwise=...)"))
    return _collect(results, "result = next(v for v, ok in zip(values, done) if ok)", base=base,
                    name=name, join="any_succeeded")


# ---------------------------------------------------------------- loops

def loop(body: Callable, *, max_iterations: int, start=None, until: Optional[str] = None,
         on_limit: Optional[str] = None, name: Optional[str] = None) -> Ref:
    """Repeat the tasks `body` adds until `until` holds, at most max_iterations
    times (docs/patterns/loop.md). `body(previous)` is called once, to record
    one iteration: `previous` is the previous iteration's result (in iteration
    1: `start`), `gleitzeit.iteration` its number. It returns the iteration's
    result (its last task). `until` is an expression over the iteration's
    results by task name: "critique.approved == True". The loop's result is
    the last iteration's.

        def improve(previous):
            notes = critique(previous)
            return revise(previous, notes)

        final = gleitzeit.loop(improve, start=draft(), until="critique.approved == True",
                               max_iterations=3)
    """
    outer = _graph("gleitzeit.loop()")
    body_graph = _Graph()
    body_graph.ids = set(outer.ids)            # body names must not repeat the workflow's
    reserved = set(outer.ids)
    token = _current.set(body_graph)
    try:
        params = (body.signature if isinstance(body, TaskFunction) else inspect.signature(body)).parameters
        last = body(_Placeholder("previous")) if params else body()
    finally:
        _current.reset(token)
    tasks = body_graph.tasks
    if not tasks:
        raise DefinitionError(f"loop {body.__name__}: the body adds no tasks")
    local = {t["name"] for t in tasks}
    if not isinstance(last, Ref) or last._task not in local or last._path:
        raise DefinitionError(f"loop {body.__name__}: return the iteration's result - the body's last task")
    outer_deps: List[str] = []
    for t in tasks:
        deps = []
        for d in t.get("depends_on", []):
            if d in local or d in reserved or d in t.get("_explicit", ()):
                deps.append(d)
                if d not in local and d not in outer_deps:
                    outer_deps.append(d)
        unknown = [d for d in t.pop("_explicit", ()) if d not in local and d not in reserved]
        if unknown:
            raise DefinitionError(f"loop task '{t['name']}' depends on unknown task(s): {', '.join(unknown)}")
        if deps:
            t["depends_on"] = deps
        else:
            t.pop("depends_on", None)
    if any(last._task in t.get("depends_on", []) for t in tasks):
        raise DefinitionError(f"loop {body.__name__}: the returned task must be the body's last one "
                              f"(no other body task may depend on it)")
    spec: Dict[str, Any] = {"tasks": tasks, "max_iterations": max_iterations}
    if start is not None:
        spec["start"] = _plain(start, "loop start")
        outer_deps += [d for d in _references(spec["start"]) if d in reserved and d not in outer_deps]
    if until is not None:
        spec["until"] = until
    if on_limit is not None:
        spec["on_limit"] = on_limit
    base = getattr(body, "__name__", "loop")
    base = "loop" if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", base) else base     # a lambda
    if name is None and base in local:             # gz.loop(review, ...): review is the body's task
        base = f"{base}_loop"
    loop_name = outer.new_id(name, base, explicit=name is not None)
    outer.ids |= body_graph.ids                # nor may later tasks repeat the body's names (any depth)
    task: Dict[str, Any] = {"name": loop_name, "loop": spec}
    if outer_deps:
        task["depends_on"] = outer_deps
    return outer.add(task)


# ---------------------------------------------------------------- agents

_PARSE_ACTION = '''import json, re
reply = inputs["reply"]
message = reply.get("message") if isinstance(reply, dict) and isinstance(reply.get("message"), dict) else None
calls = (message or {}).get("tool_calls") or []
chat_answer = message is not None and not calls
if calls:
    # native tool calling: the first call (the model sees it and asks again for the others)
    call = calls[0].get("function") or {}
    args = call.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {"input": args}
    reply = {"tool": call.get("name"), "input": next(iter(args.values())) if len(args) == 1 else args}
if isinstance(reply, dict) and "tool" not in reply:
    # the text of a model's result: shell (stdout), ollama (response), chat (message.content), ...
    message = reply.get("message") if isinstance(reply.get("message"), dict) else {}
    for text in (reply.get("stdout"), reply.get("response"), message.get("content"),
                 reply.get("text"), reply.get("content")):
        if isinstance(text, str):
            reply = text
            break
data = reply if isinstance(reply, dict) else None
if data is None:
    found = re.search(r"\\{.*\\}", str(reply), re.S)
    try:
        data = json.loads(found.group(0)) if found else None
    except ValueError:
        data = None
if (not isinstance(data, dict) or "tool" not in data) and chat_answer and str(reply).strip():
    # a chat reply without a tool call is the model's answer (tool-calling models end that way)
    result = {"tool": "done", "input": str(reply).strip()}
elif not isinstance(data, dict) or "tool" not in data:
    result = {"tool": "invalid", "input": str(reply)[:300],
              "error": 'the reply was not one JSON object {"tool": ..., "input": ...}'}
elif data["tool"] != "done" and data["tool"] not in TOOLS:
    result = {"tool": "invalid", "input": data.get("input"),
              "error": "unknown tool %r - the tools are: %s" % (data["tool"], ", ".join(TOOLS))}
else:
    result = {"tool": str(data["tool"]), "input": data.get("input")}
'''

_OBSERVE = '''state, action = inputs["state"], inputs[ACTION]
failed = (inputs.get("_join") or {}).get("failed") or []
tool = action["tool"]
if tool == "invalid":
    seen = action["error"]
elif tool == "done":
    seen = None
elif RESULTS[tool] in failed:
    seen = "the tool failed"
else:
    seen = inputs.get(RESULTS[tool])
done = tool == "done"
result = dict(state, steps=list(state.get("steps") or []) + [{"tool": tool, "input": action["input"], "result": seen}],
              done=done, answer=action["input"] if done else None)
'''


def tool_specs(tools) -> List[Dict[str, Any]]:
    """Task functions as tool definitions for a model's tool calling (the
    OpenAI / Ollama "function" format): the function's name, its docstring,
    its first parameter (a number if annotated int / float, else a string).
    gz.agent tools take one input - that parameter."""
    specs = []
    for tool in (list(tools.values()) if isinstance(tools, dict) else list(tools)):
        tool_name, description = _tool_info(tool)
        fn = getattr(tool, "fn", tool)
        params = list(inspect.signature(fn).parameters.values())
        if not params:
            raise DefinitionError(f"tool {tool_name}: it must take the input as its parameter")
        param = params[0]
        kind = "number" if param.annotation in (int, float) else "string"
        doc = (fn.__doc__ or "").strip()
        specs.append({"type": "function", "function": {
            "name": tool_name, "description": doc or description,
            "parameters": {"type": "object", "properties": {param.name: {"type": kind}}, "required": [param.name]}}})
    return specs


def _tool_info(tool) -> Tuple[str, str]:
    """(name, description) of a tool: its function's name and docstring's first line."""
    fn = getattr(tool, "fn", tool)
    tool_name = getattr(fn, "__name__", "")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tool_name or ""):
        raise DefinitionError(f"gz.agent: a tool must be a named function (@gz.task or def), not {tool!r}")
    return tool_name, ((fn.__doc__ or "").strip().splitlines() or [""])[0]


def agent(decide: Callable, tools, *, question=None, start: Optional[Dict[str, Any]] = None,
          max_rounds: int = 10, on_limit: Optional[str] = None, name: Optional[str] = None) -> Ref:
    """An agent loop (docs/patterns/agent.md): each round `decide(state)` asks
    a model for the next action - a JSON object {"tool": ..., "input": ...},
    "done" with the answer as input - the chosen tool runs as its own task,
    and its result is added to the state; until the model is done, at most
    `max_rounds` rounds.

    `tools`: task functions (or functions adding a task) taking the input;
    their names and docstrings describe them in the state. The state is
    {"question", "tools", "steps": [{"tool", "input", "result"}], "done",
    "answer"} (and what `start` adds); the result is the last state. A reply
    that is not such an object, or names an unknown tool, becomes a step with
    the error - the model sees it in the next round.

    It builds the same graph as examples/yaml/agent_loop.yaml: a loop
    whose body is decide, action (the parsed reply), a validation per tool,
    the tools, observe - every decision and tool call is a task of the run.
    Tools not chosen in a round are skipped (the run ends completed_with_skips).
    """
    tools = list(tools.values()) if isinstance(tools, dict) else list(tools)
    if not tools:
        raise DefinitionError("gz.agent: give at least one tool")
    infos = [_tool_info(t) for t in tools]
    tool_names = [n for n, _ in infos]
    if len(set(tool_names)) != len(tool_names) or {"done", "invalid"} & set(tool_names):
        raise DefinitionError(f"gz.agent: tool names must be unique and not 'done' / 'invalid': {tool_names}")
    state = dict(start or {})
    if question is not None:
        state["question"] = _plain(question, "gz.agent question")
    state.setdefault("tools", [{"name": n, "description": d} for n, d in infos])
    state.setdefault("steps", [])

    def round_(previous):
        graph = _graph("gz.agent()")
        reply = decide(previous)
        if not isinstance(reply, Ref) or isinstance(reply, _Placeholder):
            raise DefinitionError("gz.agent: decide(state) must add a task and return its result")
        action = python(f"TOOLS = {tool_names!r}\n" + _PARSE_ACTION,
                        name=graph.new_id(None, "action", False), reply=reply)
        results = {}
        for tool, tool_name in zip(tools, tool_names):
            use = custom("validation", method="validation/evaluate", name=graph.new_id(None, f"use_{tool_name}", False),
                         conditions=[{"name": "tool", "expression": f"tool == {tool_name!r}"}], mode="all",
                         on_failure="skip", context=action)
            results[tool_name] = _branch(tool, action.input, use, "gz.agent(tools=...)")._task
        code = f"ACTION = {action._task!r}\nRESULTS = {results!r}\n" + _OBSERVE
        return python(code, name=graph.new_id(None, "observe", False), join="any_succeeded",
                      depends_on=[action] + [Ref(r) for r in results.values()], state=previous)

    round_.__name__ = name or "agent"
    return loop(round_, start=state, until="done == True", max_iterations=max_rounds, on_limit=on_limit,
                name=name)


# ---------------------------------------------------------------- @gleitzeit.task

_RESULT = "$result"

# Put into a task function's code when results come through `inputs` (a
# tolerant join): {"$result": task, "path": [...]} -> the value, or None.
_SOFT_ARGS = '''def _args(value):
    if isinstance(value, dict) and set(value) == {"$result", "path"}:
        found = inputs.get(value["$result"])
        for key in value["path"]:
            if isinstance(found, dict):
                found = found.get(key)
            elif isinstance(found, list) and key.lstrip("-").isdigit() and -len(found) <= int(key) < len(found):
                found = found[int(key)]
            else:
                found = None
        return found
    if isinstance(value, dict):
        return {k: _args(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_args(v) for v in value]
    return value

'''


def _soft_results(value):
    """(value with each result Ref as {"$result": task, "path": [...]}, tasks used)."""
    used: List[str] = []

    def walk(v):
        if isinstance(v, Ref) and not isinstance(v, _Placeholder):
            used.append(v._task)
            return {_RESULT: v._task, "path": list(v._path)}
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [walk(x) for x in v]
        return v
    return walk(value), used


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

    def __call__(self, *args, name: Optional[str] = None, depends_on=None, join=None, optional=None,
                 cancel_remaining=None, files=None, **kwargs) -> Ref:
        """Add the function as a task; `join=`, `optional=`, `cancel_remaining=`
        as in docs/patterns/join_rules.md. With a join rule that lets it run
        without all of its dependencies, an argument that is another task's
        result is None if that task did not complete. `files=`: files of the
        run it reads - `fetch` (all of that task's), `fetch["*.pdf"]` - in
        `input_dir`/<task>/<name> (`input_files`: their paths)."""
        specs, file_deps = _files(files, f"{self.fn.__name__}()")
        if specs:
            depends_on = list(depends_on or []) + [d for d in file_deps if d not in (depends_on or [])]
        return self._task(args, kwargs, name, depends_on,
                          _options(join, optional, cancel_remaining), f"{self.fn.__name__}()", specs)

    def _task(self, args, kwargs, name, depends_on, options, where, files=None) -> Ref:
        graph = _graph(where)
        try:
            bound = self.signature.bind(*args, **kwargs)
        except TypeError as e:
            raise DefinitionError(f"{where}: {e}")
        bound.apply_defaults()
        wanted = name or self.task_name
        task_id = graph.new_id(wanted, self.fn.__name__, explicit=wanted is not None)
        arguments, code, depends_on = dict(bound.arguments), self.code, list(depends_on or [])
        if options.get("join") not in (None, "all_succeeded"):
            # a dependency may not complete: pass results through `inputs` (absent
            # -> None) instead of ${...}, which would fail the task
            arguments, used = _soft_results(arguments)
            depends_on += [d for d in used if d not in depends_on]
            code = code.replace(f"result = {self.fn.__name__}(**inputs[{_ARGS!r}])",
                                _SOFT_ARGS + f"result = {self.fn.__name__}(**_args(inputs[{_ARGS!r}]))")
        params: Dict[str, Any] = {"code": code, "inputs": {_ARGS: arguments}}
        if self.env:
            params["env"] = self.env
        if files:
            params["files"] = files
        return _add_task(graph, task_id, "python", params, depends_on=depends_on,
                         timeout=self.timeout, retry=self.retry, options=options)

    def __repr__(self):
        return f"<gleitzeit.task {self.fn.__name__}>"


@overload
def task(fn: Callable) -> TaskFunction: ...
@overload
def task(fn: None = None, *, name: Optional[str] = None,
         timeout: Optional[int] = None,
         retry: Optional[int] = None, env: Optional[Dict[str, str]] = None) -> Callable[[Callable], TaskFunction]: ...
def task(fn: Optional[Callable] = None, *, name: Optional[str] = None,
         timeout: Optional[int] = None,
         retry: Optional[int] = None, env: Optional[Dict[str, str]] = None
         ) -> Union[TaskFunction, Callable[[Callable], TaskFunction]]:
    """Make a function a Gleitzeit task: `@gleitzeit.task` or `@gleitzeit.task(timeout=60)`.

    Called inside a workflow function it adds a Python task (its return value is
    the result); `.fn(...)` runs the plain function, e.g. in tests.
    """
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


def _wrap(value):
    """Result dicts with attribute access - also inside a map's list of results."""
    if isinstance(value, dict):
        return Result(value)
    if isinstance(value, list):
        return [Result(v) if isinstance(v, dict) else v for v in value]
    return value


class Run:
    """A finished (or timed out) run: `run["task_name"]` is that task's result."""

    def __init__(self, workflow_id: str, status: str, tasks: Dict[str, Dict[str, Any]],
                 results: Dict[str, Any]):
        self.workflow_id, self.status, self.tasks = workflow_id, status, tasks
        self._results = results
        self._result_of: Optional[Ref] = None       # what the workflow function returned
        self._api = (None, None)                   # (api_url, api_key) - for run.report

    @property
    def result(self):
        """The result of what the workflow function returned (`return gz.loop(...)`);
        None if it returned nothing. TaskFailed if that task did not complete."""
        ref = self._result_of
        if ref is None:
            return None
        value = self[ref._task]
        for key in ref._path:
            value = value[int(key)] if isinstance(value, list) and key.lstrip("-").isdigit() else value[key]
        return value

    @property
    def report(self) -> Dict[str, Any]:
        """The run's report from the server (docs/decisions/reports.md): the result,
        the outcome, every task, the history. `run.report_markdown()` as text."""
        return _sync(self.report_async())

    async def report_async(self, format: str = "json"):
        async with _client(*self._api) as client:
            return await client.get_workflow_report(self.workflow_id, format=format)

    def report_markdown(self) -> str:
        return _sync(self.report_async("markdown"))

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
        if task is None and "(workflow)" in self.tasks:
            # the run failed before any task ran - e.g. its definition was refused
            raise TaskFailed(f"The run {self.status} before any task ran: {self.tasks['(workflow)'].get('error')}")
        if task is None:
            raise KeyError(f"No task '{task_id}' in this run ({', '.join(self.tasks)})")
        raise TaskFailed(f"Task '{task_id}' is {task.get('status')}"
                         + (f": {task['error']}" if task.get("error") else ""))

    def __repr__(self):
        return f"<Run {self.workflow_id} {self.status}>"


def _client(api_url, api_key):
    from .client import GleitzeitClient
    # both passed through unchanged: the client applies the one order - the
    # argument, then GLEITZEIT_API_URL / the token sources, then the default
    return GleitzeitClient(api_url, api_key=api_key)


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
                results[key] = _wrap(value)
        if status != "timeout" and not tasks and status == "failed":
            state = await client.get_workflow_status(wf_id)
            tasks["(workflow)"] = {"status": "failed", "error": getattr(state, "error", None)}
        run = Run(wf_id, status, tasks, results)
        run._api = (api_url, api_key)
        return run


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
        return self._build(*args, **kwargs)[0]

    def _build(self, *args, **kwargs):
        """(definition, the returned result - a Ref or None)."""
        graph = _Graph()
        token = _current.set(graph)
        try:
            returned = self.fn(*args, **kwargs)
        finally:
            _current.reset(token)
        if returned is not None and (not isinstance(returned, Ref) or isinstance(returned, _Placeholder)
                                     or returned._task not in graph.ids):
            raise DefinitionError(f"Workflow '{self.name}' returns {returned!r} - return a task's result "
                                  f"(it becomes run.result) or nothing")
        if not graph.tasks:
            raise DefinitionError(f"Workflow '{self.name}' has no tasks")
        top = {t["name"] for t in graph.tasks}
        owner: Dict[str, str] = {}                 # a body task -> the map / loop it is in

        def own(body, holder):
            for b in body or []:
                owner.setdefault(b.get("name"), holder)
                own(b.get("tasks"), holder)
        for t in graph.tasks:
            own(t.get("tasks"), t["name"])
        for t in graph.tasks:
            # files: of a body task after its map - the files of all its items: depend on the map
            params = t.get("params") or {}
            file_heads = {str(spec).split("/", 1)[0] for key in ("files", "images", "body_file")
                          for spec in ([params[key]] if isinstance(params.get(key), str) else params.get(key) or [])}
            deps = []
            for d in t.get("depends_on", []):
                d = owner[d] if d in graph.ids and d not in top and d in file_heads and d in owner else d
                if d not in deps:
                    deps.append(d)
            if "depends_on" in t:
                t["depends_on"] = deps
            inside = [d for d in t.get("depends_on", []) if d in graph.ids and d not in top]
            if inside:
                raise DefinitionError(f"Task '{t['name']}' uses {', '.join(inside)} - a task inside a map or "
                                      f"loop body; use the map's / loop's result")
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
        if isinstance(returned, Ref):
            definition["result"] = str(returned)       # what the run returns - known to the server
        return definition, returned

    def to_yaml(self, *args, **kwargs) -> str:
        """The workflow as YAML - `gleitzeit submit` runs it."""
        import yaml
        return yaml.safe_dump(self.to_dict(*args, **kwargs), sort_keys=False, allow_unicode=True)

    async def run_async(self, *args, api_url: Optional[str] = None, api_key: Optional[str] = None,
                        timeout: int = 300, **kwargs) -> Run:
        definition, returned = self._build(*args, **kwargs)
        run = await _submit_and_collect(definition, api_url, api_key, timeout)
        run._result_of = returned
        return run

    def run(self, *args, api_url: Optional[str] = None, api_key: Optional[str] = None,
            timeout: int = 300, **kwargs) -> Run:
        """Submit, wait (up to `timeout` s), return the Run with results by task name."""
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
