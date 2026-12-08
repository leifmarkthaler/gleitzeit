# Agents in a run

The run page has an **Agents** tab when a run has agents (or was changed while
it ran): every model call and agent program of the run, what it was asked and
what it answered, agent loops round by round, and the tasks added while the
run ran. It is derived from what the run recorded - nothing extra is stored,
nothing about how runs run changes.

## What counts as an agent

```yaml
# gleitzeit.yaml - these are the defaults; a key given replaces its default
agents:
  methods: [ollama/generate, ollama/chat, openai/chat, vllm/chat, vllm/completions, kev/decide, kev/permute]
  programs: [claude, codex, gemini, llm, aichat, aider, goose, opencode, cursor-agent, ollama]
  names: []          # glob patterns over task names, e.g. ["agent*", "*-reviewer"]
```

- **Model tasks** - their method in `methods` (an embedding is not an agent).
- **Agent programs** - a shell task running one of `programs`, also through
  `sh -c "claude -p ..."`.
- **Named tasks** - any task whose name matches `names`: for what the rules
  cannot know (a Python task calling a model, an HTTP call to an agent
  service).
- A map's or a loop's collector is not an agent - its items and rounds are.

## What is shown

Per agent: how it was found, the model (a model task's `model`; for a
program its `--model` / `-m`; for Kev the checkpoint that answered), status,
duration, tokens where the provider reports them (Ollama, OpenAI-compatible,
Kev), the prompt (for Kev: the text it read, then each question with its
options; the answer is the choices with their probabilities) - or the conversation
(`messages`), system prompt, the tools offered - the tool calls the model asked
for, the answer (the same view as a result: text / tree, copy, open), stderr
and the exit code of a program, where it sits (a map's item, a loop's round),
which tasks used its answer, and whether it was added while the run ran (by
whom).

**Agent loops** - an agent inside a loop (`gz.agent`,
examples/yaml/agent_loop.yaml) - are shown round by round: the
decision (its tool calls, or the answer), then each task of the round with
its result; routing checks as "route taken / not taken", tools not chosen as
skipped.

**Changed while running** - tasks added to the running run (by an agent or a
person, `POST /workflows/{id}/tasks` with an `author`): version, author,
time, the tasks.

The prompt is the task's input as the handler received it (references filled
in), reconstructed as for the task page; prompts and answers longer than
20,000 characters are cut here - the task page has them whole.

## The Agents page

**Agents** in the navigation lists the agent calls of the newest runs - the
same rules: agent, run, how it was found (`ollama/chat`, `shell: claude`),
model, status, duration, tokens, when it started; a line above sums them up
(calls, failed, tokens, the models used). Search by agent, run, model or id;
status chips; test runs hidden unless asked. A row opens the agent in place -
the same view as on the run's Agents tab.

Archived runs keep what is needed to find their agents (method, program,
model per task); runs archived before 0.3.3 only by type - their model tasks
are found, their agent programs not.

## API

```bash
curl -H "X-API-Key: $(gleitzeit token)" http://localhost:8000/workflows/<run id>/agents
curl -H "X-API-Key: $(gleitzeit token)" "http://localhost:8000/workflows/<run id>/agents?summary=true"   # counts, no texts
curl -H "X-API-Key: $(gleitzeit token)" "http://localhost:8000/tasks/list?agents=true"                    # the agents of the newest runs
curl -H "X-API-Key: $(gleitzeit token)" http://localhost:8000/tasks/<task id>/agent                        # one agent
```

Live and archived runs alike. Every execution in full, the files an agent saw
and wrote, and a tamper-evident record of what was executed are a design
draft: [docs/design/audit.md](../design/audit.md).
