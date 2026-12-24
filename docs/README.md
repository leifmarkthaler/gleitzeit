# Documentation

Every page of the Gleitzeit documentation, by topic. New here? Start with
[getting-started.md](getting-started.md).

## Start

- [getting-started.md](getting-started.md) - install, `gleitzeit serve`, the token, a first workflow in YAML and in Python
- [../README.md](../README.md) - what Gleitzeit is, in one page
- [guarantees.md](guarantees.md) - what is recorded and checkable, and what is not guaranteed
- [../examples/](../examples/README.md) - runnable examples in Python; the workflow files and agent patterns in [examples/yaml/](../examples/yaml/README.md)

## Writing workflows

- [workflows.md](workflows.md) - the workflow definition: every field, `${task.field}` references, statuses, validation

## Patterns

- [patterns/join_rules.md](patterns/join_rules.md) - when a task may run: quorums, races, tolerated failures, `optional`
- [patterns/map.md](patterns/map.md) - one task, or a chain of tasks, per item of a list; nesting
- [patterns/loop.md](patterns/loop.md) - repeat steps until a condition holds, at most N times
- [patterns/branching.md](patterns/branching.md) - run only the matching branch: `gz.when`, validation `on_failure`, the gate
- [patterns/agent.md](patterns/agent.md) - an agent loop: the model picks a tool each round until it answers (`gz.agent`)
- [patterns/planner.md](patterns/planner.md) - an agent decides the subtasks: plan + map, routing per subtask, adding tasks at run time
- [patterns/model_decision.md](patterns/model_decision.md) - a structured decision from a model as ordinary tasks: readers, completion rule, validation, the offline check (`gz.model_decision`)

## Python

- [PYTHON_API.md](PYTHON_API.md) - workflows in Python: `@gz.task`, `gz.map`, `gz.loop`, combinators, agents, run results, auditing a run
- [CLIENT_GUIDE.md](CLIENT_GUIDE.md) - `GleitzeitClient`: every method, live events

## Running Gleitzeit

- [cli.md](cli.md) - every `gleitzeit` command
- [api.md](api.md) - the HTTP API routes
- [authentication.md](authentication.md) - the API token
- [configuration.md](configuration.md) - `gleitzeit.yaml` keys and environment variables
- [deployment.md](deployment.md) - Docker, several machines, scaling workers

## Features

- [features/signals.md](features/signals.md) - wait for and send signals; approvals
- [features/timers.md](features/timers.md) - wait for a duration or a point in time
- [features/pause.md](features/pause.md) - pause a run (no new task starts) and resume it
- [features/logs.md](features/logs.md) - where log lines, events and process logs go; retention; Loki
- [features/monitoring.md](features/monitoring.md) - the Redis monitor: health, queues, conditions in the logs, /metrics
- [features/retries.md](features/retries.md) - retries of transient errors
- [features/run_history.md](features/run_history.md) - a run's versioned graph; adding tasks to a running workflow
- [features/replay.md](features/replay.md) - resume, replay, attempts, lineage
- [features/evidence.md](features/evidence.md) - the evidence seal: a finished run's records sealed, anchored, verifiable
- [features/export.md](features/export.md) - a run as W3C PROV or a Workflow Run RO-Crate: profiles (metadata / redacted / full), formats, formal validation
- [features/diff.md](features/diff.md) - comparing two runs task by task: what differs, why, where it started
- [features/files.md](features/files.md) - the files a run's tasks produce: an output folder per task, stored by content, the Files tab
- [features/archive.md](features/archive.md) - finished runs in an object store
- [features/reports.md](features/reports.md) - a run's result (`result:`) and its report
- [features/events.md](features/events.md) - workflow and task events, the timeline
- [features/recovery.md](features/recovery.md) - what happens when a worker or machine dies
- [features/circuit_breaker.md](features/circuit_breaker.md) - stop calling an LLM server that is down
- [features/agents.md](features/agents.md) - the Agents view: which tasks are agents, their models and tokens; the `agents:` settings

## Handlers

- [handlers/python.md](handlers/python.md) - `type: python`: Python code
- [handlers/shell.md](handlers/shell.md) - `type: shell`: command-line programs (e.g. the Claude Code CLI)
- [handlers/http.md](handlers/http.md) - `type: http`: HTTP requests
- [handlers/ollama.md](handlers/ollama.md) - `type: ollama`: local LLMs
- [handlers/openai.md](handlers/openai.md) - `type: openai`: any OpenAI-compatible service (Gemini / Gemma 4, OpenAI, vLLM, ...), named endpoints
- [handlers/vllm.md](handlers/vllm.md) - `type: vllm`: models served by vLLM
- [handlers/validation.md](handlers/validation.md) - `type: validation`: checks, skip, assert, gate
- [handlers/json.md](handlers/json.md) - `type: json`: JSON tools - repairing almost-valid JSON, checking JSON against a schema
- [handlers/academic.md](handlers/academic.md) - `type: openalex`, `arxiv`, `crossref`: scholarly sources in one record format; `type: academic`: one search across them and PubMed (merged, a failing source recorded), publications looked up and checked (DOI first, then the title)
- [handlers/kev.md](handlers/kev.md) - `type: kev`: Kev, a decision model - typed questions about a text, answers with calibrated probabilities; its own server, a concurrency limit, Kev tasks as agents
- [handlers/pubmed.md](handlers/pubmed.md) - `type: pubmed`: PubMed and PMC - search, summaries, abstracts, open-access full texts as files of the run; NCBI's rate limit, an optional API key

## Internals

- [ARCHITECTURE_OVERVIEW.md](ARCHITECTURE_OVERVIEW.md) - how it works inside: processes, streams, the life of a run
- [decisions/control-flow.md](decisions/control-flow.md) - design record: join rules, the versioned run graph, map, loops
- [decisions/reports.md](decisions/reports.md) - design record: run reports (built in 0.3.3)
- [decisions/diff.md](decisions/diff.md) - design record: comparing two runs (built in 0.5.4)
- [decisions/replay.md](decisions/replay.md) - design record: replay from a version, reuse decided by input (built in 0.5.4)
- [decisions/evidence.md](decisions/evidence.md) - design record: the evidence seal (built in 0.5.5)
- [vocabulary.md](vocabulary.md) - the `gz:` terms of the PROV exports (`https://w3id.org/gleitzeit/ns#`)
- [decisions/export.md](decisions/export.md) - design record: a run as W3C PROV and RO-Crate, profiles, validation (built in 0.5.5)
- [../CHANGELOG.md](../CHANGELOG.md) - what changed in each release
