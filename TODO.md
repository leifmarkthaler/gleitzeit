# To do

Open work, roughly in order. Done items move to CHANGELOG.md.

## Tests

- **Crash recovery end to end** - against a running `gleitzeit serve`, kill
  the right worker at the right moment and check the run still completes
  correctly (each task's attempts recorded):
  - `SIGKILL` a task execution worker while it runs a task: the supervisor
    restarts it, the task runs again, the run completes.
  - `SIGKILL` the DependencyWorker while it handles a completion: the message
    is redelivered, the run completes, no map is expanded twice.
  - The once-guards (expand / loop step / collect) are released when that
    work fails - a crash in between must not leave a map or loop waiting.
  - Redis stalls or restarts (e.g. `DEBUG SLEEP`): workers ride through the
    timeouts and the run completes. (Seen for real: with Redis swapped out,
    reads timed out for minutes and submits failed.)
- **Several machines for real** - so far tested as two nodes on one host
  sharing a Redis (`GLEITZEIT_NODE_ID`), not on two machines.
- **Update the UI tests** - the web UI's tests have not kept up with the
  recent changes (run history, map / loop instances, worker ids with the
  machine, new task types such as `openai`).
- **Starlette's test client warns** (with the newest dependencies, 0.3.2's
  release check): "Using `httpx` with `starlette.testclient` is deprecated;
  install `httpx2` instead" - from tests that use FastAPI's `TestClient`.
  Only a warning for now; move the test dependencies (or the tests) before
  Starlette makes it an error.
- **Update the old API and logging tests** (testapi/, testlogging/ - kept
  locally, not published, not collected by pytest). The API tests log in with
  sessions (`/auth/session/create`, `X-Session-ID`) that no longer exist - the
  API uses the token (`X-API-Key`); 47 of 75 fail for that reason, a few test
  removed endpoints. Update the login, drop what tests removed endpoints, then
  move both into tests/.

## Engine

- **Adding tasks to a run whose loop has expanded round 2 fails.** The whole
  graph is validated with the added tasks, and a loop round's tasks refer to
  the previous round (`tool#2` uses `${next#1}`) through a dependency that is
  only indirect (via `decide#2`) - the check of added tasks wants it direct
  and refuses: "Task tool#2: uses ${next#1} but does not depend on 'next#1'".
  An agent loop (examples/agentic/10_agent_loop.yaml) cannot be extended from
  outside from round 2 on. Found by tests/test_agents.py (2026-12-06); the
  check should accept what the loop expansion itself produces.
- **Transient errors inside Python tasks are not retried.** An exception in a
  Python task counts as a code error (`TASK_EXECUTION_FAILED`, never retried) -
  also an API's "overloaded" (503) or rate limit (429) when a task calls an
  API itself. (LLM calls should go through a handler - ollama, openai - whose
  errors carry their HTTP status and are retried.) Design how a task marks an
  error as transient (an exception type or attribute, or ConnectionError /
  TimeoutError by default), so Gleitzeit retries it - visibly, as attempts.
- Fold the vLLM handler into the OpenAI-compatible one (a `vllm` endpoint).
- Automatic scaling of worker processes (discussed, not built; `count` in
  gleitzeit.yaml is fixed).
- Per-completion reads that grow with the run's size (outcome sets).
- **One source of events.** A run's events come from the event store
  (`task:started`) and are also made from the tasks' state (`task_started`) -
  the same moments twice; a failure is recorded twice (the executing worker,
  then the retry worker with its decision). The new workflow page shows the
  event store's events and merges the two failure rows.

## Configuration and docs

- **Route tasks by type** - so a worker can take only some task types
  (`enabled_task_types`): today every task execution worker reads the same
  queue, and a limited one fails the tasks it has no handler for (it warns at
  start; docs/configuration.md says not to use it).

## Features

- **Users, groups and namespaces** - for applications, agents and people.
  Today there is one API token: whoever has it sees and does everything. To
  come: identities (a person, an application, an agent - each with its own
  token or login), groups, and namespaces - an application's runs, results,
  archive and blobs kept apart from another's; permissions per namespace
  (submit, read, replay, cancel, delete, add tasks, see file contents). The
  identity is recorded where it acts: who submitted a run, who added tasks
  (the commit's author - today free text), who replayed, retried, signalled
  or approved (human approval). Agents get their own identity and limits, so
  an agent can be allowed to add tasks to its runs but not to others'. The UI
  shows and filters by namespace and user. Touches the API auth, the run
  index (per namespace), the archive layout, the audit design
  (docs/design/audit.md - who did what) and labels (which today stand in for
  some of this).
- **Refine the Agents tab so it generalises to agent work at large**
  (docs/features/agents.md, core/agents.py). Today it is derived from rules
  that fit the patterns we have: model methods, a list of agent programs, name
  patterns, loops as rounds. To revisit: a way for a workflow to say what is an
  agent and which tasks are its tools (instead of guessing from names and
  programs); agents that are services (HTTP), Python tasks calling models, or
  sub-workflows; multi-agent patterns (debate, supervisor, handoffs) shown as
  who talked to whom, not only as a list; token counts and models from agent
  CLIs (claude --output-format json, ...); costs; grouping beyond loops (a
  map of agents, a planner and what it planned). Builds on the audit design
  below.
- **What a run did - executions, files, agents** (draft:
  docs/design/audit.md). Every attempt's execution record (shell first: the
  command as executed, cwd, env names, exit code, full output - also of
  retried attempts), a tamper-evident evidence chain beside the graph's,
  file records (inputs and outputs, content-addressed, contents opt-in,
  to S3 with the archive), images for models, and the Files / Agents tabs
  on top. Important for agent audits - not scheduled yet.
- **Agent tools with several arguments.** `gz.agent` tools take one input
  (the function's first parameter; `gz.tool_specs` describes only that one).
  A tool call with several arguments (`search(query, limit)`) should pass them
  all: specs from the whole signature, the call's arguments as keyword
  arguments to the task.
- **Several tool calls per round.** A model may ask for several tools at once
  (e.g. both lookups); the agent runs the first and the model asks again.
  Running them all in one round would save rounds.
- **Browsing the archive** - since 0.4.0 the System page's Storage tab shows
  the archive (folder or S3: endpoint, bucket, reachable, runs, blobs and
  sizes, retention, backup). Still to come: browsing the archived runs from
  there (by date, label, status) and the archive's own clean-up runs.
- **A consensus join** - "wait until N tasks gave the same answer" (today a
  join rule sees only how tasks ended; consensus is computed in a task after
  `all_done`).
- **Keep refused workflow definitions to refine agentic workflow creation.**
  Agents write workflows; the ones refused by validation show what the
  generator gets wrong. Since 0.3.3 a refused run keeps its submitted
  definition (up to 256 KB) and its report shows it with the reason. Still
  to come: an option to keep them (retention separate from other runs, a
  larger limit), listing and filtering them (`gleitzeit workflow list
  --refused`, by author / agent / model), exporting them as a data set
  (definition, validation errors, and the corrected version when the agent
  tried again - linked), so prompts and generators can be refined.
- The optional per-workflow report template (docs/design/reports.md,
  section 5) - when a real report needs more than the built-in one.
