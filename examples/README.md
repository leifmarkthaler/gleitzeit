# Examples

Runnable examples - Python here, workflow files for `gleitzeit submit` in
[yaml/](yaml/README.md). Start Gleitzeit first (`gleitzeit serve`), then run
them from the repository root:

```bash
python examples/python_workflows.py
```

Every run is in the web UI (http://localhost:8004; the token: `gleitzeit
token`) - its tasks, results, history, files and model calls.

The model examples name what they need: a local model with
[Ollama](https://ollama.com) (`ollama pull qwen3.5:4b`), the Claude Code CLI
(`claude` logged in - Haiku, text only: `--tools ""`), or an OpenAI-compatible
endpoint in gleitzeit.yaml ([openai](../docs/handlers/openai.md)).

## First steps

| Example | Shows | Needs |
|---|---|---|
| [python_workflows.py](python_workflows.py) | Workflows as Python functions (`@gz.task`, `@gz.workflow`): sequential, parallel, built in a loop, shell tasks, a failure, the same workflow as YAML | - |
| [client.py](client.py) | The client, for workflows as data: submit, each task's result, the report, the history verified, a replay that reuses what did not change | - |

## Models

| Example | Shows | Needs |
|---|---|---|
| [ollama_task.py](ollama_task.py) | A local model as a task (the model: `$OLLAMA_MODEL`, else qwen3.5:4b, else the first installed) | Ollama |
| [vllm_task.py](vllm_task.py) | A vLLM server: its models, a question, a follow-up that builds on the answer | vLLM on port 8001, `$VLLM_MODEL` |
| [local_models.py](local_models.py) | All ten agent patterns of [yaml/](yaml/README.md) as Python workflows - fan-out, race, vote, reflection, router, approval, planner, a loop per item, the dynamic planner, an agent with tools; `--model openai:<model>` for an OpenAI-compatible endpoint (e.g. Gemma 4) | Ollama |
| [model_decision.py](model_decision.py) | `gz.model_decision`: two actors in one decision moment, each with its own prompt and permitted choices, then the offline check of the recorded decisions; `--model openai:<alias>/<model>` for an OpenAI-compatible endpoint | Ollama, or an OpenAI-compatible endpoint |

## Agents

| Example | Shows | Needs |
|---|---|---|
| [planner.py](planner.py) | An agent plans the subtasks, a worker agent per subtask, a summary (`gz.map`) | Claude Code CLI |
| [answer_and_review.py](answer_and_review.py) | Per question a draft, then critique and revise until approved - several steps and a loop per item; the workflow decides "approved" | Claude Code CLI |
| [agent_loop.py](agent_loop.py) | `gz.agent`: each round the model picks a tool or answers; every round and tool call a task of the run | Claude Code CLI |
| [debate.py](debate.py) | Two agents argue opposite sides round by round (in parallel), a judge returns a verdict as checked JSON | Ollama |
| [supervisor.py](supervisor.py) | An agent delegates to specialist agents - its tools are agents - until it can recommend | Ollama |
| [claude_code_review.py](claude_code_review.py) | One Claude Code session per file, in parallel, allowed only to read; then a summary | Claude Code CLI |

## Audit and replay

| Example | Shows | Needs |
|---|---|---|
| [audit_and_replay.py](audit_and_replay.py) | Run, verify the history, change one prompt, replay - only that step runs again, the rest is reused - and compare both runs | Ollama |

## Retrieval and research

| Example | Shows | Needs |
|---|---|---|
| [rag_simple.py](rag_simple.py) | RAG in a few lines: embed passages and the question, take the nearest, answer with citations | Ollama + `nomic-embed-text` |
| [rag.py](rag.py) | Auditable hybrid RAG: an index run (embedding model digest, a hash per passage), an ask run that quotes evidence per passage in parallel, checks every quote and every citation (no model) and the grounding (a model) | Ollama + `nomic-embed-text`; `rag.py index` first |
| [literature_search.py](literature_search.py) | A literature search agent: it searches OpenAlex, PubMed, arXiv and Crossref, picks among the candidates by id (it cannot add one), each pick verified - DOI first, then the title | any model (`--model ollama:/claude-cli:/openai:...`), internet |
| [image_classification.py](image_classification.py) | Photos downloaded as files of the run, a vision model labels each one (a JSON schema), a table of the labels | Ollama with a vision model, internet |

## Running and watching

| Example | Shows | Needs |
|---|---|---|
| [websocket_progress.py](websocket_progress.py) | Live progress over the WebSocket: a callback per finished task and at the end, while the program goes on | - |
| [batch_submission.py](batch_submission.py) | Many runs at once (`submit_workflows_batch`), then each one's result | - |
| [timer_task.py](timer_task.py) | A pause between two steps (a timer task) | - |

```bash
python examples/debate.py "Is cron enough for a small team's nightly jobs?"
python examples/rag.py index && python examples/rag.py ask "How are failed tasks retried?"
python examples/literature_search.py "provenance of LLM agent runs" -n 8 --model claude-cli:haiku
python examples/local_models.py agent reflection
```

## What we learned writing them

- **Agents hang.** In one test run a Claude call never returned; the task's
  `timeout` stopped it and the automatic retry succeeded. Give agent tasks a
  `timeout` (and `retry` where it makes sense).
- **Check exact answers, not substrings.** `"APPROVED" in critique` also
  matches "Not APPROVED"; `"bug" in category` also "not a bug". Ask for an
  exact answer and compare it.
- **Let the workflow decide, not the model.** "If approved, return the text
  unchanged" asks the model to copy a text exactly - it may still change it,
  a small model answers "APPROVED" instead. A task reads the verdict and the
  workflow keeps or revises.
- **Small models need less freedom.** With `qwen3.5:4b` the agent answered 5
  of 5 times correctly with native tool calling (`tools=[...]`), 1 of 5 when
  it wrote its actions as JSON text - it guessed facts instead of looking
  them up.
- **Let the model choose among what exists.** The literature search hands the
  model numbered candidates and accepts only their ids - an invented
  reference is impossible, not just caught later.
- **Say what the input is.** "Combine into one paragraph:" followed by texts
  once got an answer about something else; naming the texts and the expected
  answer ("Text 1: ...", "Answer with the paragraph only") fixed it.

See also: [Python API](../docs/PYTHON_API.md), [patterns](../docs/README.md#patterns),
[files](../docs/features/files.md), [replay](../docs/features/replay.md).
