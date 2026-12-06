"""The agents in a run (core/agents.py, GET /workflows/{id}/agents) - derived,
read-only: what counts as an agent (rules), what is shown per agent, agent loops
round by round, tasks added while the run ran. No model needed: a model-like
task is a python task named by a rule; a listed agent program runs through
`sh -c "... || true"` (it need not be installed)."""

import asyncio

import pytest
import redis.asyncio as aioredis

from gleitzeit.client import GleitzeitClient
from gleitzeit.core import agents as A
from conftest import API_URL, REDIS_URL
from test_e2e import finish, py

RULES = A.rules({})


# ---------------------------------------------------------------- what counts as an agent

@pytest.mark.parametrize("node, name, via", [
    ({"method": "ollama/chat", "params": {"model": "m"}}, "x", "ollama/chat"),
    ({"method": "openai/chat"}, "x", "openai/chat"),
    ({"method": "shell/exec", "params": {"command": "claude", "args": ["-p", "hi"]}}, "x", "shell: claude"),
    ({"method": "shell/exec", "params": {"command": "/usr/local/bin/codex"}}, "x", "shell: codex"),
    ({"method": "shell/exec", "params": {"command": "sh", "args": ["-c", "gemini -p 'hi' | tee out"]}}, "x", "shell: gemini"),
])
def test_agents_are_found_by_method_and_program(node, name, via):
    assert A.detect(node, name, RULES)["via"] == via


@pytest.mark.parametrize("node", [
    {"method": "ollama/embeddings"},                                   # an embedding is not an agent
    {"method": "python/execute"},
    {"method": "shell/exec", "params": {"command": "echo", "args": ["claude"]}},
    {"method": "shell/exec", "params": {"command": "sh", "args": ["-c", "echo claude"]}},
    {"type": "map", "method": "ollama/generate"},                       # a map's collector: its items are
    {"type": "loop", "method": "ollama/chat"},
])
def test_not_agents(node):
    assert A.detect(node, "x", RULES) is None


def test_names_and_rules_from_the_config():
    rule = A.rules({"agents": {"names": ["agent*", "*-reviewer"], "programs": ["mybot"]}})
    assert rule["methods"] == A.DEFAULT_RULES["methods"]               # not given: the default
    assert rule["programs"] == ["mybot"]                              # given: replaces the default
    assert A.detect({"method": "python/execute"}, "agent-7", rule)["by"] == "name"
    assert A.detect({"method": "http/request"}, "code-reviewer", rule)["via"] == "name: *-reviewer"
    assert A.detect({"method": "shell/exec", "params": {"command": "mybot"}}, "x", rule)["via"] == "shell: mybot"
    assert A.detect({"method": "shell/exec", "params": {"command": "claude"}}, "x", rule) is None


def test_what_is_read_from_a_task():
    assert A._shell_prompt({"command": "claude", "args": ["-p", "the prompt", "--model", "haiku"]}) == "the prompt"
    assert A._shell_prompt({"command": "llm", "stdin": "from stdin"}) == "from stdin"
    assert A._shell_prompt({"command": "x", "args": ["a", "the longest argument", "b"]}) == "the longest argument"
    assert A._flag(["-p", "x", "--model", "haiku"], "--model", "-m") == "haiku"
    assert A._flag(["--model=sonnet"], "--model") == "sonnet"
    assert A._tokens({"prompt_eval_count": 10, "eval_count": 3}) == {"in": 10, "out": 3}            # ollama
    assert A._tokens({"usage": {"prompt_tokens": 5, "completion_tokens": 2}}) == {"in": 5, "out": 2}  # openai
    assert A._tokens({"usage": {"input_tokens": 7, "output_tokens": 1}}) == {"in": 7, "out": 1}
    assert A._tokens({"response": "x"}) is None
    calls = A._tool_calls({"message": {"tool_calls": [{"function": {"name": "lookup", "arguments": {"q": "a"}}}]}})
    assert calls == [{"name": "lookup", "arguments": {"q": "a"}}]
    assert A._preview({"valid": False, "mode": "all"}) == "not taken"


def test_archived_runs_keep_what_finds_their_agents():
    """The archive summary keeps method, program and model per task, so the
    Agents page still finds a run's agents once it is archived; a summary from
    before that knows only the type - a model task still counts by it."""
    shell = {"method": "shell/exec", "params": {"command": "sh", "args": ["-c", "claude -p hi --model haiku"]}}
    kept = A.summary_fields(shell)
    assert kept == {"method": "shell/exec", "program": "claude"}               # the model is in the script
    assert A.list_fields(A.node_from_summary({**kept, "type": "shell"}), "x", RULES)["via"] == "shell: claude"
    model = A.summary_fields({"method": "ollama/chat", "params": {"model": "qwen3.5:4b"}})
    assert A.list_fields(A.node_from_summary(model), "x", RULES)["model"] == "qwen3.5:4b"
    old = {"type": "ollama", "key": "x"}                                       # before 0.3.3
    assert A.list_fields(A.node_from_summary(old), "x", RULES)["by"] == "method"
    assert A.list_fields(A.node_from_summary({"type": "python"}), "x", RULES) is None
    assert A.list_fields(A.node_from_summary({"type": "shell"}), "x", RULES) is None


def test_list_fields_read_tokens_but_not_a_blob():
    node = {"method": "openai/chat", "params": {}}
    got = A.list_fields(node, "x", RULES, {"model": "gpt-x", "usage": {"prompt_tokens": 3, "completion_tokens": 1}})
    assert got == {"by": "method", "via": "openai/chat", "model": "gpt-x", "tokens": {"in": 3, "out": 1}}
    assert A.list_fields(node, "x", RULES, {"$blob": "sha256:…", "size": 9})["tokens"] is None


# ---------------------------------------------------------------- a run

DECIDE = ("result = {'response': '', 'model': 'fake-1', 'usage': {'prompt_tokens': 11, 'completion_tokens': 4},"
          " 'message': {'tool_calls': [{'function': {'name': 'lookup', 'arguments': {'q': 'round'}}}]}}")


async def _agents_in_process(wf, names):
    from gleitzeit.core.archive import build_manifest
    r = aioredis.from_url(REDIS_URL)
    try:
        manifest = await build_manifest(r, wf, events=False)
        return await A.agents_of(manifest, reader=r, config={"agents": {"names": names}})
    finally:
        await r.aclose()


@pytest.mark.api
async def test_agents_of_a_run_and_its_loop_round_by_round():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "agents", "tasks": [
            {"name": "agent", "loop": {"start": {"n": 0}, "tasks": [
                py("decide", DECIDE),
                py("tool", "", ["decide"],
                   params={"inputs": {"state": "${previous}"}, "code": "result = 'fact ' + str(inputs['state']['n'])"}),
                py("next", "", ["tool"],
                   params={"inputs": {"state": "${previous}"}, "code": "result = {'n': inputs['state']['n'] + 1}"}),
             ], "until": "n >= 2", "max_iterations": 3}},
            {"name": "ask", "type": "shell",
             "params": {"command": "sh", "args": ["-c", "aichat --model tiny 'what now' 2>/dev/null || echo fallback"]}},
        ]})).workflow_id
        status, _ = await finish(c, wf, 60)
        summary = await c._request("GET", f"/workflows/{wf}/agents", params={"summary": "true"})
    assert status == "completed"

    # server rules (the defaults): the shell task running a listed program, through sh -c
    assert [a["task"] for a in summary["agents"]] == ["ask"] and summary["agents"][0]["via"] == "shell: aichat"

    # the Agents page: the task list's agents, and one agent opened
    async with GleitzeitClient(API_URL) as c:
        listed = (await c._request("GET", "/tasks/list", params={"agents": "true", "workflow_id": wf}))["tasks"]
        (ask_entry,) = listed
        one = await c._request("GET", f"/tasks/{ask_entry['task_id']}/agent")
        others = (await c._request("GET", "/tasks/list", params={"workflow_id": wf}))["tasks"]
        not_agent = next(t for t in others if t["name"] == "decide#1")
        with pytest.raises(Exception, match="not an agent"):
            await c._request("GET", f"/tasks/{not_agent['task_id']}/agent")
    assert ask_entry["name"] == "ask" and ask_entry["agent"]["via"] == "shell: aichat" and "agent" not in not_agent
    assert one["task"] == "ask" and one["workflow_id"] == wf and one["answer"]["text"] == "fallback"
    assert "aichat --model tiny" in one["prompt"]["text"]
    assert "prompt" not in summary["agents"][0] and "loops" not in summary            # summary: no texts
    assert summary["changes"] == []

    # in process with name rules: the loop's decisions are agents, round by round
    view = await _agents_in_process(wf, ["decide*"])
    by_task = {a["task"]: a for a in view["agents"]}
    assert sorted(by_task) == ["ask", "decide#1", "decide#2"]
    d1 = by_task["decide#1"]
    assert d1["by"] == "name" and d1["model"] == "fake-1" and d1["tokens"] == {"in": 11, "out": 4}
    assert d1["tool_calls"] == [{"name": "lookup", "arguments": {"q": "round"}}]
    assert d1["scope"] == [{"kind": "loop", "task": "agent", "iteration": 1}] and d1["used_by"] == ["tool#1"]
    ask = by_task["ask"]
    assert ask["model"] is None and ask["answer"]["text"] == "fallback" and ask["exit_code"] == 0
    assert "aichat --model tiny" in ask["prompt"]["text"]               # sh -c: the script is the longest argument
    loop = view["loops"][0]
    assert loop["loop"] == "agent" and [r_["iteration"] for r_ in loop["rounds"]] == [1, 2]
    round1 = {t["task"]: t for t in loop["rounds"][0]["tasks"]}
    assert round1["decide#1"]["agent"] and round1["tool#1"]["result"] == "fact 0" and not round1["tool#1"]["agent"]


@pytest.mark.api
async def test_tasks_added_while_running_are_changes_and_marked():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "agents-added", "tasks": [
            py("gate", "import time; time.sleep(3); result = 'open'")]})).workflow_id
        await asyncio.sleep(1)
        await c.add_tasks(wf, [py("summary_agent", "result = {'response': 'all done'}", ["gate"])], author="planner")
        status, _ = await finish(c, wf, 60)
        summary = await c._request("GET", f"/workflows/{wf}/agents", params={"summary": "true"})
    assert status == "completed"
    assert summary["count"] == 0 and summary["changes"] == [
        {"version": 1, "author": "planner", "time": summary["changes"][0]["time"], "tasks": ["summary_agent"]}]
    view = await _agents_in_process(wf, ["*_agent"])
    (agent,) = view["agents"]
    assert agent["task"] == "summary_agent" and agent["added"] == {"version": 1, "author": "planner"}
    assert agent["answer"]["text"] == "all done"


@pytest.mark.api
@pytest.mark.xfail(strict=True, reason="TODO.md, Engine: adding tasks fails once a loop has expanded round 2 "
                                        "(a round's indirect dependency on the previous round is refused)")
async def test_tasks_can_be_added_while_a_loop_runs_its_second_round():
    async with GleitzeitClient(API_URL) as c:
        wf = (await c.submit_workflow({"name": "loop-add", "tasks": [
            {"name": "work", "loop": {"start": {"n": 0}, "tasks": [
                py("step", "import time; time.sleep(1); result = 1"),
                py("next", "", ["step"], params={"inputs": {"state": "${previous}"},
                                                  "code": "result = {'n': inputs['state']['n'] + 1}"}),
             ], "until": "n >= 4", "max_iterations": 5}}]})).workflow_id
        await asyncio.sleep(3)                                          # round 2 has been expanded
        try:
            await c.add_tasks(wf, [py("extra", "result = 1")], author="test")
        finally:
            await finish(c, wf, 60)
