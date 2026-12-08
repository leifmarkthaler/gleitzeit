# To do

Open work, roughly in order. Done items move to CHANGELOG.md.

## Tests

- **Intermittent end-to-end failures under parallel load** - in about one
  of three full runs (`-n 8`) one timing-sensitive end-to-end test fails, a
  different one each time (test_resume_retries_a_failed_item_and_collects,
  test_first_succeeded_with_cancel_remaining_stops_the_others,
  test_a_slow_task_does_not_hold_up_others), each passing alone; seen
  2026-12-08 also against the server before that day's changes. Find which
  waits are too tight.

- **CI on GitHub (0.5.1)** - a GitHub Actions workflow on every push and
  pull request: Redis as a service, build the wheel and install it into a
  fresh environment (newest dependencies - not the checkout, so a broken
  fresh install shows), `gleitzeit serve` in the background, the suite
  (`-n 8`); tests needing Docker, Ollama, Claude or S3 skip themselves.
  Python 3.11 and 3.12. Then make "CI passes" a required check on the
  release branch (now only protected against force pushes and deletion).
  0.6.0 is the first Beta (decided 2026-12-07): `Development Status :: 4 -
  Beta` in pyproject.toml with that release.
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

- **Completion and retry races (found auditing recovery, 2026-12-08)** - the
  same family as the lost completion fixed in 0.5.1:
  - DependencyWorker: a completion is marked counted (SADD tasks:completed)
    before its dependents are released, in separate steps; a crash or an
    exception in between and the redelivered message is skipped as a
    duplicate - the dependents never start, the run fails as a zombie. The
    same between claiming a dependent (SADD tasks:running) and sending it to
    task:ready.
  - A retry ignores a completion that arrived late: the RetryWorker does not
    check whether the task completed meanwhile and sets it back to pending -
    a completed task runs again.
  - A duplicate completion overwrites the stored result (last writer wins)
    after dependents may have used the first - write only if not completed.
  - retry_count is read, then written: a redelivered failure can use up an
    extra attempt.
  - signal/send and broadcast go out before the status is written: after a
    crash a signal can be sent twice.
  Fix with atomic writes (Lua / MULTI) and "only if not completed"; test with
  the SIGKILL tests above.

- **HTTP tasks: a User-Agent of their own** - the HTTP handler (and the
  scholarly handlers) send aiohttp's default `Python/3.x aiohttp/...`; the
  medRxiv/bioRxiv API answered it with "Request limit exceeded" (HTTP 200,
  empty result) while the same request from curl went through. Send
  `gleitzeit/<version>` by default, configurable (`handlers.http.config.
  user_agent`), a task's own `headers` still winning. Found 2026-12-08
  fetching the CRAFT-MD preprint.

- **Log storage grows without bound under load** - every log line is two
  Redis keys (the entry + its metadata, 35 h TTL; errors 30 days) plus a
  place in index sorted sets that are never trimmed (their TTL is renewed
  on every write). After a day of benchmarks: ~970,000 keys, mostly log
  lines; with swap it filled a 16 GB laptop's disk (2026-12-08, cleaned by
  hand: 680,000 keys). Options: one Redis stream per level with MAXLEN /
  MINID (trimmed by time), index trimming, a size cap in the config, an
  INFO level that logs less per task.

- **A map body item by item (depth first)** - the steps after a body's first
  one are appended to the run's queue behind all first steps (one stream per
  shard, first in first out): with 208 items every item's second step waits
  for the 208th first step - results arrive only at the end. Release an
  item's next step ahead of later first steps (a priority within the run).
  Found: TrialGPT benchmark, map of model call -> repair -> record.
- **`.run()` / `wait_for_workflow` survive a server restart** - a script
  waiting for a run died with `Cannot connect to host localhost:8000` while
  the server restarted; the run went on. Retry the connection while waiting.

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

- **`gleitzeit workflow cancel <run>`** - the client and the API cancel a
  run, the CLI cannot (found cancelling a benchmark that would have filled
  the disk).

- **Pause a workflow** - `gleitzeit workflow pause <run>` / `resume`, the
  client, the API and a button in the UI: no new task of the run starts
  (tasks running finish, or are stopped with `--now`); resume releases what
  is ready. The status `paused` exists in the engine (counted as active) but
  nothing sets it. To decide: does a pause stop the run's timers and signal
  waits; is it a commit in the run's history (who paused, when, why); a
  replay of a paused run.

- **Users and user groups (0.6.0)** - today one API token for everyone, so
  `author` on added tasks and `sender` on signals are names the caller
  gives (docs/guarantees.md, "Who someone is"). With users, the API knows
  who made each call: submitting, adding tasks, signals, approvals, replays
  and cancels are recorded with a checked identity, in the run history and
  the report. To decide in the design:
  - users and their tokens: created how (CLI, UI), stored where (Redis,
    hashed), revoked how; the current token as the first admin;
  - groups and what they allow: e.g. admin / run / view - who may submit,
    approve (a signal only some groups may send), cancel, replay, see runs,
    results and files; per run or per label?
  - the UI: log in as a user, see what the group allows;
  - workers and the CLI on other machines: their own users or a service
    identity;
  - an external login later (OIDC / LDAP) without changing the model;
  - the identity in the hash chain: a commit's `author` becomes checked.

- **A model's review of a run (the agentic report)** - optional, on top of
  the report's deterministic checks (built on 0.4.2): a model reads the
  report - its checks, per step status, attempts, errors, durations,
  shortened results - and writes a review: a summary, problems (step, kind,
  evidence) and suggestions, as checked JSON (json/validate). A run of its
  own, linked to the reviewed one (`review_of`) - the original stays as it
  is, the review is recorded and auditable. On demand (`POST
  /workflows/{id}/review`, `client.review_workflow(id, model=...)`, a button
  in the UI; also for archived runs) and optionally in the definition
  (`review: {model: ..., when: always | failed | problems}`); a "Review" tab
  on the run. No default model - the review sends the run's data to the
  model (a remote one: it leaves the machine - clinical data), so it is named
  explicitly; the docs say so.
  **Extended: an agentic inspector** (asked for 2026-12-08) - for runs with
  many loop rounds and agent steps, where reading the report is not enough:
  an agent whose tools read the run (the history round by round, a task's
  input and result, the files, the attempts) and that judges the *content*,
  not only the mechanics - e.g. repeated or circular rounds, questions asked
  again, an answer that contradicts an earlier step, a decision without
  evidence in the inputs, a loop that never converges. Its findings point
  to steps (task, round, evidence) and are checked JSON; deterministic
  pre-checks first (repeats, round counts) so the model judges what code
  cannot. Found: PedTriageBench conversations (a verifier asking a new
  question every round; a simulated parent changing a fact).
  **Open question: a handler or a workflow?**
  - *As a handler* (`type: inspect`, `inspect/run`): one step in any
    workflow, reads the run's data inside the worker (no API token in a
    task), one place for the deterministic pre-checks - but the agent loop
    inside one step is not visible round by round, and the handler needs
    read access to other runs (a privilege a handler does not have today).
  - *As a workflow of ordinary tasks* (`gz.agent` with tools that read the
    run through the API): each round of the inspector is itself recorded and
    replayable - the inspector is auditable like what it inspects - and needs
    nothing new in the engine; but the tools need the API (a token the worker
    holds, never in a task's params), and it costs a run per inspection.
  - Possibly both: the workflow as the inspector, a handler only for the
    read access (`run/history`, `run/task` as methods), which other agents
    could use too.
- **Chaining workflows** - one run's result as the next run's input, without
  files in between (the playground: step 1's procedures -> step 2's phrases,
  today via output/*.json by hand). To think through: a workflow step that
  runs another workflow (`gz.run(step1, ...)` / `type: workflow` - the child
  run linked to its parent, its result the step's result), or a chain
  `step1 >> step2` submitted as one; lineage both ways in the report and the
  UI (parent / child runs); replay of a chain from any link, reusing the
  earlier runs' results; failure, cancel and labels across the chain; the
  child as its own run (its own report, Agents tab) or inline.
- **Replay after a decision** - a replay runs validation tasks (`gz.when`,
  routers) again - they decide which branch runs and which is skipped - and so
  everything after them, even when they decide as before: a replay of example
  16 with only its report changed asked the model to pick again. Reuse what
  follows a validation when it decides the same way (its result compared with
  the original's), run it only when the decision changed.
- **Composite tools for agents** (`@gz.tool`) - a tool that is a small
  workflow: `gz.http(...)` with retry and rate limit, then a normalizing step -
  one tool for the agent, several recorded tasks for Gleitzeit (each retried
  on its own, replayable, with files). Today a tool is one function - one
  task. Came up with example 16 (its search tools use urllib inside one task);
  also the way to a reusable tool library (authoring draft).
- **Budgets for agents and runs** - besides `max_rounds`: a token budget
  (model tasks report their usage - prompt and completion tokens) and a cost
  budget (a price per model in the endpoint's config), per `gz.agent` and per
  run; when it is reached the agent stops like at `max_rounds` (`on_limit`),
  recorded in the history and the report. Also visible in the UI: tokens per
  run and per agent (the Agents tab counts them already).
- **Export a run - with its files** - a run as one package to keep, send
  or open elsewhere: the definition, the history (versions, causes, hashes),
  each task's input, result and attempts, the report, and the files of the
  run (by name, with their SHA-256 - written out as files, e.g.
  `<task>/<name>`). `gleitzeit export <run> [-o folder|zip]`, `GET
  /workflows/{id}/export`, a button in the UI; also for archived runs. The
  package verifiable on its own (hashes, as `history?verify=true`) and
  importable as a read-only run on another Gleitzeit. Also covers "the
  findings on my disk" without a copy step in the workflow
  (`gleitzeit export <run> --files 'summary/*'`). To decide: zip or folder,
  results as JSON files or one manifest, files of a replay's reused tasks
  included or referenced.
- **Workflows that are easy to write** (draft: docs/design/authoring.md) -
  model calls as prompt functions with `returns="json"` (no glue tasks, no
  `name=` everywhere, one line to switch the model), conditions as lambdas
  checked at build time, loops that carry a plain value. Step 2 of the
  playground would shrink from 70 to about 35 lines - below the CrewAI
  version. If it is not easy to write, people will not use it.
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
