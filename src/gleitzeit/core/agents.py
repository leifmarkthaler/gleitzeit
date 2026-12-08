"""The agents in a run - derived from what the run recorded, read-only (the run
page's Agents tab, GET /workflows/{id}/agents). Nothing here is stored or
changes how a run runs; the deeper audit record (every execution, files,
an evidence chain) is a design draft (docs/design/audit.md).

What counts as an agent - rules, configurable in gleitzeit.yaml (`agents:`),
these the defaults:

    agents:
      methods: [ollama/generate, ollama/chat, openai/chat, vllm/chat, vllm/completions, kev/decide, kev/permute]
      programs: [claude, codex, gemini, llm, aichat, aider, goose, opencode, cursor-agent, ollama]
      names: []            # glob patterns over task names, e.g. ["agent*", "*-reviewer"]

- a model task (its method in `methods`);
- a shell task running an agent program (`programs`; also through
  `sh -c "claude ..."`);
- any task whose name matches `names` - for what the rules cannot know.

Per agent: how it was found, the model, status and times, tokens where the
provider reports them, the prompt (from the task's input, reconstructed as for
the task page) and the answer, the tool calls a model asked for, which tasks
used it, and where it sits (a map's item, a loop's round). Agent loops (an
agent inside a loop) are also given round by round, with the round's other
tasks (the tools) and their results. Tasks added while the run ran (by an
agent or a person, recorded as commits) are listed with author and time.
"""

import fnmatch
import json
import os
import shlex
from typing import Any, Dict, List, Optional

from . import run_times

DEFAULT_RULES = {
    "methods": ["ollama/generate", "ollama/chat", "openai/chat", "vllm/chat", "vllm/completions",
                "kev/decide", "kev/permute"],
    "programs": ["claude", "codex", "gemini", "llm", "aichat", "aider", "goose", "opencode", "cursor-agent", "ollama"],
    "names": [],
}
SHELLS = ("sh", "bash", "zsh", "dash")
TEXT_CHARS = 20000          # a prompt or answer longer than this is cut (the task page has it whole)
PREVIEW_CHARS = 300         # a round's tool result
MAX_DETAILED = 200          # agents with prompt and answer; beyond, the summary only


def rules(config: Optional[Dict[str, Any]] = None) -> Dict[str, List[str]]:
    """The detection rules: gleitzeit.yaml `agents:` over the defaults (a key
    given there replaces the default list)."""
    if config is None:
        try:
            from .config_manager import load_config
            config = load_config() or {}
        except Exception:
            config = {}
    given = config.get("agents") or {}
    out = {}
    for key, default in DEFAULT_RULES.items():
        value = given.get(key, default)
        out[key] = [str(v) for v in value] if isinstance(value, (list, tuple)) else list(default)
    return out


def _program(params: Dict[str, Any]) -> Optional[str]:
    """The program a shell task runs - through `sh -c "..."` the script's first word."""
    command = os.path.basename(str(params.get("command") or ""))
    args = [str(a) for a in params.get("args") or []]
    if command in SHELLS and "-c" in args:
        script = args[args.index("-c") + 1] if args.index("-c") + 1 < len(args) else ""
        try:
            words = shlex.split(script)
        except ValueError:
            words = script.split()
        return os.path.basename(words[0]) if words else command
    return command or None


def detect(node: Dict[str, Any], name: str, rule: Dict[str, List[str]]) -> Optional[Dict[str, str]]:
    """How a task counts as an agent ({"by": ..., "via": ...}), or None. A map's
    or loop's collector is not one - its items and rounds are."""
    if node.get("type") in ("map", "loop") or node.get("map") is not None or node.get("loop") is not None:
        return None
    method = node.get("method") or ""
    if method in rule["methods"]:
        return {"by": "method", "via": method}
    params = node.get("params") or {}
    if method == "shell/exec":
        program = _program(params)
        if program and program in rule["programs"]:
            return {"by": "program", "via": f"shell: {program}"}
    for pattern in rule["names"]:
        if fnmatch.fnmatchcase(name, pattern):
            return {"by": "name", "via": f"name: {pattern}"}
    return None


MODEL_TYPES = ("ollama", "openai", "vllm")       # an archive summary from before 0.3.3 knows only the type


def model_of(node: Dict[str, Any]) -> Optional[str]:
    """The model a task names: a model task's `model`, a program's --model / -m."""
    params = node.get("params") or {}
    if str(node.get("method") or "").startswith("kev/"):
        return None                  # "kev-latest" says nothing - the result names the checkpoint that answered
    if params.get("model"):
        return str(params["model"])
    if node.get("method") == "shell/exec":
        # -m is the model for codex, gemini, llm - for aider it is the message (the prompt)
        short = () if os.path.basename(str(params.get("command") or "")) == "aider" else ("-m",)
        return _flag([str(a) for a in params.get("args") or []], "--model", *short)
    return None


def list_fields(node: Dict[str, Any], name: str, rule: Dict[str, List[str]],
                result: Any = None) -> Optional[Dict[str, Any]]:
    """For the task list's agents (GET /tasks/list?agents=true): how it was
    found, the model, tokens (from the result, where it is at hand - not a
    blob). None if the task is not an agent."""
    how = detect(node, name, rule)
    if how is None:
        return None
    out = {"by": how["by"], "via": how["via"], "model": model_of(node), "tokens": None}
    if isinstance(result, dict) and "$blob" not in result:
        out["tokens"] = _tokens(result)
        out["model"] = out["model"] or result.get("model")
    return out


def summary_fields(node: Dict[str, Any]) -> Dict[str, Any]:
    """What an archive summary keeps of a task, so its agents can still be
    found by the rules once the run is archived: method, program, model."""
    out = {"method": node.get("method") or ""}
    if out["method"] == "shell/exec":
        out["program"] = _program(node.get("params") or {})
    model = model_of(node)
    if model:
        out["model"] = model
    return out


def node_from_summary(task: Dict[str, Any]) -> Dict[str, Any]:
    """A task of an archive summary as a node for `detect` - one from before
    the method was kept counts by its type (ollama, openai, vllm: a model call)."""
    method = task.get("method")
    if method is None and task.get("type") in MODEL_TYPES:
        method = f"{task['type']}/chat"
    params = {"command": task["program"]} if task.get("program") else {}
    if task.get("model"):
        params["model"] = task["model"]
    return {"method": method or "", "type": task.get("type"), "params": params}


def _kev_prompt(state: Any, questions: Dict[str, Any]) -> str:
    """What a Kev task was asked: the text it read, then each question with its options."""
    text = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False, indent=2, default=str)
    lines = [text, ""]
    for qid, q in questions.items():
        q = q if isinstance(q, dict) else {}
        instructions = q.get("instructions")
        instructions = instructions if isinstance(instructions, str) else json.dumps(instructions, ensure_ascii=False)
        lines.append(f"[{qid}] ({q.get('type')}) {instructions or ''}".rstrip())
        criteria = q.get("criteria")
        if isinstance(criteria, dict):
            lines += [f"    - {k}: {v}" if v else f"    - {k}" for k, v in criteria.items()]
        elif isinstance(criteria, list):
            lines += [f"    {i}. {v}" for i, v in enumerate(criteria)]
    return "\n".join(lines)


def _cut(text: Any, limit: int = TEXT_CHARS) -> Dict[str, Any]:
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, indent=2, default=str)
    return {"text": text[:limit], "cut": len(text) > limit, "size": len(text)}


def _flag(args: List[str], *names: str) -> Optional[str]:
    """The value after a flag (`--model haiku`, `-m haiku`, `--model=haiku`)."""
    for i, a in enumerate(args):
        for n in names:
            if a == n and i + 1 < len(args):
                return args[i + 1]
            if a.startswith(n + "="):
                return a.split("=", 1)[1]
    return None


def _shell_prompt(params: Dict[str, Any]) -> Any:
    """What a shell agent was asked: the value of -p / --print / --prompt, else
    stdin, else the longest argument (a prompt is usually the long one)."""
    args = [str(a) for a in params.get("args") or []]
    for flag in ("-p", "--print", "--prompt"):
        if flag in args and args.index(flag) + 1 < len(args):
            value = args[args.index(flag) + 1]
            if not value.startswith("-"):
                return value
    if params.get("stdin"):
        return params["stdin"]
    return max(args, key=len) if args else ""


def _tokens(result: Dict[str, Any]) -> Optional[Dict[str, int]]:
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    tokens_in = result.get("prompt_eval_count", usage.get("prompt_tokens") or usage.get("input_tokens"))
    tokens_out = result.get("eval_count", usage.get("completion_tokens") or usage.get("output_tokens"))
    if tokens_in is None and tokens_out is None:
        return None
    return {"in": tokens_in, "out": tokens_out}


def _tool_calls(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    calls = ((result.get("message") or {}).get("tool_calls") or []) if isinstance(result.get("message"), dict) else []
    out = []
    for call in calls:
        fn = call.get("function") or {}
        out.append({"name": fn.get("name") or call.get("name"), "arguments": fn.get("arguments", call.get("arguments"))})
    return out


def _preview(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict) and "valid" in value and "mode" in value:      # a validation task: a route
        return "taken" if value.get("valid") else "not taken"
    if isinstance(value, dict) and set(value) >= {"stdout", "exit_code"}:
        value = value.get("stdout")
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text[:PREVIEW_CHARS] + ("…" if len(text) > PREVIEW_CHARS else "")


async def agents_of(manifest: Dict[str, Any], reader=None, archive=None, summary: bool = False,
                    config: Optional[Dict[str, Any]] = None, only: Optional[str] = None) -> Dict[str, Any]:
    """The agents of a run, from its manifest (live: archive.build_manifest;
    archived: the stored one). `summary`: without prompts, answers and rounds -
    cheap, for whether there are any. `only`: just this task (by id) - the
    Agents page opening one row."""
    from . import run_graph
    from .archive import ManifestRedis
    from .report import _value_loader
    from .task_record import get_input

    wf = manifest["workflow_id"]
    view = ManifestRedis(manifest)
    reader = reader or view
    value_of = _value_loader(reader, archive)
    rule = rules(config)

    graph = await run_graph.load(view, wf)
    nodes = {t["id"]: t for t in (graph.tasks if graph else (manifest.get("definition") or {}).get("tasks", []))}
    entries = manifest.get("tasks") or []
    name_of = {e["task_id"]: e["key"] for e in entries}
    users: Dict[str, List[str]] = {}
    for tid, node in nodes.items():
        for dep in node.get("dependencies") or []:
            users.setdefault(dep, []).append(name_of.get(tid, node.get("key", tid)))

    found = []
    for entry in entries:
        if only and entry["task_id"] != only:
            continue
        node = nodes.get(entry["task_id"]) or {}
        how = detect(node, entry["key"], rule)
        if how:
            found.append((entry, node, how))

    agents = []
    for i, (entry, node, how) in enumerate(found):
        state = entry.get("state") or {}
        begin = state.get("started_at") or state.get("executed_at")
        end = state.get("completed_at") or state.get("failed_at") or state.get("cancelled_at")
        params = node.get("params") or {}
        scope = node.get("scope") or []
        agent = {
            "task": entry["key"], "task_id": entry["task_id"], "by": how["by"], "via": how["via"],
            "model": model_of(node),
            "status": state.get("status") or "pending",
            "started_at": begin, "finished_at": end, "duration_s": run_times.seconds(begin, end),
            "attempts": len(entry.get("attempts") or []) or int(state.get("attempts") or 0),
            "scope": scope, "used_by": sorted(users.get(entry["task_id"], [])),
            "error": (state.get("error") or "")[:4000] or None,
        }
        if not summary and i < MAX_DETAILED:
            inputs, _ = await get_input(reader, wf, entry["task_id"])
            inputs = inputs or {}
            if node.get("method") == "shell/exec":
                agent["prompt"] = _cut(await value_of(_shell_prompt(inputs)))
            elif str(node.get("method") or "").startswith("kev/"):
                agent["prompt"] = _cut(_kev_prompt(await value_of(inputs.get("state", "")), inputs.get("questions") or {}))
            elif inputs.get("messages"):
                agent["messages"] = [{"role": m.get("role"), "content": _cut(await value_of(m.get("content")))}
                                     for m in inputs["messages"] if isinstance(m, dict)]
                if inputs.get("system"):
                    agent["system"] = _cut(await value_of(inputs["system"]))
            else:
                agent["prompt"] = _cut(await value_of(inputs.get("prompt", "")))
                if inputs.get("system"):
                    agent["system"] = _cut(await value_of(inputs["system"]))
            if inputs.get("tools"):
                agent["tools_offered"] = [((t.get("function") or t).get("name")) for t in inputs["tools"] if isinstance(t, dict)]
            result = await value_of(state.get("result")) if state.get("result") is not None else None
            if isinstance(result, dict):
                agent["model"] = agent["model"] or result.get("model")
                agent["tokens"] = _tokens(result)
                agent["tool_calls"] = _tool_calls(result)
                if "stdout" in result:
                    agent["answer"] = _cut(result.get("stdout") or "")
                    agent["exit_code"] = result.get("exit_code")
                    if result.get("stderr"):
                        agent["stderr"] = _cut(result["stderr"], 4000)
                else:
                    agent["answer"] = _cut(result.get("response", result.get("text", result)))
            elif result is not None:
                agent["answer"] = _cut(result)
        agents.append(agent)

    changes = _changes(manifest, nodes, name_of)
    added = {name: {"version": c["version"], "author": c["author"]} for c in changes for name in c["tasks"]}
    for agent in agents:
        if agent["task"] in added:
            agent["added"] = added[agent["task"]]           # added while the run ran - by whom
    out = {"workflow_id": wf, "rules": rule, "count": len(agents), "agents": agents, "changes": changes}
    if not summary and not only:
        out["loops"] = await _loops(agents, entries, nodes, value_of)
    return out


def _changes(manifest: Dict[str, Any], nodes: Dict[str, Any], name_of: Dict[str, str]) -> List[Dict[str, Any]]:
    """Tasks added while the run ran (commits with cause "added"): who, when, which."""
    graph = manifest.get("graph") or {}
    objects = graph.get("objects") or {}
    by_version: Dict[Any, List[str]] = {}            # the added nodes, per commit version
    for entry in graph.get("added") or []:
        task = entry.get("task") or {}
        by_version.setdefault(entry.get("v"), []).append(name_of.get(task.get("id"), task.get("key") or task.get("id")))
    out = []
    for address in graph.get("commits") or []:
        raw = objects.get(address)
        commit = json.loads(raw) if isinstance(raw, str) else (raw or {})
        cause = commit.get("cause") or {}
        if cause.get("kind") != "added":
            continue
        version = commit.get("version")
        tasks = by_version.get(version, [])
        out.append({"version": version, "author": cause.get("author"), "time": commit.get("time"), "tasks": tasks})
    return out


async def _loops(agents, entries, nodes, value_of) -> List[Dict[str, Any]]:
    """Agent loops round by round: each loop with an agent inside, per iteration
    every task of the round (the decision, the tools) with its status and result."""
    loops: Dict[str, Dict[int, List[Dict[str, Any]]]] = {}
    agent_ids = {a["task_id"] for a in agents}
    loop_names = {s["task"] for a in agents for s in a["scope"] if s.get("kind") == "loop"}
    for entry in entries:
        node = nodes.get(entry["task_id"]) or {}
        for s in node.get("scope") or []:
            if s.get("kind") == "loop" and s.get("task") in loop_names:
                state = entry.get("state") or {}
                result = await value_of(state.get("result")) if state.get("result") is not None else None
                loops.setdefault(s["task"], {}).setdefault(int(s.get("iteration") or 0), []).append({
                    "task": entry["key"], "task_id": entry["task_id"], "agent": entry["task_id"] in agent_ids,
                    "type": node.get("type") or (node.get("protocol") or "").split("/")[0],
                    "status": state.get("status") or "pending",
                    "started_at": state.get("started_at") or state.get("executed_at"),
                    "result": _preview(result), "error": (state.get("error") or "")[:300] or None})
                break
    out = []
    for name, rounds in loops.items():
        out.append({"loop": name, "rounds": [{"iteration": it, "tasks": sorted(tasks, key=lambda t: t["started_at"] or "~")}
                                             for it, tasks in sorted(rounds.items())]})
    return out
