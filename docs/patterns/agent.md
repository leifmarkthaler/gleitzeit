# Agent loop: the model picks the next tool

In an agent loop a model decides, round by round, what to do next: call a
tool, or answer. The tool runs, its result goes back to the model, and the
next round begins - until the model answers or a round limit is reached. In
Gleitzeit every decision and every tool call is a task of the run, so the
history shows exactly what the agent did, with each input and result.

## In Python: gz.agent

```python
import gleitzeit as gz

@gz.task
def lookup(name):
    """A fact from the knowledge base, e.g. "mount everest height"."""
    ...

@gz.task
def calc(expression):
    """An arithmetic expression, e.g. "(2 + 3) * 4"."""
    ...

def decide(state):
    return gz.shell("claude", "-p",
                    "Answer the question with the tools in the state. Reply with one JSON object only: "
                    '{"tool": "<a tool name>" | "done", "input": "..."}.\n\n' f"State:\n{state}",
                    "--model", "haiku", "--tools", "", name="decide", timeout=180)

@gz.workflow
def research(question):
    return gz.agent(decide, tools=[lookup, calc], question=question, max_rounds=6)

state = research.run("How much higher is Everest than Mont Blanc? Doubled.").result
print(state["answer"])
```

| Argument | |
|---|---|
| `decide(state)` | adds the task that asks the model - an LLM call, or anything returning the reply |
| `tools` | task functions (or functions adding a task) that take the input; a tool's name and the first line of its docstring describe it to the model |
| `question` | goes into the state |
| `start` | more fields for the first state (a dict) |
| `max_rounds` | the round limit (default 10, at most 100) |
| `on_limit` | `complete` (default): the result is the last state, `done: false`; `fail`: the run fails |
| `name` | the loop task's name (default `agent`) |

**The state** - what `decide` gets each round, and the result at the end:

```json
{"question": "...",
 "tools": [{"name": "lookup", "description": "A fact from the knowledge base, ..."}, ...],
 "steps": [{"tool": "lookup", "input": "mount everest height", "result": "8849 m"}, ...],
 "done": true,
 "answer": "8086"}
```

**The reply** must contain one JSON object `{"tool": ..., "input": ...}`
- as text (text around it is fine) or inside a model task's result: a shell
command's `stdout`, Ollama's `response`, a chat `message.content`; `"done"` as
tool means
the input is the answer. A reply without such an object, or with an unknown
tool, is not an error: it becomes a step with a message as its result
(`unknown tool 'search' - the tools are: lookup, calc`), and the model sees it
in the next round. A tool that fails becomes a step with the result
`the tool failed`; the agent goes on, and the run ends
`completed_with_failures` - recorded, not hidden.

The tools not chosen in a round are skipped, so a finished agent run is
`completed_with_skips`.

## Native tool calling (recommended for local models)

Models trained for tool calling (qwen3.5, llama3.1+, mistral, ...) can return
a structured tool call instead of text. Give the decide task the tools - with
Ollama, `gz.ollama(..., tools=[...])` sends them to the chat API, described by
`gz.tool_specs` (name, docstring, the first parameter):

```python
def decide(state):
    return gz.ollama("Answer the question in the state. Use the tools for every fact and every "
                     "calculation - never your own knowledge. When you know the answer, reply with "
                     f"it in one sentence.\n\nState:\n{state}",
                     "qwen3.5:4b", tools=[lookup, calc], think=False, name="decide")

answer = gz.agent(decide, tools=[lookup, calc], question="...", max_rounds=8)
```

The reply is then `message.tool_calls` - gz.agent runs the first call (the
model sees it and asks again for the others) - or `message.content`, which is
the answer. With `qwen3.5:4b` and the question above, this answered 5 of 5
times correctly (look up both heights, calculate, answer); writing the action
as JSON text (`format="json"`) answered 1 of 5 correctly - the model guessed a
height or doubled twice. In YAML: an `ollama/chat` task with `tools:` -
[examples/agentic/local/10_agent_loop.yaml](../../examples/agentic/local/10_agent_loop.yaml).

## What it builds

`gz.agent` builds a [loop](loop.md) whose body routes to the chosen tool
([branching](branching.md)) - nothing it does is hidden in the engine. Round
`n` consists of:

| Task | |
|---|---|
| `decide#n` | your model call, given the state |
| `action#n` | the reply parsed into `{tool, input}` (or `invalid` with the reason) |
| `use_<tool>#n` | per tool, a validation: only the chosen tool's passes |
| `<tool>#n` | the chosen tool, with the action's input; the others are skipped |
| `observe#n` | adds `{tool, input, result}` to the steps - the next round's state |

The loop ends when `observe` reports `done`. The same graph written out in
YAML: [examples/agentic/10_agent_loop.yaml](../../examples/agentic/10_agent_loop.yaml);
in Python: [10_agent_loop.py](../../examples/agentic/10_agent_loop.py).

## Tips

- Put the whole state into the prompt: it carries the tools and what has
  happened so far - the model needs nothing else.
- With a model that supports tool calling, use it (above). Otherwise ask for
  the JSON object and nothing else; a model that adds text around it still
  works, but one that answers in prose loses a round. With Ollama,
  `format="json"` on the decide task makes the reply valid JSON.
- Small local models use tools less reliably: in a trial a 4B model looked up
  one fact, guessed the other and doubled twice. The run records exactly
  that - check the steps, not only the answer.
- Keep `max_rounds` small; each round is at least one model call.
- An agent is one task of a workflow like any other: run several in a
  [map](map.md), put one after a [planner](planner.md), or wait for a person
  before acting on its answer ([signals](../features/signals.md)).
