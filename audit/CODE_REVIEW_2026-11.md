# Gleitzeit 0.0.7: Deep Code Review (2026-11-26)

This is a read-only review covering four areas: core execution, handlers/security, API/client/UI, and CLI/ops/tests.
Line numbers refer to commit `24dd8482a`. I re-read the most important claims (marked ✔) myself against the code.

---

## 0. Headline

The architecture is sound: stateless workers, Redis Streams, consumer groups, and sharded keys with hash tags.
In practice, three areas need work before it can be called "reliable":

1. **Delivery and recovery don't actually work.** Messages that get stuck are claimed but never reprocessed. A single failed attempt fails the workflow before any retry can run. Several paths can hang a workflow forever.
2. **Security is effectively turned off.** The auth middleware never runs, any caller gets a user, the default JWT secret can be used to forge tokens, and Python sandboxing quietly falls back to running on the host. Anyone who can reach port 8000 or 8004 can execute code on that machine.
3. **Packaging and ops are fragile.** A non-editable install is missing packages, `stop` kills unrelated processes, and Ctrl+C on `serve` leaves workers running.

---

## 1. Core execution path

**Pipeline:**
1. `workflow:load` → LoaderV2, which assigns task UUIDs and writes `workflow:data` and `workflow:state`.
2. → `workflow:submitted` → DependencyWorker, which writes the graph and counters and emits root tasks to `task:ready`.
3. → TaskExecutionWorker → `task:completed` / `task:failed`.
4. DependencyWorker resolves dependents. RetryWorker writes timer metadata, then TimerWorker sends the task back to `task:ready`.

No state transition uses MULTI or Lua; each one is a sequence of separate commands.

### Critical
| # | Issue | Where |
|---|---|---|
| C1 ✔ | XCLAIM uses `JUSTID`, but workers only ever read `">"`. Claimed messages move to another pending list and are never processed, so workflows hang after a worker crash. `RECOVERY_SYSTEM.md` describes behaviour the code doesn't have. | `workers/pending_recovery.py:146-155`, `base.py:336` |
| C2 ✔ | DependencyWorker and RetryWorker each have their own consumer group on `task:failed`. DependencyWorker hard-fails the workflow while RetryWorker is still scheduling the retry, so retries can never save a workflow. | `runner.py:73`, `dependency_worker.py:398-477` |
| C3 ✔ | `bucket` is undefined, so `_schedule_retry` raises NameError on every retry. The message is not ACKed and ends up in the DLQ. | `retry_worker.py:284,291` |
| C4 ✔ | Child workflows are broken. The submission and monitor workers index `data[b'...']`, but they receive str keys. They return None, so nothing is ACKed. The loader also doesn't accept `workflow_ref`. | `workflow_submission_worker.py:50`, `workflow_monitor_worker.py:77` |

### High
- **H1:** `compute_workflow_status` reads a key nothing writes, so it returns `pending` and flips running workflows to pending. This also turns off reconciliation and zombie detection. (`dependency_worker.py:645-653, 758-779`)
- **H2 ✔:** SISMEMBER followed by a separate SADD lets a fan-in task be dispatched twice. Use SADD's return value instead. (`dependency_worker.py:578-590`)
- **H3:** Skipped, gated or blocked tasks hang their dependents. Skipped tasks never emit completion. Gated tasks are added to no set. Validation `fail` gets retried. Blocked tasks emit `TASK_CANCELLED`, and `TASK_BLOCKED` is never used. (`dependency_worker.py:553-570, 1211, 1253-1265`)
- **H4:** The timer Lua script DELs the metadata before the timer fires, so a crash while firing loses the timer. (`lua/get_and_delete_timer_if_expired.lua:30`)
- **H5:** A retry re-queues the raw task definition, so `${task.field}` params are left unresolved. (`timer_worker.py:340-361`)
- **H6:** The signal worker reads 100 messages and ACKs only the one that matched. The rest are stranded, and their registry entry gets deleted. (`signal_worker.py:202-235`)

### Medium
- Submission is not idempotent. A redelivered submission re-emits the root tasks and resets the counters. If no ID was supplied, the loader creates a duplicate workflow.
- Cancel writes the legacy `workflow:status` key. Every cancelled task re-broadcasts a cancel for the whole workflow, giving O(N²) messages. (`dependency_worker.py:1340,1393`)
- RetryWorker sends permanent failures as `task:completed` with `status=failed`, and DependencyWorker counts them as completions. (`retry_worker.py:325`)
- Counters drift: there is no dedup on failure, `by_status:running` grows without bound, and completion can be emitted twice.
- Per-task `retry` config is ignored, because the retry service reads only `retry:config:*` keys.
- The worker sets no timeout (`wait_for`) around `handler.execute()`. (`task_execution_worker.py:342`)
- The retry-budget Lua script uses two keys with no hash tag. I expect a CROSSSLOT error on a real Redis Cluster, but haven't tested it.
- TimerWorker hard-codes `range(16)` shards.

### Low
- `base.py:722` DELCONSUMER derives the wrong group name.
- Each batch waits for its slowest task (`base.py:390`).
- When a handler raises, a retry is scheduled twice.
- `base_cluster.py` is dead code.

---

## 2. Handlers and sandboxing

**Dependency results:** results reach a task as `params['inputs'][dep_task_id]`, and `${task.field}` substitution applies to every param.
- `dependencies[...]` (used in the `easy/` docstrings) does not exist.
- The README's `{{ inputs.x }}` is never rendered; there is no Jinja.
- `${env.X}` is not supported, and unresolved refs are passed through silently.

### Critical
- **S1 ✔: Container sandboxing never takes effect.**
  - The worker-level `handler_configs` are merged shallowly and replace `execution_mode` (`orchestrator/component_orchestrator.py:205-209`).
  - The handler reads `container_config`, which nothing populates (`python.py:246`).
  - If Docker is missing, the handler logs a warning and falls back to host execution (`python.py:249-251`).
- **S2: Pool processes are reused across tasks and tenants.** User code can patch `__main__.execute_code` and see the code and inputs of later tasks. (`core/subprocess_pool.py:66-171, 453`)

### High
- Pool and subprocess children inherit the worker's full environment, including Redis credentials and API keys. (`subprocess_pool.py:203`, `python.py:386`)
- **SSRF ✔:** `HttpHandler` ignores its config completely: `allowed_hosts`, `timeout` and `default_headers` are never read. It follows redirects, lets a task disable `verify_ssl`, and has no size cap on response bodies.
- `${}` substitution is applied to `code`, so upstream strings (for example an HTTP response) are spliced into Python source. (`dependency_worker.py:1030-1044`)
- The file handler's path checks are weak:
  - only a literal `..` is rejected,
  - absolute paths are allowed,
  - the prefix check uses `startswith`,
  - the extension of a symlink is checked, not its target,
  - the YAML `base_directories` setting is ignored.
  (`core/file_operations.py:91-137`)
- The container has minimal hardening: bridge network, no `cap_drop`/read-only/non-root/`pids_limit`, and RW volumes. A new Docker client is created for every task and leaks, and a blocking `reload()` runs on the event loop.

### Medium
- Three of the five file methods are broken: `list` awaits a sync method, and `exists`/`metadata` call methods that don't exist.
- `json.dumps(...)` output is embedded as a Python literal, so any `true`/`false`/`null` in the inputs raises NameError. (`python.py:370,456`)
- A pool error without a `success` key is reported as COMPLETED. (`python.py:320`)
- The pool timeout is hard-coded to 300 s. stderr is never drained, so a chatty task hangs. `TaskTimeoutError` is constructed with the wrong arguments. (`python.py:286`)
- `shutdown()` deadlocks on a re-entrant `asyncio.Lock`. (`subprocess_pool.py:415,358`)
- Ollama references an undefined `task` (NameError) on connection errors. (`ollama.py:298`)
- The circuit breakers count `Exception`, so caller errors trip the breaker for everyone.
- `json.dumps(r) if r else "{}"` turns `0`/`False`/`[]`/`""` into `{}`, and bytes results raise. (`task_execution_worker.py:485,497`)
- The vLLM `api_key` is stored in plaintext in `handler:registry:*`. Resolved params are logged at INFO.
- The vLLM docs describe config keys the orchestrator never reads.

### Low
- Validation fails open: an expression error evaluates to False.
- Easy `.input()` gives every variable the same dependency result.
- The HTTP `create_result` drops IDs, and the rate-limit semaphore dict grows without bound.
- About 60 lines of try/except/metrics code are copied across five handlers.
- `core/parameter_resolver.py` is dead code.

---

## 3. API, client, UI

### Critical
- **A1 ✔: Security setup never runs.** `@app.on_event("startup")` is ignored when `lifespan=` is set (Starlette 0.48), so rate limiting, auditing, IP whitelisting, the YAML auth settings and CORS are never installed. (`api/main.py:140,157`)
- **A2: Authentication can be bypassed.**
  - A request with no credentials is auto-logged in.
  - Any `X-API-Key` is given the SERVICE role.
  - `/auth/token` accepts any username without a password.
  - The JWT secret defaults to `dev-secret-key-change-in-production`.
  - No endpoint checks ownership.
  Combined with `python/v1` and the `0.0.0.0` bind, this is unauthenticated remote code execution. (`api/auth/dependencies.py:212-251`, `jwt_manager.py:25`)
- **A3:** `POST /workers/stop` needs no auth. With `worker_name=""` it stops **every Docker container on the host**. It also makes blocking `subprocess`/`psutil` calls inside an async handler. (`routes/workers.py:116-239`) `/system/workers/*` is also unauthenticated.
- **A4:** `/system/sessions` returns raw session IDs without auth, so sessions can be hijacked. (`system.py:609`)
- **A5:** The UI has no auth and no CSRF protection, and it proxies with the hard-coded `dev-key-12345`. Any website the operator visits can submit code. (`ui/api/app.py:81,705`)

### High
- **✔** `DELETE /workflows/{id}` deletes the shard-wide `workflow:completed/failed/cancelled` streams for every workflow on that shard. (`workflows.py:706-715`)
- Stored XSS: error messages are inserted with `innerHTML` without escaping. (`ui/templates/workflows/detail.html:450-454`)
- The SDK retries 4xx responses and non-idempotent POSTs, which can execute a workflow twice. If every attempt gets 429, it returns `None` silently. (`client/mixins/retry.py:99-118`)
- Easy `.input()` gives the wrong data (see section 2).

### Medium
- `from ..main import CONFIG` doesn't exist, so `/system/config` and `/auth/rate-limit` always return 500.
- A client-supplied `workflow_id` can overwrite an existing workflow. (`workflows.py:280-326`)
- Glob injection: `task_id="*"` is passed into `scan_iter` patterns. (`tasks.py:49,291`)
- Unbounded scans: `/workflows/list`, `/tasks/list` and `/system/metrics` all scan every key, which makes a cheap DoS.
- Every anonymous request creates a new session, and the pool can lose slots and then deadlock.
- The WebSocket endpoint needs no auth. Broadcasting iterates a set that can change mid-loop, and one slow client stalls all the others.
- Easy `.retry()`/`.timeout()` are written into `params`, where the loader ignores them.

### Contract drift
| Caller | Problem |
|---|---|
| `client.list_workflows()` | Reads `workflow_ids`, but the server returns `workflows`, so it **always returns `[]`**. |
| `get_configuration()`, `get_rate_limit_status()` | The server always returns 500. |
| `docs/getting-started.md` | Puts the code under `"config"`; the loader reads `params`. |
| QUICK_START, `examples/client_example.py` | Call `*_sync` methods that exist only in the dead `client_old.py`. |
| `examples/10_vllm_llm.py` | Uses the wrong return types and a method that doesn't exist. |
| `TaskStatus.result` | Always None, because the server returns it nested under `state.result`. |

---

## 4. CLI, process management, config, packaging, tests

### High
- **✔ The wheel is missing packages.** There is no `__init__.py` in `cli/`, `ui/`, `api/auth/` or `api/pools/`. A non-editable install has no CLI, and the API/UI crash.
- `stop` / `serve --restart` kill any process whose command line contains "python" and "gleitzeit". This includes anything started from this repo folder and the caller itself. They also kill whatever is listening on ports 8000/8004. (`stop_command.py:215,276`, `serve_unified.py:337-350`)
- Ctrl+C on `serve` schedules `stop_all()` and then calls `sys.exit()` right away. Children are started with `start_new_session=True`, and only the direct child is signalled, so workers are orphaned. (`serve_unified.py:357-363`, `async_process_manager.py:158,218`)
- `stop` without `--all` is undone by the supervisor's monitor loop, which restarts the workers. Its retry counter resets every time.

### Medium
- `stop_all` empties the process list before collecting the services to unregister, so Redis service entries are never removed.
- There are two config loaders. `ConfigurationManager` reads `gleitzeit.yaml`; `ConfigLoader` reads `config/instance_config.yaml` and is used by the UI and TaskExecutionWorker.
- The UI worker sets `API_URL`, but the app reads `GLEITZEIT_API_URL`.
- The API receives only part of the config, so the `auth`/`security` sections are ignored.
- `serve` ignores several flags: `--no-orchestrator`, `--instance-*`, the Redis URL in the native check, and `--ui-host` on Docker.
- `pyproject.toml` and `setup.py` disagree on Python version, entrypoints, package data and dependencies.
  - The template glob misses 9 of 14 templates.
  - `MANIFEST.in` doesn't include `ui/`.
- The Makefile points at a `./docker-compose.yml` that doesn't exist.

### Dead code (safe-delete candidates)
- `cli/serve.py`, `serve_v2.py`, `serve_v3.py`, `serve_native_simple.py`
- `serve_docker.fallback_to_native_serve`
- the `stop-legacy` command
- `core/process_orchestrator.py`, `service_manager.py`, `worker_manager.py`, `redis_health_monitor.py`, `parameter_resolver.py`
- `workers/base_cluster.py`
- `client/client_old.py`, `client_original.py`
- unused imports at `cli/main.py:35-38`

Undecided: `cli/monitor_commands.py` and `replay_commands.py` (both unreachable — wire up or delete).

### Repo hygiene
- **✔** `test_100k/` puts 100,000 YAML files (391 MB) under version control.
- 156 `.pyc` files and 16 `.ipynb_checkpoints` are tracked.
- `testapi/` and `testlogging/` are tracked scratch folders.
- There are three identical copies of the config.

### Tests
- **Inventory:** about 330 tests in 36 files, with no markers, so unit tests and live-service tests run together.
- **Broken:** 3 files import `task_execution_worker_v4`, which doesn't exist. `test_unsupported_types.py` contains no asserts. `test_shard_distribution.py` tests its own copy of the algorithm.
- **No coverage:** CLI, serve, process managers, config loaders, API routes, auth, UI.
- **Run result (live API):** 231 passed, 58 failed, 5 errors. The 3 broken files and the stress and stop-command tests were excluded. Details in section 6.

---

## 6. Live verification (2026-11-26, `serve --force-native --api-host 127.0.0.1 --ui-host 127.0.0.1`)

**What works:** the quick start ran end to end (submit, execute, complete, fetch result) in about 2.4 s. The client and WebSocket tests pass.

**Confirmed live:**
- **`serve` starts two complete copies of the system.** The native supervisor starts its own 10 workers plus the API and UI, *and* launches `gleitzeit orchestrator start`. That process starts 13 more workers, including a second API and UI bound to `*:8000`/`*:8004`, ignoring `--api-host`/`--ui-host`. `gleitzeit ps` showed 36 registered services. The orchestrator also ignores SIGTERM: it stops its children but stays alive.
- **Retries never happen.** I submitted a task with `retry: {max_attempts: 3}` that fails on its first attempt. The workflow was `failed` within 1 s, the dependent task was `blocked`, and the task ran exactly once. The retry worker logs `permanently failed: skip (non_retryable_error)`, because any Python exception (`TASK_EXECUTION_FAILED`) is classified as non-retryable. This comes on top of C2 and C3.
- **Python tasks can't call functions they define themselves.** `def f(n): ... f(n-1)` or any helper function fails with `name 'f' is not defined`. This is the `exec()` with separate globals and locals dicts mistake (`handlers/python.py`, pool/subprocess path). Found by `test_real_handler_execution`.
- Task names in the task list are replaced by UUIDs; the user's `id` (`flaky`, `after`) is lost.
- The process manager logs all child stderr as ERROR, so normal uvicorn startup lines appear as errors.

**Test failures by cause:**
| Cause | Tests | Kind |
|---|---|---|
| `reconciliation_sharding` mocks are sync where the code is async | 22 | stale tests |
| `RetryWorker(worker_id=...)` signature changed | 9 | stale tests |
| `TaskExecutionWorker` built without `event_store` in tests (signal registry) | 6 | stale tests |
| Container tests patch a symbol that no longer exists in `handlers/python` | 5 | stale tests |
| Loader tests: `code` key, `signal/wait_any`, invalid-method detection | 4 | **code or contract drift** |
| `test_pending_recovery` expects workers to read with cursor `0`; the code only reads `>` | 3 | **real bug (C1)** |
| `/system/config` and `/auth/rate-limit` return 500 (missing `CONFIG`) | 2 | **real bug** |
| Ollama connection error raises `NameError: task` | 1 | **real bug** |
| Python handler with user-defined functions | 1 | **real bug** |
| `workflow/execute_async` not registered; error-code mismatch; recovery levels | 4 | to triage |
| `test_replay_functionality` (5 errors) | 5 | to triage |
| `test_unsupported_types` (script, no asserts) | 1 | not a test |

---

## 5. Recommended roadmap

**Phase 0: Hygiene (½ day)**
- Untrack `__pycache__`, `.ipynb_checkpoints`, `test_100k/`, `testapi/` and `testlogging/`.
- Delete the dead modules listed above.
- Add the missing `__init__.py` files.
- Drop `setup.py`.
- Add pytest markers (`unit`, `redis`, `api`, `docker`).
- Delete or fix the 3 broken test files.

**Phase 1: Safe by default (1–2 days)**
- Move auth setup into `lifespan`.
- Turn `auto_login` off by default, require a JWT secret, and validate API keys.
- Bind to `127.0.0.1` by default.
- Require admin for `/workers/*` and `/system/*`.
- Add UI auth and CSRF protection, and escape `innerHTML`.
- Make Python execution fail closed when container mode is requested; deep-merge handler configs; map `execution.container`; give children a minimal environment.
- Enforce `allowed_hosts` in HTTP.
- Fix file path containment.

**Phase 2: Delivery correctness (the core work, about 1 week)**
- Use XAUTOCLAIM with re-dispatch and a max-delivery count before the DLQ.
- Give failure a single owner: DependencyWorker consumes only *permanent* failures from RetryWorker.
- Replace check-then-act sequences with per-workflow Lua scripts (`complete_task`, `fail_task`, `mark_ready_if_deps_met`).
- Propagate terminal states (skipped/blocked) through the graph, and use `TASK_BLOCKED`.
- Fix the NameErrors (`retry_worker` `bucket`, `ollama` `task`) and the child-workflow byte keys.
- Add a worker-level `wait_for` timeout.
- Store results correctly (falsy values, bytes).

**Phase 3: Ops and DX**
- Merge into a single config loader.
- Use process-group based stop, with no command-line substring matching.
- Fix graceful shutdown in `serve`.
- Fix client/API contract drift and update QUICK_START and the examples.
- Split up `dependency_worker.py`, `ui/api/app.py` and the duplicated handler code.

After each phase, an end-to-end smoke test (`serve` → quick start → retry → child workflow → cancel) would be the best single safety net.
