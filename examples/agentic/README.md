# Agentic patterns

Small, runnable workflows for common multi-agent patterns. Gleitzeit
orchestrates *between* agents - who runs when, in parallel or in turn, what
happens when one fails or hangs - and records every run; what happens inside
an agent (its own tool calls) is the agent's business: here the Claude Code
CLI (shell handler) and a local model via Ollama.

| File | Pattern | Built from | In Python |
|---|---|---|---|
| [01_fan_out.yaml](01_fan_out.yaml) | one agent per item, results in order | `map`, `join: all_done` | `gz.map` |
| [02_race.yaml](02_race.yaml) | ask several models, first answer wins, stop the rest | `map`, `first_succeeded`, `cancel_remaining` | `gz.first` |
| [03_vote_local.yaml](03_vote_local.yaml) | independent judgements, all counted, strict majority (local model) | `map`, `all_done`, a counting task | `gz.map` + a counting task (`local_models.py`) |
| [04_reflection_loop.yaml](04_reflection_loop.yaml) | critique and revise until approved, at most 3 times - the workflow decides "approved?", keeps or revises | `loop` with a routed body, `until` | `gz.loop` + `gz.when` |
| [05_router.yaml](05_router.yaml) | classify, run only the matching branch, merge | validation `on_failure: skip`, `any_succeeded` | `gz.when` |
| [06_human_approval.yaml](06_human_approval.yaml) | a person approves before it continues | `signal/wait`, `gleitzeit signal send` | `gz.approval` |
| [07_planner.yaml](07_planner.yaml) | an agent decides the subtasks, a worker agent per subtask, a summary | a plan task, `map` | `gz.map` - [07_planner.py](07_planner.py) |
| [08_answer_and_review.yaml](08_answer_and_review.yaml) | per question a draft, then critique and revise until approved - several steps and a loop per item | `map` with `tasks:`, a `loop` in the body | `gz.map(fn)` with `gz.loop` inside - [08_answer_and_review.py](08_answer_and_review.py) |
| [09_dynamic_planner.yaml](09_dynamic_planner.yaml) | the agent changes the graph itself; the run grows (the escape hatch) | `${workflow.id}`, `client.add_tasks` | - |
| [10_agent_loop.yaml](10_agent_loop.yaml) | each round the model picks a tool or answers; the tool runs as its own task; until it answers | `loop` with a routed body (validations, `any_succeeded`) | `gz.agent` - [10_agent_loop.py](10_agent_loop.py) |
| [11_audit_and_replay.py](11_audit_and_replay.py) | **audit and replay**: run, verify the history, change one prompt, replay - only that step runs again, the rest is reused - and compare both runs (local model) | history `verify=true`, `replay_workflow(workflow=...)`, lineage | it is Python |
| [12_debate.py](12_debate.py) | **debate**: two agents argue opposite sides, rebut each other round by round (in parallel), a judge returns a structured verdict (local model) | `gz.loop` with two parallel tasks per round, `format` + `extract="json"` (the verdict checked on the server) | it is Python |
| [13_supervisor.py](13_supervisor.py) | **supervisor**: an agent delegates to specialist agents (researcher, risk analyst, cost estimator), round by round, until it can recommend (local model) | `gz.agent` whose tools are agents, native tool calling | it is Python |
| [14_rag_simple.py](14_rag_simple.py) | **RAG in a few lines**: embed the passages and the question, take the nearest, answer with citations - the short version of 14 (local models) | `gz.embed`, two Python tasks | it is Python |
| [14_rag.py](14_rag.py) | **auditable hybrid RAG**: an `index` run embeds Gleitzeit's docs in parallel batches and records the run, the embedding model's digest and a hash per passage; an `ask` run searches (hybrid: meaning and words), quotes evidence per passage in parallel, **checks every quote against its passage** (no model), answers with citations, **checks the citations** (no model) and the grounding (a model) - three separate signals; each answer traceable to the exact text, index and model version (local models) | `gz.embed`, `gz.map` over batches and passages, a checking task, `format` + `extract="json"` | it is Python |
| [15_image_classification.py](15_image_classification.py) | **image classification**: download photos, a vision model labels each one (JSON, checked on the server), a table of the labels; the photos and tables are files of the run, shown in the UI with which model call read them (local model) | `gz.map` with `gz.http(save_as=)` and `gz.ollama(images=)`, `extract: json`, `output_dir` | it is Python |
| [16_literature_search.py](16_literature_search.py) | **literature search**: an agent searches OpenAlex, PubMed, arXiv and Crossref - each search a task of the run; what they returned is merged into numbered candidates (duplicates by DOI or title), the model picks among them by id - an id that is no candidate is rejected, so it cannot add a publication - and each pick is verified in OpenAlex with its full abstract; `found.md` / `found.json` (any model: local, Claude CLI, Gemini) | `gz.agent` with `@gz.task` tools, a deterministic candidates step, `gz.validate_json`, `gz.map` with `gz.http(save_as=)` | it is Python |
| [claude_code_review.py](claude_code_review.py) | a code review: one Claude Code session per file, in parallel, allowed only to read; then a summary | `map` over files, `shell` (`claude -p --tools Read,Grep,Glob`) | it is Python |

The Python column names the function that builds the same pattern
([PYTHON_API.md](../../docs/PYTHON_API.md)); 01-10 are YAML, 11-16 (and 14_rag_simple) and the
Claude Code review are Python.

## With Gemma 4 (Google AI Studio)

`local_models.py --model openai:gemma-4-31b-it` runs the patterns with Gemma 4
through the [OpenAI-compatible handler](../../docs/handlers/openai.md), once a
`gemini` endpoint is configured:

```bash
umask 077; printf '%s' 'YOUR-KEY' > ~/.gleitzeit/gemini_api_key    # once
python examples/agentic/local_models.py --model openai:gemma-4-31b-it agent reflection
```

The worker reads the key; it never appears in tasks or the run history.

## With a local model

Every example has a twin for a local Ollama model (`qwen3.5:4b`) in
[local/](local/) - same file names, Ollama instead of the Claude CLI
(`03_vote_local.yaml` is local already):

```bash
gleitzeit submit --show-result examples/agentic/local/04_reflection_loop.yaml
```

And [local_models.py](local_models.py) has all the patterns as Python
workflows against an Ollama model - no API key, nothing leaves the machine:

```bash
python examples/agentic/local_models.py                      # all patterns
python examples/agentic/local_models.py agent reflection     # some
python examples/agentic/local_models.py --model <model>      # another model
```

Small models follow instructions less reliably, so the reflection loops decide
"approved?" in the workflow (a task reads the critique, `gz.when` keeps or
revises the text) instead of asking the model to return the text unchanged -
since 0.3.2 the Claude examples (04, 08) do the same - and the agent uses the model's native tool calling (`tools`). With
`qwen3.5:4b` every pattern runs in seconds, and the agent answered 5 of 5
times correctly - against 1 of 5 when it wrote its actions as JSON text, where
it guessed facts instead of looking them up.

## Run them

Prerequisites: `gleitzeit serve` running; the Claude Code CLI installed and
logged in (`claude` works in your shell) - the examples use Haiku and
`--tools ""` (text only, no file access); for 03 Ollama with the model named
in the file.

```bash
gleitzeit submit --show-result examples/agentic/01_fan_out.yaml
gleitzeit submit --show-result --timeout 600 examples/agentic/04_reflection_loop.yaml

# 06: submit, then approve when it is waiting
gleitzeit submit examples/agentic/06_human_approval.yaml
gleitzeit workflow status <run id>        # status: waiting
gleitzeit signal send <run id> approve-post --payload '{"approved": true, "note": "ok"}'
```

11-14 are Python and use a local model - Ollama with `qwen3.5:4b` (`--model`
for another); 14 also an embedding model (`ollama pull nomic-embed-text`) and
builds its index first:

```bash
python examples/agentic/11_audit_and_replay.py
python examples/agentic/12_debate.py "Is cron enough for a small team's nightly jobs?"
python examples/agentic/13_supervisor.py
python examples/agentic/14_rag.py index && python examples/agentic/14_rag.py ask "How are failed tasks retried?"
```

Every run is in the UI (`gleitzeit serve` prints the address): tasks, results,
and for 04, 08 and 09 the **History** section - each loop iteration and the
tasks the dynamic planner added, with author and time, verified.

## What we learned writing them

- **Agents hang.** In one test run a Claude call never returned; the task's
  `timeout` stopped it and the automatic retry succeeded. Give agent tasks a
  `timeout` (and `retry` where it makes sense).
- **Check exact answers, not substrings.** `"APPROVED" in critique.stdout`
  also matches "Not APPROVED". Ask for an exact answer and compare it:
  `critique.stdout.strip().upper() == "APPROVED"`.
- **Let the workflow decide, not the model.** "If approved, return the text
  unchanged" asks the model to copy a text exactly - it may still change it.
  A task reads the verdict and the workflow keeps or revises (04, 08).
- **Say what the input is.** "Combine into one paragraph:" followed by texts
  once got an answer about something else; naming the texts and the expected
  answer ("Text 1: ...", "Answer with the paragraph only") fixed it.
- **`inputs` holds the results of a task's dependencies** - a key you set
  yourself in `inputs` is kept (`inputs: {plan: "${plan.stdout}"}`).
- **Plan + map, or add tasks?** A planner is usually a plan task and a map
  (07): fully declared, validated at submit; subtasks of different kinds get a
  routed map body. Adding tasks at run time (09) is for when the agent must
  change the graph itself - see docs/patterns/planner.md.

See also: [map](../../docs/patterns/map.md), [loops](../../docs/patterns/loop.md),
[join rules](../../docs/patterns/join_rules.md),
[branching](../../docs/patterns/branching.md),
[signals](../../docs/features/signals.md),
[adding tasks and the run's history](../../docs/features/run_history.md).
All examples: [../README.md](../README.md).
