# Changelog

## Unreleased

- The Zenodo DOI badge in the README and both DOIs in CITATION.cff.

## 0.6.0 (2026-12-25)

Structured model decisions as ordinary workflow tasks, their offline check,
and replays that can require reuse; fixes to timers, concurrency slots,
replay input comparison, cancellation during a retry delay, finishing large
runs, resuming finished runs and task starts during a pause. Built on 0.5.9.

- **Changed: the licence is Apache-2.0 from 0.6.0.** Releases up to 0.5.9
  remain available under the MIT licence they were published with.
- **Added: the licence text of the bundled htmx.** The web UI ships htmx 1.9.10,
  which is under the BSD 2-Clause licence; its licence text is now included
  (`src/gleitzeit/ui/static/vendor/htmx-1.9.10.LICENSE.txt`, README "Third-party
  software").
- **Added: `CITATION.cff`**, citation metadata for the software (Citation File
  Format 1.2.0), at the top of the repository and in the sdist.
- **Changed: the README** opens with the project's positioning and an
  architecture figure (`docs/images/gleitzeit-architecture.svg`); its sections
  are reordered, structured decisions have a section of their own, and a
  Citation section points to `CITATION.cff`.
- **Added: `gz.model_decision`.** A structured decision from a model as five
  ordinary tasks of the caller's graph (request, model call, reading,
  validation, decision): no nested workflow and no wait of its own, usable
  inside `gz.map` and `gz.loop`. A decision given an explicit name keeps the
  same step names when other decisions are added and in restored and replayed
  graphs; automatic names depend on graph order
  (docs/patterns/model_decision.md).
- **Added: one model selector**, `ollama:<model>` or
  `openai:<alias>/<model>`. The alias is resolved on the worker, with no
  compulsory model listing; an unknown alias fails before any request.
- **Added: `gleitzeit.decisions.parse_selector` and `preflight`.** A
  selector's identity, and the request a decision would send, with its
  settings and schema checked, without submitting anything. Settings are
  checked per provider by name and type, never translated or dropped
  silently; a schema form that cannot be sent without loss is refused, never
  weakened. A refusal costs no provider request.
- **Added: two readers, `strict-v1` and `compat-v0`.** Both readings are
  recorded for every decision; the governing one is chosen before execution.
  The reader receives the decoded visible answer exactly as the provider
  delivered it, and the record hashes its UTF-8 bytes; a derived text is a
  separate, labelled view. Separate reasoning fields are not part of the
  answer.
- **Added: the completion rule.** A refusal, a length stop, a content filter,
  an answer reported not done or a stream without its end rejects the
  decision at stage `completion`, under either reader: no proposal, no
  repair, no repeated inference. A completion fact the provider did not
  report stays unknown and does not reject.
- **Added: a versioned decision contract.** Decisions recorded before it keep
  their status and proposal, stay verifiable offline under their own rules
  and can be played back with no provider request. A new model call under an
  earlier decision definition is refused before the request, at submission
  and at replay; rebuild the graph with `gz.model_decision` for a new answer.
- **Added: the offline check of decisions** (`gleitzeit.decisions`). It
  recomputes each decision from the run's own records, compares by JSON
  type, makes no model request and reports `verified`, `inconsistent`,
  `incomplete`, `missing` or `reused` per decision, with the record format it
  applied, the same for a live run and for an archived run read back. A
  record that contradicts itself fails for a named reason. Reuse is
  classified per step: only a reused model answer makes a decision `reused`,
  and its record names the source run and task.
- **Added: completion evidence from the model handlers.** A decision's model
  call through Ollama or an OpenAI-compatible endpoint records the requested
  and the reported model, the settings as sent (an unset value is omitted and
  recorded as such) and the completion facts the provider reported.
- **Added: `gleitzeit.limits`**, the run limits (graph versions, loop
  iterations, map items, tasks per run, nesting depth) as a fixed profile a
  caller can verify, with the variable that overrides those that can be
  overridden.
- **Added: `gleitzeit.client.find_token`**, the read-only lookup of the API
  token that the client and the CLI use. It returns `(token, source)` and
  creates nothing; it is the token module's only public function
  ([authentication](docs/authentication.md)).
- **Added: required reuse in a replay.** `POST
  /workflows/{id}/replay/protected` with `require_reuse` (client:
  `replay_workflow(..., require_reuse=[...])`) names tasks that must be reused
  from the original. A named task that cannot be reused is refused at the
  request; one that would run is refused before its handler is called, and
  the run fails. `GET /workflows/{id}/required-reuse` reports the outcome;
  `GET /system/features` lists `replay.require_reuse`. The requirement fails
  closed: inconsistent stored copies refuse every task of the run, and the
  lookup answers 409. Every dependency worker must have the feature from the
  request until the replay finishes (docs/features/replay.md).
- **Fixed: a map or loop step that became ready while its run was paused was
  never expanded**, and the run stalled after the resume. It is expanded
  during the pause now; its instances start after the resume.
- **Fixed: a pause right after a run was submitted could be refused.** The
  dependency worker sent a run's first tasks before it wrote the run's state,
  so a task could already run, or a signal wait, while the run read `loaded`,
  and a pause or added tasks were answered with 409. The state is now written
  first. During an upgrade, a run that a dependency worker of one version
  began to start and one of the other version took over can have its first
  tasks miscounted, in either direction: an earlier worker taking over from a
  newer one, or a newer one taking over from an earlier one (a task sent but
  counted as pending). Stop the dependency workers before upgrading them.
- **Fixed: task starts during a pause.** A worker now parks a dispatched
  task if pause wins while it loads inputs. Tasks already marked running
  may finish. Both pickup and start also check for a finished run, including
  cancellation after resume. Retry deliveries use the same checks. The
  worker sends the ready message once more without another Redis round trip.
  Upgrade all execution workers. Older workers can still start tasks after
  a pause.

  A missing run status, a failed lookup at pickup or an unknown start
  decision now leaves the delivery pending for recovery. The worker reports
  no handler failure to the RetryWorker. After five deliveries including
  the first, recovery attempts to dead-letter the entry and can acknowledge
  it even if that write fails, provided the worker still owns the entry.
  See [pausing a run](docs/features/pause.md) for request sizes, duplicate
  deliveries and the remaining gap between clearing parked tasks and marking
  a run cancelled.
- **Fixed: timers stopped firing after Redis lost its cached scripts.** A
  restart, a failover or `SCRIPT FLUSH` empties Redis's script cache, and
  every due timer then failed on every scan. The timer worker now sends the
  script again when its cached copy is gone.
- **Fixed: concurrency slots.** A task that can be cancelled starts only on
  a decision that actually arrived; a lost reply is resolved by reading the
  task's status, and a decision that cannot be read runs nothing. A cancel
  accepted before the task began to wait, or before an immediate grant,
  stands. The slot is given back on every exit, also when the task is
  cancelled while it waits.
- **Fixed: a task cancelled during its retry delay ran again.** The retry
  decision schedules nothing over a cancel, and a retry timer that falls due
  does not put a cancelled task back in the queue.
- **Changed (compatibility): replay compares a literal `$blob` mapping in
  full.** Only a genuine large-value reference (a `sha256:` digest under
  `$blob` with a `run` key) stands for its content by its digest. Any other
  mapping with a `$blob` key, and keys such as `$$blob`, is data and part of
  the input. These are the input-fingerprint rules 3
  (`gleitzeit-input-fingerprint/3`); 0.5.9 used rules 2. Ordinary inputs
  keep their fingerprints, so a replay of a run recorded with 0.5.9 reuses
  its steps as before. A recorded step whose input holds such a mapping or
  key now has another fingerprint: a replay does not reuse it, and required
  reuse refuses it. A new seal names the input-fingerprint rules it was made
  with; a seal without them, made by 0.5.9 or earlier, is checked under the
  earlier rules and verifies as it was made. One narrow limit for structured
  decisions recorded before this change is described in
  [evidence](docs/features/evidence.md).
- **Changed: finishing a large run no longer runs as one block on the
  dependency worker's event loop.** Its records and run report are made in
  parts that let the worker's other work run in between: after about 5 ms of
  work it yields at the next item, so one item that takes longer is not
  interrupted. At most one run is finished at a time per worker, and the
  records, the root and the checks report are computed in a worker thread.
  A finish cancelled meanwhile commits nothing. The run graph is cached per
  reader: a cold lookup used to read and parse the whole graph each time.
- **Fixed: checks and resumed runs.** A run's checks are stored only for the
  finish they were computed for. Resuming a finished run undoes its finish
  and publishes it running in one step; if the run's state is gone, nothing
  is written and nothing is dispatched. The archiver no longer lists a
  resumed run as finished from a stale read, and its checks backfill writes
  only for the finish it listed, and only while the run is final. A run's
  manifest and its deletion read the graph as stored.
- **Changed (compatibility): an Ollama stream that ends without its final
  frame fails its task**, instead of handing incomplete text to the next
  task. Complete streams are unchanged. `think` and `format` given as `None`
  are no longer sent.
- **Changed:** `openai/chat` also accepts its settings as one `options`
  mapping. The Redis monitor's and the Loki exporter's start messages are
  plain text.
- **Fixed: the packaged default configuration kept every log level 48 hours.**
  It now keeps them as documented: debug 6 hours, info 48 hours, warning
  7 days, error 30 days. This applies to an installation without its own
  `gleitzeit.yaml` and to setups written by `gleitzeit docker init` from now
  on; an existing configuration is not changed.
- **Tests:** the isolated stack and CI start `gleitzeit serve` with the same
  generated configuration, which adds one synthetic hosted endpoint on the
  loopback interface. The export tests wait for a finished run's seal before
  they compare two exports of it.
- **Documentation:** the Redis examples publish Redis on `127.0.0.1` only,
  and the getting-started and authentication pages say that
  `gleitzeit serve` listens on all network interfaces by default and how to
  keep it on one machine. The pattern page for `gz.model_decision` is in the
  documentation index; required reuse is in the Python API and CLI pages.
  The pages describe lost attempts as the reconciliation worker decides them,
  list `completed_with_warnings`, `queued` and `replay`, and the Docker pages
  name the setting that points the workers at an Ollama on the host: the
  global `handlers.ollama.config.base_url` they named had no effect, because
  the task execution worker's own `handler_configs` entry overrides it.

**Used by Planspiel:** Planspiel uses the public modules `gleitzeit.client`,
`gleitzeit.limits`, `gleitzeit.decisions` and `gleitzeit.builder`, and, from
0.6.0, `gleitzeit.client.find_token`. Apart from that added lookup, these
modules are unchanged since the development version Planspiel 0.5.5 was built
against. This release makes no claim of a joint test: that the two work
together is confirmed at Planspiel's release.

**Upgrading:** run every worker at 0.6.0. Stop the dependency workers before
upgrading them: a run that a dependency worker of one version began to start
and one of the other version took over can have its first tasks miscounted.
Older execution workers can still start tasks after a pause; a dependency
worker without required reuse must not start during a protected replay; an
older dependency or archive worker stores checks without binding them to a
finish. Verify seals made by 0.6.0 with 0.6.0. Version 0.5.9 is not a supported
verifier for them: it does not read the input rules a seal names and checks
every seal under the earlier rules, so a 0.6.0 seal whose inputs contain a
literal `$blob`-style mapping does not verify there.

**Known limitations:**

- Hosted providers were exercised against synthetic services only.
- Historical playback covers earlier decisions in the form `gz.model_decision`
  produced. A task's timeout, retry settings, name and description are outside
  the compared identity; `2` and `2.0` count as different, so such a change
  declines a replay.
- The offline check establishes consistency, not authenticity. It does not
  follow reuse into the source run, does not bind a mapped item to the task
  that produced it and does not cover text read outside `gz.model_decision`.
- Required reuse protects only the named tasks and does not check the state
  at the boundary. A consistent rewrite or removal of all three stored copies
  of a requirement cannot be detected. A dependency worker without the
  feature that starts during a protected replay is not supported. The CLI has
  no option for it yet.
- The limits a remote worker applies cannot be queried; `gleitzeit.limits`
  states the default profile and checks an environment against it.
- Finishing a large run still uses the dependency worker that schedules every
  other run. Its work now yields between parts, but other runs can still be
  delayed while it finishes; no bound on that delay is given. With 0.5.9 a run
  waiting meanwhile was failed as stalled; that has not been re-examined with
  these changes.
- Under a sustained backlog on one stream, a message on another stream can
  wait for many reads of the dependency worker (seconds were observed). The
  order in which the worker reads its streams is unchanged in this release,
  so a short task can start late beside a large run; the test suite's check
  that a slow task does not hold up others fails intermittently under load
  for this reason.
- Two tests have fixed time margins and failed once each in a full suite run
  on commit 255ed5514, which differs from this release in documentation only;
  the rest of that run passed. The margins are a test helper's 0.3 s start-up
  wait (a worker stopped after its timeout) and 0.5 s for a small run to start
  while a 961-task run is sealed on a single dependency worker. On identical
  code both passed in the full suite run before, and in repeats 20 of 20 and
  18 of 20 times respectively. No run failed or lost data, and the seal
  verified.
- Each worker's heartbeat measures its process's CPU use on the worker's
  event loop, which holds that worker's other work for about 0.1 s each time
  (every 30 s by default).
- `gleitzeit workflow archive` runs in the API process: archiving large runs
  keeps the API busy, and other CLI calls can time out meanwhile.
- Replaying a run to redo a few failed map items reruns every item of a map
  whose inputs come from file-reading tasks: those tasks are scheduled again,
  so completed items, including model calls, are repeated, with no warning.
- Cancelling a run drops its parked messages, then marks it cancelled; a
  worker can still park a task between the two (docs/features/pause.md).
- The known limitations listed under 0.5.9 remain open, except that a lost
  slot-grant reply no longer bypasses a shared capacity limit (see the
  concurrency-slot fix above). No release is named for them.

## 0.5.9 (2026-12-14)

A maintenance release on 0.5.8: only the fixes below. The lifecycle work that
was planned as 0.5.9 is not part of it.

- **Fixed: a long-running task lost its pending entry while it ran.**
  The own-pending drain (every 30 s) re-read the worker's whole pending list,
  which raised the delivery count of messages still running, and moved any
  entry with 5 deliveries to the dead letter queue and ACKed it - so a task
  running longer than about 2-2.5 minutes lost its pending entry while its
  handler went on. The drain now leaves running messages alone (no re-read, no
  dead letter, no ACK; their delivery count stays), tracked by stream and
  message id (one worker reads several shard streams); the others are listed
  page by page and re-read by id - each one only while the worker still owns
  it, checked and claimed in one atomic step (another worker may have taken
  it over since the listing; it is then left alone - not run again, not
  ACKed, not dead-lettered). A message really delivered 5 times while not
  running still goes to the dead letter queue.
- **Changed: a write is sent at most once.** The client retried every
  request on a timeout or 5xx, so a submit, replay or signal whose answer was
  late could act two or three times while the CLI reported failure (three
  duplicate replay runs were seen). Now submit, replay (of a run or a task),
  add tasks, signals, cancel, pause, resume and every other write (archive,
  task and run retry and cancel) are sent once: no retry, no wait-and-resend on 429, no redirect followed. If the
  outcome is unknown (no answer, connection lost after sending, a 5xx), the
  client raises `OutcomeUnknownError` with the check (`.run_id` of a submit,
  `.checks`); the CLI prints "outcome unknown", warns not to repeat the command
  before checking, prints the check (`gleitzeit workflow status <id>
  --api-url <url>`, or after a replay `gleitzeit workflow list` and the
  lineage) and exits 1. **Callers that relied on the client retrying writes
  get `OutcomeUnknownError` instead** - e.g. an experiment runner submitting
  through the client: check the run before submitting again. Batch submits
  keep each run's id on failure (status `outcome_unknown`). Reads retry as
  before - decided by what a request does, not its HTTP verb: an export and
  the batch lookups are reads although they are POSTs. A 409 for a taken run id stays a conflict.
- **Changed: reports, history verification and diffs wait as long as you say
  and are not retried.** They take minutes on runs of thousands of
  tasks, but the client gave up after 30 s and asked again - up to three
  times the server's work. `gleitzeit report`, `gleitzeit diff` and the new
  `gleitzeit history --verify` take `--timeout` (seconds, default 600; also `GLEITZEIT_REQUEST_TIMEOUT`); the
  client's `get_workflow_report`, `get_workflow_history(verify=True)`,
  `diff_runs` and `diff_task` take `timeout=`. None of them is retried.
- **Fixed: the Python builder ignored `GLEITZEIT_API_URL`.** `.run()`,
  `.submit()`, `run_file` and the run's later calls always reached
  `http://localhost:8000` unless `api_url=` was given - the wrong server could
  receive the workflow and the token. They follow the client's order now:
  `api_url=`, `GLEITZEIT_API_URL`, the default; the token as before
  (`api_key=`, `GLEITZEIT_API_TOKEN`, `auth.token`, the token file).
- **Fixed: a transient NCBI failure answered as 400 failed the task for good.**
  NCBI sometimes answers trouble of its own with 400 ("External
  viewer error: Empty Response"); the PubMed handler took it for a bad request
  and never retried it, so a record was lost from a map. Such a 400 (decided
  by the body; an empty body too) is tried again up to 3 times with backoff
  within the shared rate limit, then `PROVIDER_UNHEALTHY` ("NCBI answered
  400 with a failure of its own"), which the task's `retry` retries. An
  answer that is not JSON is also `PROVIDER_UNHEALTHY` with its real status
  (it said "status 502"). A bad query or id still fails at once.
- **Fixed: `gz.validate_json` took only a literal schema.** A schema
  produced by a task - loaded from a file - raised `DefinitionError`. A task's
  result is accepted now.
- **Changed: a builder task `timeout=` above 3600 s is a `DefinitionError`**
  naming the limit; on `signal/wait` it points to
  `gz.approval(signal, timeout=...)`, whose timeout is the wait's own (a long
  wait was easily put on the task's limit).
- **Documented: `gz.when`, `gz.first`, `gz.quorum` and `gz.all` add an
  internal `python` task** to collect their result, and how to branch
  without code (docs/PYTHON_API.md).
- **Fixed: the Docker compose file tagged the image `gleitzeit:0.5.4`.**
  It names the release's version now; a test fails when they differ. The
  Python handler's container image was pinned to `gleitzeit:0.5.0` in the
  packaged configuration (written by `gleitzeit docker init`) and to
  `gleitzeit:0.5.3` in the repository's: the pins are gone, the handler uses
  the image of its own version unless you set one.
- **Tests:** `scripts/test_stack.sh` runs the suite in a Docker stack of its
  own (its Redis, `gleitzeit serve` in the test container, an internal
  network) and checks first that every Redis URL the tests use reaches that
  stack's Redis - never a developer's. Each run writes a record. The
  RO-Crate checks validate offline there, from documents fetched when the
  test image is built; a validator error fails the test with its output.
  CI sets `REDIS_URL` to its own Redis service.

**Known limitations** (present in 0.5.8 and 0.5.9; not fixed until verified):

- a completion error caught after the task's status was written can
  leave the result uncounted.
- an interrupted unpause can let two workers run one task;
  an interrupted graph edit can land after the run was sealed; a once-only
  signal depends on the stream's last 1,000 entries; an interrupted pause can
  hide a live run from status scans; a partial per-run task set can let a run
  be sealed early.
- a lost slot-grant reply can bypass a shared capacity limit.
- a DependencyWorker more than 2 minutes behind can make reconciliation
  complete a run with a result not yet counted.
- Cancelling: a cancel racing a completion can overturn an accepted result,
  and cancellation is not decided together with the run's other outcomes.
- Submit and replay are not idempotent: after an unknown outcome a repeated
  command can create another run (0.5.9 no longer repeats it on its own).
- a worker stopped while it claims a task and sends it on leaves the task
  claimed and never sent; the run waits for good.
- a worker without the task's handler marks it failed and dies before
  acknowledging it; another worker then runs it and completes it, so the
  task counts as both failed and completed.
- pending recovery can take over a message from a worker that restarted
  and is running it, so the task runs twice.
- a DependencyWorker more than 10 minutes behind can fail a healthy run
  as a zombie, with no fault.
- a run can be sealed while an older attempt of a task is still
  running; when that attempt finishes, the seal no longer verifies.
- a worker that dies after recording an attempt as completed, before its
  result is accepted, leaves that attempt completed for good - the history
  shows two completed attempts for one result.
- a failed, ignored write that finishes an attempt keeps it "running",
  and the run is never sealed.
- a failed, ignored write that starts an attempt lets the run be sealed
  without that attempt in its history.
- an interrupted attempt that no later attempt closes keeps the run from
  ever being sealed.

## 0.5.8 (2026-12-11)

- **Fixed: a frozen process counted as running.** A worker stopped by a
  signal (`SIGSTOP`, a suspended job) still existed, so `serve` counted it as
  running; once its heartbeat entry expired it vanished from `gleitzeit ps`
  while it made no progress - nothing said why (found when a benchmark's
  workers sat stopped for over an hour). It shows as `frozen` now in `ps`,
  `worker list` and `GET /workers/` (also after its entry expired), and
  `serve` logs it. A stopped task process is named by its worker (`task
  frozen`). Reported only - not resumed or restarted.
- **Fixed: a frozen worker, resumed, ran on a task handed to another.** Its
  attempt had been declared lost and retried elsewhere; resumed, it ran it to
  the end next to the retry. It stops such an attempt now and reports nothing
  for it.
- **Fixed: `replay: always` on a map with a body did not reach its items.**
  The map ran again, but its items were checked by input and reused - items
  fetching live data among them. The items (and loops inside an item) run in
  every replay now.
- **Fixed: a replay of an archived run reused a map with gaps whole.** A map
  that completed with failed items (`join: all_done`) runs again in a replay
  so only the gaps run - but once the original was archived it was reused
  whole, `None` for its failed items.
- **Fixed: a replay reused a task after its handler defaults changed.** A
  task without its own `model` / `options` runs with `default_model` /
  `default_options` from gleitzeit.yaml (Python tasks: the mode and container
  image) - a replay reused it though running it again would have used another
  model. Each task records the defaults it ran with (`handler_defaults`); a
  replay reuses it only with the same ones - planned or checked by input.
  Runs recorded before 0.5.8 are not compared on this.
- **Fixed: a retried run could fail again at once.** A failure announced
  before `retry` (POST /workflows/{id}/retry) but handled after it was
  counted: the retried task was already pending again, and the run failed
  without it having run. Such a failure is stale now and not counted.
- **Fixed: maps expanding at the same time could exceed the run's task limit**
  (`GLEITZEIT_MAX_TASKS_PER_WORKFLOW`). Each passed the check before its commit
  and together they went over it; the limit is checked against the history
  each commit builds on now. Many expansions at once no longer fail as "busy"
  (more attempts, not in lockstep).
- **Fixed: finished runs stayed in the index of running runs** - `/metrics`
  counted them as running (`gleitzeit_runs{status="running"}`) and every
  reconciliation cycle checked them again.
- **Fixed: a failure message delivered twice could use up a retry.** Delivered
  again after its retry had started, it counted one attempt more; the retry
  worker remembers which failure scheduled a retry.
- **Fixed: processes a task left running outlived it.** A background process
  of a shell or Python task (`nohup x &`, a `Popen` not waited for) ran on
  unwatched after the task completed; one holding the task's output kept the
  task waiting until its timeout. They end with the task now (not one started
  with `setsid`).
- **Security: no passwords in logs or the handler registry.** A Redis URL with
  a password was logged at INFO; an endpoint's `api_key` was kept in Redis
  (`handler:registry:*`) in the clear. Both are masked now.
- **Fixed: `GLEITZEIT_ALLOWED_PATHS` compared text prefixes** - `/data` allowed
  `/data-x` and `/database`. It allows the directory and what is inside it.
- **Fixed: a map expansion taken over from a slow worker ran every item
  twice.** A worker busy with a large expansion missed its heartbeat and was
  taken for dead; when it finished, both expansions were committed (same
  names, other ids). An expansion whose instances exist already is not
  committed again.
- **Fixed: archiving verified one manifest and stored another**, built later -
  what changed in between was archived unverified. The verified one is stored.
- **Security: reserved parameters are the worker's to set.** A task's own
  `_input_dir` / `_input_files` were trusted (container mode would mount the
  folder, an HTTP task upload the path); they are dropped before a task runs
  (blocked by the loader's parameter check before, now in depth).
- **Security: run ids and the seal are keyed in `metadata` and `redacted`
  exports.** A run id you chose (`patient-4711-ct`) appeared in the clear -
  in identifiers, replay relations, the crate's name, README and reports, the
  download's file name; it is replaced by a keyed pseudonym (the export key),
  the same wherever the run is named under one key. The seal and
  evidence root were exported plain - for a low-entropy result (yes/no) an
  offline oracle; they are HMACs under the export key now
  (`gz:sealPseudonym`, `gz:evidenceRootPseudonym`), marked as pseudonyms, not
  roots to verify against. `full` is unchanged. The docs now say
  plainly that a pseudonymous export is not an anonymous one.
- **Fixed: field rules of the `redacted` profile were easy to miss** - they
  were case-sensitive (`patient_id` missed `Patient_ID`), did not reach JSON
  written as text (a model's answer), JSON Lines or CSV files; numbers
  bypassed patterns. All covered now.
- `GET /workers/` gives each worker's `state` - it was always `unknown` (the
  registry calls it `status`).

## 0.5.7 (2026-12-11)

Fixes to 0.5.6.

**Changed - check your workflows:** a reference to a task's data (`${task...}`,
a map's `${item}`, a loop's `${previous}`) is refused in a parameter that is
code - a Python task's `code`, `python/eval`'s `expression`, a shell task's
`command`, a validation's `conditions` / `custom_logic`. Spliced in as text, a
fetched page or a model's answer became part of the program. Pass
it as data: `inputs: {x: "${fetch.body}"}` and `inputs['x']` in the code;
`args` for shell; `context` for a validation. `${item_index}`,
`${iteration}`, `${workflow.*}` and text that names no task (a shell's
`${HOME}`) are still allowed.

- **Fixed: a run's file could run as the web UI.** An HTML or SVG file a run
  produced (a fetched page, a model's `report.html`) was served inline on the
  UI's origin: opened from the Files list, its script ran with your session
  and could, for example, replay a run with a shell task of its choosing -
  code on the workers from someone without the token. Run files are now
  served in a sandbox (`Content-Security-Policy: sandbox; default-src 'none'`,
  PDFs excepted): still shown, no scripts, no requests, no session. The UI
  passes the header on.
- **Fixed: a file name could run as HTML in the UI.** The text preview put the
  file's name into the page unescaped; a file named
  `<img src=x onerror=...>.txt` (an archive member, a name a model chose) ran
  script as soon as its preview opened. Escaped now.
- **Fixed: a replay reused an approval for content nobody approved.** A
  signal task's input did not include what came before it, so in a replay
  with a corrected prompt (`gen -> approve -> publish`) the approval counted
  as unchanged and the new text was published under the old approval. A
  signal task's dependencies' results are now part of its input: when they
  differ, the replay waits for the signal again; when they come out the same,
  the approval is kept. The export's provenance names them as `used` by the
  signal task too.
- **Fixed: the `redacted` RO-Crate's report kept what the rules hide.** The
  crate's `report.json` / `report.md` (not `provenance.json`, which was
  right): a result over 64 KB went out as a preview of its first 2,000
  characters, unredacted - field rules never saw it; path rules
  (`report.findings`) were counted from the report's root, so they never
  matched a result or the definition in it; and the definition's address, a
  plain SHA-256 of the definition, stood next to the redacted definition - a
  redacted field (a 6-digit patient id) could be found by trying. Now each
  task's result and the definition are redacted from their own root, before a
  preview is cut, and the address is keyed.
- **Fixed: `worker stop` / `--restart` let another worker run a task a
  second time.** The stopped worker's heartbeat ended at once while it
  finished its running tasks; its registry entry expired and another worker
  claimed a task still running. It now heartbeats (status `stopping`) until
  its tasks are done.
- **Fixed: a long task was taken for lost and run twice in parallel.** Lost
  attempts were judged by the task field `timeout` alone (300 s by default):
  a shell task with `params.timeout: 900`, or an `extract: json` task asking
  again, was reported lost at 360 s and retried while it still ran. Now the
  worker running it decides: gone - lost at once; alive - only long past
  the task's real time limit (its `timeout` or `params.timeout`, times the
  extract retries; at least an hour).
- **Fixed: a Redis error while a task was watched for a cancel left it
  running unwatched** - reported failed and retried while the first run went
  on. The check is asked again; whatever ends the watch stops the handler.
- **Fixed: status decisions made in two steps.** Tasks are handled
  concurrently and messages delivered at least once; where a check and the
  write it guards were separate Redis round trips, a second copy of a task,
  a cancel or a redelivery could come in between. Each is one step now:
  - a task is marked `running` only if it did not complete or get cancelled
    meanwhile - a second copy overwrote the stored result and announced it
    twice; a result is never stored over a cancel;
  - a cancel and a completion of the same task: whichever is counted first
    stands - a task could be counted as both, and its run finished while a
    task still ran;
  - a cancel, a permanent failure and a skipped / blocked task are counted
    together with their counters - marked "processed" first, a crash in
    between left them uncounted for good and the run hung until the stall
    rule failed it; a redelivery now decides what follows again;
  - a late failure of a task that completed (it ran twice) no longer turns
    it into failed after its run finished;
  - the run's failure, and reconciliation's corrections (`waiting`,
    `scheduled`, finished), are written only while the run is still active -
    a cancel written since was overwritten, a finished run set to `waiting`;
  - each attempt record is updated by its own execution id - with two copies
    of a task overlapping, one's outcome was written into the other's entry
    (worker, input fingerprint - the seal is built on them). An attempt that
    completed but did not count is recorded `discarded` (a `discarded`
    warning in the report: the task ran twice).
- **Fixed: a run loaded twice ran its tasks twice.** An error after the
  loader had announced a run (indexing it) left the submission to be
  processed again; transformed again, every task got a new id - the run held
  two sets of tasks, both ran, and their completions together finished it
  early. Loaded again, a run keeps its stored definition and task ids; a run
  that has started is not set back to `loaded`.
- **Fixed: the evidence seal did not bind the definition that ran.** A
  task's record covered its parameters only (through its input fingerprint):
  a task changed from `llm/chat` to `python/exec` in the stored definition
  still verified - and in a process that had the run's graph cached the
  change was never even read. Seals now name each task's node - type, method,
  parameters as written - by its address in the run's history (seal schema 2;
  seals made before verify with the records of their own schema), and
  verifying reads the records fresh and checks that every task's definition
  is one of the history's objects and that the history ends where the seal
  says (its last commits dropped passed before). An earlier seal that no
  longer matches its snapshot now fails `verified` too.
- **Fixed: a run was sealed while a cancelled task's attempt was still
  open** - its closing a moment later looked like a change, and the run was
  kept in Redis as `mismatch` for good. Sealing waits for every attempt.
- **Fixed: a value beyond canonical JSON (an integer of more than ~300
  digits, a lone surrogate in a text) made a run unsealable** - it stayed in
  Redis for good. Such a value gets its JSON digest, as NaN does.
- **Fixed: a blob reference made by a task could read other objects of the
  archive.** `{"$blob": "sha256:../../runs/<run>.json", "run": ...}` in a
  task's result was followed (filesystem archive) and another run's manifest
  handed to the next task. A reference is now only a real SHA-256 digest, and
  a task result holding a reference is refused - references are Gleitzeit's
  own.
- **Fixed: shell `allowed_commands` was easy to pass.** A program was allowed
  by its name or base name - `/tmp/x/jq` passed for an allowed `jq` - and a
  task's own `env: {PATH: ...}` chose which `jq` ran. The program that would
  run (the worker's `PATH`, links followed) is compared with the allowed
  programs found the same way; `LD_*` / `DYLD_*` from a task's `env` are
  dropped. It limits which programs start, not what they do (documented).
- **Fixed: an added task could cancel the run's own tasks.** An addition with
  `join: first_succeeded, cancel_remaining: true` on existing tasks cancelled
  them once its join fired - a task an agent writes stopped a running
  analysis. Refused now (422); an added task may cancel only tasks added with
  it.
- **Changed: an added task no longer decides that the definition's tasks may
  fail.** A tolerant join (`all_done`, `any_succeeded`, ...) added on a
  definition task that had no dependents absorbed its failure: the run ended
  `completed_with_failures` instead of `failed`, the outcome the definition
  set. An added task now tolerates failures of added tasks only (and of their
  map / loop instances); a failure of the definition's own tasks counts as the
  definition says, and the added task is blocked. An agent's added subtasks
  with its own tolerant summary end `completed_with_failures` as before.
- **Fixed: an add retried after an error was never started.** The tasks were
  committed, then indexing or announcing them failed; the client's retry
  found them "already" there and returned - nothing decided them, the run
  hung until the stall rule failed it. A retry announces them again.
- **Fixed: a map or loop over the history's commit limit hung.** The limit's
  error was retried until dead-lettered and the map stayed `mapping`; it now
  fails, saying which limit.
- **Fixed: an HTTP task's API key followed redirects to other hosts.** With
  `auth: {type: api_key}` the key header went on to wherever a redirect
  pointed (aiohttp drops only `Authorization`); it now stays with the task's
  origin. Response bodies are capped (`handlers.http` `max_response_mb`,
  default 100) - they were read whole, however large; and one HTTP session
  served every run with one cookie jar - cookies are no longer kept.
- **New: which hosts HTTP tasks may call** (`handlers.http` `allow_hosts`,
  `deny_hosts`, `deny_private`; off by default). A URL from data - an
  upstream result, a model's answer, a redirect - could reach `127.0.0.1`,
  Redis or a cloud's metadata address from the worker. Checked before each
  request and at every redirect; `deny_private` also refuses a name that
  resolves inward, where the connection is made.
- **Fixed: a Python task (container mode especially) could stall or exhaust
  its worker through what it left behind.** The result file was read
  whatever it was: a link to `/dev/zero` filled the worker's memory, a FIFO
  blocked it (every task and its heartbeat), a link to a host file read that
  file. It is now read only as a regular file, not followed, not waited on,
  up to `storage.max_value_mb`. And a task's stdout / stderr were buffered
  whole on the host before being trimmed - now only the kept tail is held
  (Python and shell tasks).

## 0.5.6 (2026-12-10)

A cleanup release: what an earlier scalable-infrastructure plan left behind
is gone, system management has one registry and one heartbeat, and a task's
process no longer outlives its worker.

- **Removed: the leftovers of an earlier scalable-infrastructure plan** - a
  machine / instance registry nothing read (`core/instance.py`, `core/ports.py`,
  most of `core/process_manager.py`, `core/docker_service_registry.py`): the
  `/discovery` routes (they listed every `serve` start ever as an instance -
  hundreds on a machine running one) and `gleitzeit process ps / inspect /
  logs / machines` (they showed nothing for what `serve` starts). The same
  views, correct: `gleitzeit ps`, `gleitzeit logs`, `gleitzeit worker list`.
  The registry's keys are removed once at the next start. Environment
  variables `GLEITZEIT_INSTANCE_NAME`, `GLEITZEIT_INSTANCE_ROLE` and the
  location labels (`GLEITZEIT_DATACENTER` ...) no longer do anything.
- **Fixed: a task's process could outlive its worker.** A worker killed hard
  (SIGKILL, a crash, `stop` after its grace period) left its running Python or
  shell task going - for days, with no timeout left; and since another worker
  takes the task over, it ran twice at once. Every task process is now tied to
  its worker by a pipe (a lifeline): when the worker dies the operating system
  closes it, and the task's process group is killed at once - no timer, no
  polling. Python tasks watch it themselves; shell tasks and container mode
  through a small guard process (container mode stops the container first).
- **Removed as well:** `/health/cluster` (it reported the system as
  unhealthy while everything ran) and `/health/coordination` (always
  "unknown" - the worker that was to fill it never existed), and modules
  nothing imported (`core/health_checks.py`, `core/event_monitor.py`,
  `core/sharding_cluster.py`, `api/run_server.py`); the unreachable
  multi-node branch of the Redis client and `REDIS_CLUSTER_NODES`. Gleitzeit
  runs on one Redis node; Redis Cluster support is planned for a later
  release. Also two older timer and signal implementations nothing used
  (`gleitzeit.timers.StatelessTimerManager`, `gleitzeit.signals.StatelessSignalManager`,
  ~1,100 lines) - timers and signals are `core/timers.py`, `core/signals.py` and
  their workers.
- **One registry of running processes.** The Redis monitor and the Loki
  exporter kept entries in a separate service registry; they are in the
  worker registry now, as every worker (`gleitzeit ps`, `worker list` and
  `stop` see them alike). **Fixed:** their fixed ids (`redis-monitor`,
  `loki-exporter`) were the same on every machine - leader election compares
  ids, so on several machines each one's monitor and exporter took the lead
  (the exporter sending every log line to Loki twice); now
  `redis_monitor-0@<machine>`, `loki_exporter-0@<machine>`. The exporter's
  uptime no longer restarts at every heartbeat.
- **One heartbeat.** The reconciliation workers registered themselves a
  second time (own keys, own heartbeat) and found each other with `KEYS`,
  which blocks Redis while it walks the whole keyspace; they take their
  members from the worker registry now.
- **Fixed:** `serve` crashed on start if the old registry could not be
  initialised (the sharding check used its connection); the reconciliation
  workers share the shards by their own worker ids.

## 0.5.5 (2026-12-09)

A finished run's records sealed; a run exported in the standard formats of
provenance and research data - W3C PROV and Workflow Run RO-Crate.

- **A run as W3C PROV** (docs/features/export.md): `gleitzeit export`, `GET
  /workflows/{id}/export`, `client.export_run` - PROV-JSON (no dependency),
  PROV-N, PROV-JSON-LD and PROV-O (`gleitzeit[prov]`), reconstructed from the
  run's records, live or archived. Every attempt, what it used (received, not
  just declared), results per attempt specialising their content, a replay's
  reused results as the original's entities, the history, the seals. Profile
  `metadata` (default): names as keyed pseudonyms, keyed digests, no values or
  texts; `full`: everything. A fresh key per export, or your own to compare.
  Also as a **Workflow Run RO-Crate** (`--format ro-crate`, Provenance Run
  Crate 0.6) for research repositories - checked with roc-validator.
  **Formal validation** on request (`--validate`, `gleitzeit prov validate`):
  PROV-CONSTRAINTS with ProvToolbox's validator in a local container
  (`tools/prov-validator`, no Java on the machine, no network) - valid,
  invalid, unavailable or error, never mixed up.
  Profile **`redacted`**: `full` under rules (`--redaction rules.yaml`: fields
  by name or path, regex patterns, files to withhold; binary files withheld
  unless kept) - values, error texts, names, definition, report and text files.
  A changed value or file carries its recorded and exported digest and is
  generated by a redaction activity; the rules only by their digest.
  **A digest of anything not shown in the clear is keyed** (unless `full`):
  redacted and withheld content, commit addresses, the history head, input
  fingerprints - a plain SHA-256 of a predictable content can be guessed. Fresh
  keys hide names and content; the exports of one run stay linkable by its ids.
  The `gz:` terms are defined in docs/vocabulary.md
  (`https://w3id.org/gleitzeit/ns#`). CI builds the PROV validator and
  requires it (Python 3.12).
- **The evidence seal** (docs/features/evidence.md): a finished run's records
  - every task's input (as recorded when its attempt ran, and as
  reconstructed), result, error, attempts and files, by digest, and the
  run's own outcome and lineage - sealed under a Merkle root (RFC 6962, JCS
  RFC 8785) bound to the graph's history, anchored in the archive (written
  once, read back), verifiable by `GET .../history?verify=true` (`deep=true`
  re-hashes every value and file); a change is named by task. A resumed run
  gets a second seal naming the first; the sealed state is kept before
  reopening (else the retry is refused). A run is archived only sealed and
  verified; runs from before are sealed retrospectively - never a run whose
  seals were deleted: that, and a seal differing from the archive's copy, is
  found against the archive and marked `mismatch`. Closes "results are not
  sealed" (docs/guarantees.md).
- **The Gleitzeit icon** in the browser tab (the UI's pages, `/favicon.ico` -
  it redirected to the login page -, the API's `/docs` and `/redoc`) and the
  UI's navigation; the README. Also as ICO and PNG (`/favicon.ico`,
  `/apple-touch-icon.png`): Safari shows no SVG icons.
- **Fixed:** a run cancelled while it was being validated got `null` stored as
  its definition (the dependency worker started a run that had ended) - its
  sealing and archiving failed, and the retrospective sealer stopped at it,
  leaving the runs after it unsealed. Such a run is no longer started; a
  stored `null` is read as no definition; one run that cannot be sealed no
  longer holds up the others.
- **Fixed:** `client.unsubscribe()` returned the next WebSocket message - with
  other runs active often an event, not the subscription's confirmation; it
  now waits for the confirmation (10 s at most).
- **Every entry point tested and documented** (`tests/test_surface.py`): each
  public client method is called by a test and in docs/CLIENT_GUIDE.md, each
  CLI command invoked by a test and in docs/cli.md with its options, each API
  route in docs/api.md - from the code, so a gap fails when it is made. New
  tests for what had none: `archive_workflow(s)`, `diff_task`,
  `cancel_workflows_batch`, `retry_failed_tasks`, `unsubscribe`,
  `ensure_connected`, `gleitzeit prov validate`, `export --profile redacted`
  / `--validate`, `worker list`, `token`, `process machines`.

## 0.5.4 (2026-12-09)

Comparing two runs, a replay that runs again only what receives a different
input, replay from a version, archiving on demand, a bounded Redis.

### Added

- **Archive runs now** (docs/features/archive.md): `gleitzeit workflow archive`
  (by id, finish time, status or `--all`; `--dry-run`), `POST
  /workflows/{id}/archive`, `POST /workflows/archive`, the client's
  `archive_workflow` / `archive_workflows`. Until now finished runs left Redis
  only after `keep_in_redis_days` (7): a batch of 2,100 runs kept 3.9 GB in
  Redis for a week. The ArchiveWorker uses the same function
  (`core.archive.archive_now`).

- **Comparing two runs** (docs/features/diff.md): `gleitzeit diff`, `GET
  /workflows/{a}/diff/{b}`, `client.diff_runs`. Any two runs, live or
  archived, task by task, runtime tasks included: per task what differs
  (definition, input fingerprint, output, files, status), why
  (`local_modification`, `propagated`, `unexplained`, ...), the root
  divergences, and an outcome per scope with `diff`'s exit codes (0 / 1 / 2 -
  inconclusive, never "same" from incomplete evidence). One task's values as
  JSON paths or a line diff. In the UI the run page's Compare tab (a replay
  against its original at once); a replay's report has a short section
  *Against the original*. Design reviewed twice (docs/decisions/diff.md). The
  input fingerprint is the one the replay uses (`core/fingerprint.py`): the
  parameters as the handler received them and the files read - a changed
  field a task does not read leaves its input the same.

- **Replay from a version** (docs/features/replay.md): `version=N` or
  `"head"` - v0 plus the tasks added while the run ran, up to N. It replays
  the recorded structure; map items and loop iterations are computed again.
  An added task on a map item or a later version refuses the replay (422).
  The version is in the replay's state and report. `gleitzeit workflow
  replay` (new - there was no replay command) prints what is scheduled to
  run, what may run and what is reused; the UI's History tab has Replay from
  here per version.
- **Adding a task that is there already** with the same definition changes
  nothing (`already`); another definition under that name: 409.

### Fixed

- **The Agents list lost a model task's tokens once its run was archived** -
  the archive summary kept method, program and model, not the token counts;
  it keeps them now (runs archived before keep none).
- **Two concurrent adds of the same task both committed it**: the add read
  the graph before the history head - a commit in between was validated
  against the old graph but passed the compare-and-set. Found by the
  idempotent-add test.

### Changed

- **A replay runs again only what receives a different input**
  (docs/features/replay.md, design docs/decisions/replay.md - reviewed twice).
  Below a changed task or a validation the tasks used to run again
  unconditionally - a replay with only its report changed asked the model
  again after a router that decided as before. Now they are *checked* when
  ready: reused if the original completed them with the same definition and
  the same recorded input (the diff's fingerprint), else run. `from_task`
  still forces everything after it; a plain replay runs everything (map items
  too - `reuse_items` / `--reuse-items` checks them by input instead). New task field `replay: always`. Each replay task records
  `replay_decision` (reused / checked-reused / checked-ran with the first
  differing input). A planned reuse whose result or blob or file is gone runs
  instead - it used to complete with a reference to a missing value. The
  replay's answer lists `check` beside `rerun` and `reused`. Archived
  originals are compared too (from their manifest) - map and loop instances
  of an archived original used to run again. In a replay of a replay
  `reused_from` names the run that produced a result (`reused_via` the run it
  was taken from) - it named the run it was taken from.
- **A validation's result no longer contains `evaluated_at`** - the time is
  in the task's state; with it two evaluations deciding the same way had
  different results, and everything after a validation counted as changed.
- **What archived runs keep in Redis is bounded** (docs/features/archive.md):
  per archived run a summary stayed in Redis forever - about 400 bytes plus
  230 per task (the 2,100 pilot runs: 75 MB), so Redis grew with the archive.
  Now the per-task part is dropped after `archive.keep_task_summaries_days`
  (30; task and file lists then read the tasks from the archive) and the
  summary after `archive.keep_run_summaries_days` (365; the run is no longer
  listed, still readable by id; the metrics keep counting it). The backfill of
  summaries from the archive runs once, not at every start (it read every
  archived run each time, and would bring dropped summaries back).

## 0.5.3 (2026-12-09)

### Changed

- **Logs no longer grow without bound, and they scale with the shards**
  (docs/features/logs.md). A log line used to be two keys plus three index
  entries, the indexes and the metadata on shard 0: every line of every
  machine wrote to shard 0 three times (it held 15 times the keys of any other
  shard), and the indexes' TTL was renewed on every write, so they were never
  trimmed - a day of benchmarks left 970,000 keys and filled a laptop's disk.
  Now a line is an entry in two streams on the shard of its run (one per shard
  and level, one per run; one Lua script), with no global index: the global
  view is merged from the shards when it is read. Every write trims its stream
  by time and size - defaults: debug 6 h, info 48 h, warning 7 days, error 30
  days; at most 50,000 / 200,000 / 50,000 / 50,000 lines and 2,000 per run
  (`logging.ttl`, the new `logging.max_entries`). A run's stream is deleted
  with it. Measured: about 800 bytes per line.
- A task's start and completion and the dependents it released are **debug**
  lines now (unsampled) - the run's events record them already; they were most
  of the log volume.
- **The Loki exporter reads through a consumer group**: Redis keeps its
  position, a line is acknowledged only after Loki took it, a new leader
  takes over the rest. Before, it kept a timestamp in memory (lost on a
  restart) and fetched only the newest batch after it - more new lines than
  a batch per interval were skipped.
- **Process log files rotate** (10 MB x 3, `logging.file_max_bytes` /
  `file_backups`), and only the last 5 starts of each process are kept
  (`file_keep`) - a developer's `logs/` held 4,428 files.
- The `logging` section of gleitzeit.yaml is read once per process (it was
  read again for every log line).
- An optional process that fails to start (the Redis monitor, the Loki
  exporter) is reported and the server runs on. A failed start stopped
  every service.

### Added

- **Redis monitoring** (docs/features/monitoring.md), on by default:
  - **What it looks at:** every 30 s, Redis itself (latency, memory against
    its limit and eviction policy, evictions, refused connections,
    persistence, clients, throughput) and Gleitzeit's queues in it. For every
    work stream and consumer group over all shards: the lag, the pending
    entries and the oldest pending one.
  - **Conditions are logged** (component `redis`) when they start and end:
    memory near its limit or unbounded, an evicting policy, evictions, slow
    answers, a failing save, refused connections, a queue backing up, an
    entry stuck. An outage is recorded when Redis is back.
  - **Where to see it:** samples are kept for 48 h. The UI shows them
    (System, then Storage, then Redis health: conditions, queues, charts of
    memory, backlog and latency), as do `GET /system/redis` and `GET /metrics`.
  - **The old monitor** stored a Python repr, searched for streams with the
    wrong pattern and was off.
- **`/metrics` is Prometheus text**: Redis, the queues (lag, pending, oldest
  pending per stream and group), runs by status, workers, log lines, active
  conditions. It returned the log counts only, as a JSON string Prometheus
  could not parse.
- `GET /system/queues` also answers each consumer group's lag and pending
  entries (`groups`), not only the streams' lengths (which count processed
  entries for a day); `queues` is now per stream over all shards.
- `gleitzeit clean --old-redis-logs` removes the log keys of 0.5.2 and before
  (they also expire within 48 hours by themselves).

### Fixed

- **Waiting for a run rides out a server restart.** `.run()`,
  `gleitzeit submit --wait` and `client.wait_for_workflow` waited by
  polling; a server restarting for half a minute ended the wait with "Cannot
  connect to host" while the run went on. Waiting now goes on while the
  server is unreachable (connection errors, timeouts, 5xx) and says so once.
  It gives up at its timeout or, without one, after 10 minutes of no server
  (`unreachable_timeout`), saying the run may still be going on. Checked by
  stopping and starting the server while a script waited.
- Tests for this release's gaps: a client waiting while the API is gone
  for 15 s (opt-in crash test - fails with the old wait); the server's
  Redis monitor sampling; an optional process that fails to start; and a
  first browser test of the UI (opt-in, Playwright: the logs tab, Storage
  -> Redis health).
- **A stalled Redis is ridden out** - now tested: Redis held for 20 s and 45
  s (past the workers' 30 s socket timeout, with `CLIENT PAUSE ... ALL`)
  during a map run. No worker dies, every task runs once, the run completes
  correctly (tests/test_crash_recovery.py, opt-in, in CI).

- **A task just submitted was "Task not found".** The loader wrote the
  run's graph (its tasks are listed from then on) and announced the run
  (they run from then on) before the lookups `GET /tasks/{id}` needs (task
  to run, run to shard). It writes them first now (seen on a busy CI runner).

Runs that stayed in Redis forever, found among the leftovers of a developer's
server and each reproduced in tests/test_stall_detection.py:

- **A cancelled run became "waiting" again.** The status update read the
  status, computed the new one and wrote it; a cancel in between was
  overwritten (any final status could be). It now writes only if the status
  is still the one it read, and never on a paused run (one Lua script).
- **A stalled run was never failed.** The zombie check measured idleness by
  the state's `updated_at` only. Most runs have none, and the check then
  skipped the run: one stood "running" for 15 hours. Idleness is now the
  latest of `updated_at`, the start and resume times and the newest event of
  the run.
- **A map stuck in "mapping"** (its DependencyWorker died during the
  expansion) counted as running, so its run never counted as stalled. A map
  or loop waiting for its tasks is no work of its own: with none of its tasks
  running, the run is stalled.
- **A completion after a run was deleted made its state again**: a run that
  looked live, with only counters in it. The completion is now ignored.
- A test wrote a completion into the server's Redis, where the running
  DependencyWorker made a state for a run that never existed. It uses its
  own test database now.

## 0.5.2 (2026-12-08)

### Added

- **Pause and resume a run** (`gleitzeit workflow pause` / `resume`,
  `client.pause_workflow` / `resume_workflow`, `POST /workflows/{id}/pause`
  and `/resume`; docs/features/pause.md). No new task of a paused run starts
  - the claim script refuses it, and a task already sent is parked by the
  worker that picks it up and sent again on resume. Running tasks finish;
  timers and signals go on. The status is `paused` (it existed, nothing set
  it), the reconciliation no longer takes such a run for a stalled one, and
  who paused or resumed it, when and why is recorded (run state, events).
- **`gleitzeit workflow cancel <run>...`** - the client and the API could
  cancel a run, the command line could not (missed stopping a benchmark that
  would have filled the disk).

### Fixed

- **A `signal/send` task sent its signals twice after a crash.** They go out
  before the task's status is written; a worker that died in between left the
  task running, recovery ran it again, and every signal went out a second time
  (a waiting run released twice, an approval counted twice). The delivery is
  now marked per sending task and target, the mark and the mailbox entry in
  one Lua script; the second run sends nothing (tests/test_signal_once.py,
  with an injected crash at that point).

## 0.5.1 (2026-12-08)

### Added

- **Kev handler** (`type: kev`, `gz.kev.decide` / `.permute` / `.models`,
  docs/handlers/kev.md): [Kev](https://github.com/jaredpalmer/kev), a
  decision model - typed questions about a text (choice, yes/no, ordered
  levels), each answer with calibrated probabilities - on its own server.
  Every result names the checkpoint that answered and its calibration;
  `max_concurrent` limits the requests the server gets across all workers
  (a 4B model with many at once outgrew a 16 GB laptop); a request is checked
  before it is sent; a key comes from `KEV_API_KEY` / `api_key_file`, never a
  task. Kev tasks are agents: the Agents tab shows the text and questions,
  the answers with probabilities, tokens.

- **CI** (`.github/workflows/ci.yml`): on every push and pull request the
  built wheel is installed into a fresh environment with the newest
  dependencies and tested against a running `gleitzeit serve` and Redis,
  Python 3.11 and 3.12, then the crash tests.
- The Python client takes its default API URL from `GLEITZEIT_API_URL`, as
  the CLI and the UI do (it was always `http://localhost:8000`).

- Ollama generate and chat results name the model that answered and its
  settings: `model_digest`, the `options` sent, the model's default
  `model_parameters` (from `/api/show` - they apply where a request sets
  nothing; a run without a temperature ran at the model's own, e.g. 1) and
  `model_details`. Embeddings had the digest already.

- The loop and commit limits are settable where the server runs:
  `GLEITZEIT_MAX_LOOP_ITERATIONS` (the highest `max_iterations`, default 100)
  and `GLEITZEIT_MAX_COMMITS_PER_RUN` (graph versions per run, default 200 -
  an agent loop with a map per round uses two per round).

### Fixed

- HTTP tasks and PubMed sent aiohttp's default User-Agent
  (`Python/3.x aiohttp/x`) - the medRxiv/bioRxiv API answered it "Request
  limit exceeded" (HTTP 200, an empty result) while curl went through. They
  now send `gleitzeit/<version> (+project URL)`, the scholarly sources too
  (with the version); `handlers.http.config.user_agent` sets another, a
  task's own `headers` still win.
- A loop that reached `max_iterations` without meeting its `until`
  (`on_limit: complete`, the default) ended the run plain `completed` -
  indistinguishable from a loop that met its condition; found in a
  simulation whose world had not ended. The run now ends
  `completed_with_warnings` (a new final status, counted as succeeded), the
  loop task records `ended: limit`; a loop without `until` (it runs exactly
  `max_iterations` times) ends as before. The UI groups it with completed.
- A completion could be lost in a crash: a worker stored a task's status
  and result, then sent `task:completed` in a separate step. A worker that
  died in between left a `completed` task nobody heard - its message was
  delivered again, the worker saw `completed` and acknowledged it without a
  word, the dependents never started and the run failed as a zombie after
  ten minutes. The status, the result and `task:completed` are now written
  in one transaction (MULTI/EXEC, one hash slot), and a redelivered message
  of a completed task sends its completion again (counted once).
- More of the same family (crashes and retries racing with completions):
  - the DependencyWorker marked a completion counted, then updated its
    counters and released its dependents in separate steps; a crash or an
    exception in between and the redelivered completion was skipped as a
    duplicate - the dependents never started. Counting is one Lua script
    now, and a redelivered completion releases the dependents again
    (deciding a dependent is idempotent);
  - a task that ran twice kept the result of whichever run finished last,
    though its dependents may have used the first; the first result now
    stands and a second completion is not announced again;
  - a retry ignored a completion that arrived meanwhile and set the task
    back to pending - it ran again; neither the RetryWorker nor the retry
    timer touch a completed task now;
  - a redelivered failure message counted one more attempt; the task's
    status and its retry timer are now written together (one Lua script)
    and only once; a fired retry timer sets the task pending and re-queues
    it in one step (a crash in between left it pending with no message);
  - a replay's reused task wrote its result and its completion separately.
  - a dependent was claimed when it was decided and sent to task:ready only
    after its parameters were resolved: a crash in between left it claimed
    and never sent. It is now resolved first, then claimed, counted and sent
    in one Lua script, on every path (completions, failures, resume, tasks
    added at runtime, the initial tasks; a redelivered submission sends only
    what was not sent). A replay's reused task is claimed, counted and
    completed in one script; a map's or loop's collector records and reports
    its outcome in one transaction.
- A redelivered workflow submission (the DependencyWorker died while
  handling it) wrote the run's state again from the definition: total_tasks
  back to the definition's count after a map had added its instances,
  completed_tasks back to 0. The run then reported **completed** after a few
  completions - its map still mapping, the tasks after it never run, no
  error. The state is now written once (a Lua script), and a redelivered
  submission or completion runs a repair sweep: every task that is not final
  and not sent is decided again, the ready ones are sent (a map's instances
  committed but not all sent when the worker died used to stay unsent). Found
  with the new crash tests (tests/test_crash_recovery.py, opt-in), which
  SIGKILL a task worker mid-task and the DependencyWorker during a map.
- A map's or loop's once-guard (expand, step, collect) is set before the
  work it guards; a DependencyWorker that died in between left it set - a
  map without instances waited forever ("another worker is expanding it").
  A guard now records its holder (worker id and process) while the work
  runs; a guard held by a dead worker (restarted, or without heartbeat) is
  taken over and the work done.
- Tests that failed now and then under parallel load asserted wall-clock
  bounds rather than what they test: a chain "within 5 s" (now: before the
  slow tasks finish), a rate limit's smallest gap (now: the k-th start no
  earlier than k slots), five keys "in 0.5 s" (now 2 s - waiting would take
  4), a cancel racing a 5 s task (now 15 s), a blocked dependent read the
  moment the run failed (now waited for). Several tests ignored
  GLEITZEIT_API_URL; the crash tests kill only the workers of the server
  under test (its Redis URL), not another serve on the same machine.
- A task waiting for an endpoint slot (`max_concurrent`, status `queued`)
  held a worker slot while it waited: with a local model limited to 2 at
  once, the queued calls of one run filled every worker slot, and every
  other task - another run's Claude calls, Python, shell - ran one at a time
  behind them. A waiting task now gives its worker slot back and takes one
  again when the endpoint takes it; a worker keeps reading other tasks
  meanwhile, with at most `max_waiting` waiting (default 50 x its slots).
- A worker read up to 16 times as many messages as it had free slots (Redis
  counts a read's limit per stream, one per shard): the extra tasks waited
  in that worker while others had nothing to do. It now reads shard by shard
  until its free slots are used, from a different shard each time.
- A restart left the endpoint slots of tasks that ran at that moment taken
  until their lease ran out (the task's timeout plus two minutes - half an
  hour for a local model). A worker now frees the slots it held before it
  started; a slot is recorded with the worker that holds it.
- `json/repair` (and `extract: json` answers it repairs): a closing bracket
  that does not match the one it should close - `}` where a `[` is open, as
  a small model wrote it at the end of a long TrialGPT answer - is read both
  ways, a wrong bracket (`}` -> `]`) or a missing one (`]` added before the
  `}`), and repaired only if exactly one reading gives valid JSON (or both
  the same value); two different values stay refused, as do more than four
  such brackets. It used to be refused always ("closes nothing it opened").

## 0.5.0

**License: MIT** again (0.4.0 to 0.4.2 were PolyForm Noncommercial 1.0.0).

### Added

- **Files.** What a task produces besides its result becomes a file of the
  run: Python, shell and HTTP tasks get an empty output folder per attempt
  (`output_dir` in Python code, `$GLEITZEIT_OUTPUT_DIR`, an HTTP task's
  `save_as`); what is in it when the task completed is stored by its SHA-256
  in the archive's storage (a folder or S3) and recorded with the task. A run
  lists them (`GET /workflows/{id}/files`, `GET /files/{sha256}`), the report
  has them, the UI shows them - a Files page for all runs (`GET /files`) and a
  Files tab on each run, images, PDFs, text and JSON shown in place. A replay
  that reuses a task reuses its files. [files](docs/features/files.md)
- **Files as inputs.** A Python or shell task reads files of tasks before it:
  `files: ["fetch/*.pdf"]` (Python API: `files=[fetch]`, `fetch["*.pdf"]`) -
  loaded by hash into an input folder (`input_dir`, `input_files`,
  `$GLEITZEIT_INPUT_DIR`), from S3 on any machine. Inside a map item: that
  item's files, after the map: all items'. What a task read is recorded
  (`input_files`) and shown (*Read by*); a replay reuses a map item only if it
  would read the same files.
- **HTTP uploads.** An HTTP task sends files of the run: `body_file:
  render/letter.pdf` as the request body, `files: ["scan/*.png"]` as
  multipart/form-data (`file_field`, form fields in `data`).
- **PubMed handler** (`type: pubmed`, `gz.pubmed`): `pubmed/search` (a
  query, `open_access`, records with PMID, PMC id, DOI), `pubmed/summary`,
  `pubmed/abstract`, `pubmed/fulltext` (the JATS XML and the parsed paper as
  files of the run). NCBI's rate limit across all workers - 3/s, 10/s with an
  API key (`NCBI_API_KEY` or `~/.gleitzeit/ncbi_api_key`, never in a task or
  the record). [docs/handlers/pubmed.md](docs/handlers/pubmed.md)
- **Scholarly sources and academic search** - `type: openalex`, `arxiv`,
  `crossref` (search, a work / paper by its id, an arXiv PDF as a file of the
  run) in one record format with PubMed; `type: academic`: `academic/search`
  across them (merged by DOI or title, each source's total, a failing source
  recorded) and `academic/lookup` (DOI first - a DOI with another
  publication's title or a different DOI is not verified - then the title,
  subtitles aside). Each source's rate limit across all workers (arXiv: one
  request every 3 s). Python: `gz.openalex`, `gz.arxiv`, `gz.crossref`,
  `gz.academic`. [docs/handlers/academic.md](docs/handlers/academic.md)
- **Example: literature search**
  ([examples/literature_search.py](examples/literature_search.py)):
  an agent searches OpenAlex, PubMed, arXiv and Crossref with `@gz.task`
  tools (each search a task of the run); the results merged into candidates
  (duplicates by DOI or title), the model picks among them by id (it cannot
  add one), each pick verified in OpenAlex.
- **Example: image classification**
  ([examples/image_classification.py](examples/image_classification.py)):
  photos downloaded as files of the run, labelled by a local vision model in a
  JSON schema, collected in a table (`labels.csv`, `summary.md`).
- **Images for models.** Ollama and OpenAI-compatible tasks look at images of
  the run: `images: ["scan/*.png"]` (Python: `gz.ollama(..., images=[page])`)
  - sent as Ollama `images` / OpenAI `image_url` parts; only images, recorded
  like files.

### Changed

- **Examples, reorganised.** `examples/` holds the Python examples, flat and
  named by what they show (`client.py`, `debate.py`, `rag.py`,
  `literature_search.py`, ...); `examples/yaml/` every workflow file, a
  local-model twin as `*_local.yaml`. One README each, sections by topic.
  Fewer, sharper examples: one client example (submit, results, report, the
  history verified, a replay) instead of three; the ETL, signal-task,
  circuit-breaker and simple-validation examples and `gemma.py` dropped
  (`local_models.py --model openai:<model>` instead); new: files, JSON
  answers, research sources. The RAG index is kept in
  `~/.gleitzeit/docs-index.json`, not next to the example.
- In the examples: the code review reads a snapshot of the
  files (copied as files of the run, by SHA-256 - a replay reviews the same
  contents); the RAG index run keeps the index as a file of the run (an ask
  records its SHA-256); exact first-word checks and invalid votes counted
  apart in `local_models.py`; the approval wait stops when the run ends or
  after 10 minutes; a confidence between 0 and 1 in the image schema.

- **Documentation, reviewed against the code**: a new page
  [guarantees and limits](docs/guarantees.md) - what is recorded and
  checkable, what is not (results not sealed by the hash chain, side effects
  at least once, `author` a name, not an identity); the research task types,
  files and images in the workflow reference, the Python API, the API
  (`/files` routes), the configuration and the architecture overview; HTTP,
  validation, academic, PubMed, Ollama and circuit-breaker pages corrected
  where they no longer said what the code does.
- `gleitzeit serve --dev-mode` is hidden: it never reloaded anything.

### Fixed

- A research task's `timeout` (openalex, arxiv, crossref, academic) stayed
  for every later task of that worker - it was set on a client the worker
  shares. It now holds for its own task only.
- PubMed requests waited the task's whole timeout (300 s) instead of
  `handlers.pubmed.config.timeout` (60 s, per request).
- The agents view took aider's `-m` (its message) for the model; `-m` is the
  model for codex or gemini, not for aider.
- `rag.py`: a citation like `[1-2-3]` failed the check task - it is reported
  as not a citation.
- An HTTP answer that is neither JSON nor text (an empty 401 body without a
  Content-Type, an image) failed the task - bytes cannot be stored as a
  result. It is text when it decodes as UTF-8, else
  `{base64, size, content_type}` (`save_as` keeps binary data as a file).

- A run whose only failure was absorbed (`optional: true`, a join rule) could
  end `failed` instead of `completed_with_failures`: the task is marked failed
  before its failure is processed, and the reconciliation counted it in
  between. A failure not processed yet now counts as in flight (120 s at most).
- The event stream (`/ws/events`) could send a run's event before
  `connected`; the client now waits for the confirmations by type.
- A replay that reused a whole map failed in a step after it that reads the
  map items' files (`files: ["check/record.json"]` - "no task 'check'"): the
  items are not part of the replay; their files are now taken from the
  original run's items (live or archived).
- A file pattern without a match says which files the task has.
- Replay: a map whose body depends on a task outside it (e.g. reads its
  files) counted as changed in every replay - the dependency is stored by its
  id, new with each load - and all its items ran again; compared by name now.
  A replay of a replay finds the files of a map reused twice in the run where
  it ran.
- Files of a map that ran with no items are none - not an error (a step after
  it read `files: ["texts/paper.json"]` and failed when no item was there).
- Cancelling a run reported too few cancelled tasks (12 open, "3 cancelled"):
  they were counted after the cancel went out, while the worker was already
  cancelling them.
- A signal wait is registered before the task shows `waiting`: a signal sent
  to a task shown waiting reaches it at once.

## 0.4.2

Found by using Gleitzeit for a real task - downloading papers from PubMed and
extracting what they say with Claude Haiku and a small local model. Replays
reuse what did not change down to the single item of a map, see changed map
and loop bodies and fill the gaps a tolerant map left. Model endpoints get a
limit shared by all workers (`max_concurrent`, `rate_limit`), and a busy local
model is no longer taken for a failed one. Every run's report lists what
stands out in it - without a model - and the lists show it. Workers come back
after a failed restart and start without a 30 s DNS wait; the lists are fast
with many runs; the test suite runs in parallel and cleans up after itself
(11 min -> 1 min 20 s).

### Added

- **Checks in the report - what stands out in a run, without a model.** The
  report (`GET /workflows/{id}/report`, the Markdown report, the UI) lists
  what the run's record shows: failed tasks, gaps in tolerant maps, attempts
  that timed out, were lost or refused by the circuit breaker, answers
  without valid JSON, data a `json/validate` step found not valid, waits for
  a model's slot, skipped and blocked steps, reused results, a history that
  does not verify - each with its evidence, instances of one step combined.
  The workflow page shows "2 problems · 5 warnings", the lists a mark after
  the status (the summary is computed once when a run finishes and kept with
  it; earlier runs get theirs when the archiver starts). Found useful
  reviewing runs of a small local model by hand - now every run says it.

- **A replay reuses the unchanged instances of a map or loop.** A map whose
  body changed ran again as a whole - a corrected parser after a download
  fetched every paper again. Now each instance (`fetch[3]`, `critique#2`)
  whose original completed with the same type and the same input takes that
  result (`reused_from`), and only what changed runs. Found replaying a
  PubMed download with a corrected license parser.

### Changed

- **The test suite runs in 8 processes and cleans up after itself.** `pytest`
  runs in parallel (pytest-xdist; each process has its own Redis test
  database), and deletes the runs it submitted from Redis when it ends
  (`--keep-test-runs` keeps them); `scripts/clean_test_runs.py` deletes all
  finished test runs. With the 30 s DNS wait gone: 11 min -> 1 min 20 s.

- **A busy model is no longer treated as a failed one.** Many model tasks at
  once waited in the model's own queue (Ollama works through requests one by
  one) - and the wait counted against their timeout; the timeouts opened the
  circuit breaker, and every further task was refused at once. Now:
  - `max_concurrent` on an Ollama server (`handlers.ollama.config`) or an
    OpenAI-compatible endpoint: how many requests it gets at once, across all
    workers (kept in Redis). The others wait in Gleitzeit with status
    `queued`; their timeout and duration start when they get a slot.
  - The circuit breaker counts connection errors and server errors, not
    timeouts (a timed-out task is retried).
  Found extracting papers with qwen3.5:4b on a laptop, 10 at once.

- **`rate_limit` holds across all workers.** An HTTP task's `rate_limit` (requests
  per second per `rate_limit_key`) was kept in each worker process: with N
  workers the API saw N times the limit, so it had to be divided by hand. The
  next free start time is now reserved in Redis, on Redis's clock - one limit
  for every worker on every machine (if Redis cannot be reached, per process
  as before). Found fetching papers from PubMed (NCBI allows 3 requests/s).

### Fixed

- **A task that had not started yet was "not found".** `GET /tasks/{id}` of a
  task waiting for its dependencies answered 404 - it has no state until it is
  dispatched; `client.wait_for_task` failed on a busy server. It is `pending`
  now. Found by the release check (the suite in 8 processes).

- **Every worker took 30 s to start on a Mac.** Identifying the machine
  called `socket.getfqdn()`, which asks for a reverse DNS lookup - on a Mac
  whose name DNS does not know it waits 30 s, at the start of every worker
  process (`serve`, a restarted UI, a worker brought back). The full name
  comes from the resolver's canonical name now (milliseconds). The test suite
  lost 5 of its 11 minutes with it.

- **The lists were slow with many test runs.** Hiding the test suite's runs
  (what the UI does) read every candidate run's whole state, one request
  each, again for every larger window - with ~7,000 runs in Redis, 50 runs
  took 4 s, the Workflows page 3 s, Tasks 1 s. Status and labels are now read
  for all candidates in one round trip, each run once, a run's tasks
  together, the full entries only for the page: 0.2 s.

- **A new page with an old script.** The UI's scripts and stylesheets carried
  a version written by hand (`app.js?v=17`); when it was not raised, browsers
  kept the old file - the Workflows list failed with "Can't find variable:
  checksMark". The version is now a hash of the file's content: a changed file
  gets a new URL.

- **A worker whose restart failed was never started again.** When Redis
  refused writes for a while (the disk was full, so it could not save its
  snapshot), the reconciliation worker crashed; `serve` restarted it, it died
  at once again - and the failed restart dropped it from the watched
  processes: it stayed down, and with it the detection of lost tasks, long
  after Redis was back (a task whose failure could not be recorded stayed
  "running" for good). After 3 deaths in 5 minutes a worker was also left
  down for good. Now a worker is brought back until it is: at once for its
  first 3 deaths in 5 minutes, then with growing waits up to 5 minutes, also
  when a restart fails.

- **A replay kept the gaps of a tolerant map.** A map with `join: all_done`
  completes with `None` for a failed item; a replay reused that result as a
  whole, so the item stayed missing even after its cause was fixed. A map or
  loop with a failed or cancelled instance now runs again in a replay - and
  with the reuse of unchanged instances only the failed items do work. Found
  finishing a run whose categorization had failed for 2 of 10 papers.

- **A replay did not see a changed map or loop body.** Whether a task changed
  was decided by its type, parameters and dependencies only - not by the
  tasks of a map's or loop's body, the map's list, `max_items`, the join rule
  or the loop's limit. A corrected step inside a map counted as no change:
  everything ran again; with another change in the same replay, the map's
  old results were reused. Found replaying a paper download with a corrected
  parser (playground). The body is now compared by its tasks' names.

## 0.4.1

Model answers as checked data, and fixes found by using Gleitzeit in practice.
Model and shell tasks take `extract: json`: the server finds the JSON in the
answer and, if there is none, fails the task or asks again
(`invalid_json: {retry: n}`) - every attempt recorded with its raw answer. A
new task type, `json`, repairs almost-valid JSON (`json/repair`, reporting
what it changed, refusing what it would have to make up) and checks data
against a JSON Schema (`json/validate`) - each a step of its own in the run.
Fixed: tasks can be added to a run whose loop has started, a definition the
loader cannot check is refused instead of lost, submitted runs are listed at
once. The README is shorter and shows the web UI.

### Added

- **JSON answers, checked on the server.** Model and shell tasks take
  `extract: json`: the worker finds the JSON in the answer (alone, in a
  ```` ```json ```` fence, or with text around it) and adds it to the result
  as `json`. `invalid_json: fail` (default) fails the task when there is
  none; `invalid_json: {retry: n}` asks again up to n times, with a note on
  the prompt. Every attempt is recorded with its raw answer; a task out of
  attempts fails with TASK_RESULT_INVALID and is not run again by its
  `retry:` (that is for transient failures). Checked at submit. Python:
  `gz.ollama(..., extract="json", invalid_json={"retry": 2})`, the same for
  `gz.openai` and `gz.shell`. [JSON answers](docs/workflows.md#json-answers)
- **JSON tools - `type: json`, `json/repair`.** Repairs almost-valid JSON as a
  step of its own (a repair changes data, so the run shows what it changed):
  trailing commas, single quotes, comments, `True` / `None`, unquoted keys,
  line breaks and quotes inside texts. Result `{json, repaired, changes}`,
  each change with its line. Refused, not retried: a truncated answer,
  prose, several JSON values, a bare word - whatever a repair would have to
  make up. Python: `gz.repair_json(text)`. [json](docs/handlers/json.md)
- **`json/validate` - data checked against a JSON Schema** (draft 2020-12,
  `$defs` / `$ref`): the second stage of checking a model's answer, whether
  it has the fields and values it should. Messages say where and what
  (`steps: at least 2 items, has 1`). Not valid: the task fails, or with
  `on_invalid: keep` completes with `{valid: false, errors}` for the workflow
  to decide. A schema that is not valid is refused at submit. Python:
  `gz.validate_json(data, schema)` - a dict or a pydantic class. New
  dependency: `jsonschema`.

### Fixed

- **A map over a chain of tasks counted its tasks as items** - the history
  said "map answer: 4 item(s)" for 2 items of draft + polish. The commit's
  cause now says `items: 2, tasks: 4` (`tasks` only when an item is several
  tasks), the UI "2 items, 4 tasks".

- **A definition the loader could not check was lost, not refused.** An error
  while checking it (beyond the known validation errors) was taken for a
  passing problem: retried five times, moved to the dead-letter queue, the
  run left "submitted" for good - without an error, a name, or a place in
  the UI's lists; `run()` waited until its timeout. Whatever goes wrong while
  transforming and checking a definition now refuses the run, with the
  reason kept (failed, listed, with a report).
- **A submitted run is listed at once** - with its name, status
  "submitted", the time counting up - not only once the loader has taken it:
  a run the loader had not loaded (busy, stuck, down) was in no list.
- **A loop in a map body and a task in that loop's body with the same name**
  were not caught: both became one instance name and the loop broke ("needs
  exactly one final task, it has 2") - the error above. Now refused: "body
  task 'review' - the name is used in its body already".

- **Tasks could not be added to a run whose loop had started** - `POST
  /workflows/{id}/tasks` was refused with "Task next#2: uses ${next#1} but
  does not depend on 'next#1'", so an agent loop could not be extended from
  outside while it ran. To check a loop's body, the validation builds a first
  round of it - in a running run beside the real rounds, with the same names
  (`step#1`), and references resolved to the one a task did not depend on.
  The run's own rounds are now left out of that check. (Maps were not
  affected; a test guards them too.)

## 0.4.0

The web UI, reworked page by page: *Results* is the start page (every run's
result at a glance), runs, tasks and agents are lists whose rows open in
place, a result shows as text or as a tree with copy and open-in-tab, the
Agents tab and page show every model call and agent program, and *System*
holds the workers, Redis and the archive (folder or S3) and the logs. Every
run has a result and a report (`result:`, `GET /workflows/{id}/report`).
**From this version Gleitzeit is licensed under the PolyForm Noncommercial
License 1.0.0** (it was MIT) - see *License* below.

### License

- **From 0.4.0, Gleitzeit is licensed under the PolyForm Noncommercial
  License 1.0.0** (it was MIT). Free for personal use - research,
  experiments, study, hobby projects - and for noncommercial organisations
  (universities, public research, charities, public health and safety,
  government); commercial use needs a commercial license, on request via
  GitHub (README, *License*). Versions up to 0.3.2 remain MIT. The package
  metadata names the license as `PolyForm-Noncommercial-1.0.0` (SPDX) and
  ships the LICENSE file.

### Added

- **A run's result and its report.** `result:` in a definition says what the
  run returns (`${task}`, `${task.field}`, or a mapping); without it, the
  leaves. Every run has a report - definition as submitted, result, outcome,
  errors, every task, the history (verified), lineage - computed from the run,
  live or archived: `GET /workflows/{id}/report` (JSON or `?format=markdown`),
  `gleitzeit report <id>`, `run.report` / `run.report_markdown()`. In Python,
  what the workflow function returns becomes `result:`. A run refused by
  validation keeps the definition it was submitted with, and its report says
  why it was refused. In the UI the workflow page shows the Result and the
  Definition (it showed neither). docs/features/reports.md.

- **A large result in full.** `GET /workflows/{id}/result` gives the run's
  result whole (the report has a preview above 64 KB; `?raw=true` only the
  value, to open or save). In the UI: *Show all* below a preview, and *Open in
  tab* - also for a single task (`/tasks/<id>/result`).

- **Results** - a page of its own, first in the navigation: the newest
  finished runs with a one-line preview of their result (or why there is
  none), its size, when it finished ("3 seconds ago", kept current; the
  exact time on hover - also in the workflow and task lists); a row opens the whole result in place
  (text / tree, expand, copy, open in a tab). Search, test runs hidden,
  chips. The previews come from `GET /workflows/{id}/result?preview=N` -
  the list never loads a large result whole. It is the start page (`/`,
  after logging in, the brand link).

- **A new workflow page and list** (`/workflows`, `/workflows/<id>`): name,
  status and actions at the top, the errors of a failed run first, tabs for
  result, tasks (map and loop instances folded), timeline, definition,
  history, logs and the report; one time format. The list: one search box,
  status chips, and each run opens in place (+ / −) into that view - several
  at once; ↗ opens the full page. They replace the old workflow pages
  (`/runs/...`, where they were compared, redirects).

- **The workflow list shows Duration and Started** (like the task list); a
  running run's duration counts up. The run list entries (`GET
  /workflows/list`) carry `started_at`, `finished_at`, `duration_s` - one rule
  with the report (`core/run_times.py`); archived runs too (older archive
  summaries: from their tasks).

- **The workflow and result lists hide test runs on the server**
  (`GET /workflows/list` has `exclude_label`): hidden in the browser among
  the newest 1000, they pushed the other runs out - after a test suite run
  the lists showed 13 of 124 runs.

- **A new task page**, in the style of the workflow page: status, the run it
  belongs to (and its place in a map or loop), what went wrong, tabs Result /
  Input / Attempts / Definition / Events / Logs; Retry, Replay task, Replay run
  from here (for a map or loop instance: from its map or loop). New
  `GET /tasks/{id}/definition`.

- **Tasks open in place** on the workflow page: a row of the Tasks tab opens
  the task's page inside the list (`+` / `−`, or a click on the row); a task
  name in the Timeline or the error panel opens it there - an instance with
  its map or loop opened first.

- **The task list is new** - like the workflow list: search (task, run, id),
  status chips, the test suite's runs hidden unless asked, a row opens the task
  in place; each task with its run, type, duration and start (the same way
  the report counts them). `GET /tasks/list` has `exclude_label`, and every
  task its run's `labels`, `finished_at` and `duration_s`.

- **From a task to its run in the list**: the run link of a task (task page,
  task list) opens the workflow list with that run opened in it
  (`/workflows?open=<id>`); the run and task pages have a link back to their
  list.

- **Agents** - a tab on the run page (when a run has agents): every model
  call and agent program (`claude`, `codex`, ... run by a shell task, also
  through `sh -c`) with model, prompt or conversation, answer, tokens, tool
  calls, where it sits and who used it; agent loops round by round (decision
  -> tool -> result); tasks added while the run ran, with their author.
  Derived from what the run recorded, nothing stored; what counts as an agent
  is configurable (`agents:` in gleitzeit.yaml - methods, programs, name
  patterns). `GET /workflows/{id}/agents`. docs/features/agents.md.

- **An Agents page** in the navigation: the agent calls of the newest runs
  (the same rules) - agent, run, via, model, status, duration, tokens,
  started; a summary line (calls, failed, tokens, models); search, chips, a
  row opens the agent in place. `GET /tasks/list?agents=true`,
  `GET /tasks/{id}/agent`. Archive summaries keep method, program and model
  per task, so archived runs' agents are found too.

- **The System page is new** - slim, three tabs: *Overview* (lights for API,
  Redis, workers, archive, Ollama with its models; the last 24 hours: runs,
  tasks, agent calls, tokens, failures; the host's CPU, memory, disk),
  *Workers* (each registered worker with its process: running or gone, CPU,
  memory, shards, started; a row opens host, pid, its log entries) and
  *Storage* (Redis: memory, keys, clients, persistence; the archive - folder
  or S3 -: reachable, archived runs, blobs and run histories with count and
  size, retention, backup). `GET /system/overview`, `GET /system/storage`.
  The old page (handlers, processes, metrics) is gone; its addresses lead
  here. *Logs* is the System page's fourth tab now (out of the top bar;
  `/logs` leads there); a worker's "entries in Logs" opens it searched for
  that worker.

- **The Logs page is new**, in the style of the other lists: levels as chips
  (All = errors, warnings and info; Debug on its own), one line per entry -
  time, level, component, message, the run by name and the task (links); a
  row opens the whole message, stack trace, metadata and ids; search; test
  runs hidden unless asked - on the server (`GET /system/logs` has
  `exclude_label`), since they make up most entries; *Load older*. Each log
  entry from the API names its run (`workflow_name`). Switching levels
  quickly no longer shows a slower earlier answer.

- **Long views stay short.** A long result (run and task) is shown at a set
  height and scrolls inside; a slim header strip on top says what it holds
  (where the result comes from, its kind and size, "Answer") and carries the
  icons - text / tree, expand / collapse, copy (the whole value, also of a
  large result shown as a preview), open in its own tab; it stays in sight
  while the result is scrolled. Copying also works where the browser has no clipboard API
  (plain http to another host).

- **A result in its own tab, formatted** (`/workflows/<id>/result/view`,
  `/tasks/<id>/result/view`): highlighted JSON - a text that is itself JSON
  formatted too - as tall as the window, quick for large values (only the
  lines in sight are drawn). JSON also as a **tree**, like a browser's
  console: + / - per object and list, closed a short preview
  (`{de: "…", region: Array(1), …}`), children built when opened, long lists
  in steps of 200; on hover the path as a reference writes it
  (`procedures.0.region`) and a copy icon for that part. At the start one
  whole example is open: an object opens all its entries, a list its first
  (the others show their preview) - at most 400 lines.

- **The same icons on every result**: on the run and task pages text / tree,
  expand / collapse, copy, open in a tab; on the result page text / tree,
  copy, raw. Text and tree are two icons side by side, the one shown
  highlighted. Text first; a tree chosen in one place is the view everywhere
  (kept in the browser). A text that is itself JSON gets the tree too. Logs, the timeline and
  a task's events scroll in their own box, the header stays.

- **JSON is highlighted everywhere in the UI** - task configuration, input,
  result and errors, log details, both workflow pages (keys and values in
  their own colours, line numbers, full length). JSON inside a text - an
  agent's `stdout` with a ```json block - is shown as JSON below the raw text.

- **Lists read faster**: Results shows each run's status; times, sizes,
  durations and tokens are gray and smaller; short formats everywhere -
  durations `0.4s`, `13s`, `2m 1s`, `1h 3m`, times `12s ago`, `5m ago`,
  `3h ago`, `3d ago`, sizes `295 B`, `16 KB`. A result's icons take their own
  line above it (they covered the first line); in the tree a key keeps its
  width beside a long value (it was squeezed to one letter per line).

- **Labels on runs.** `labels` at submit (`client.submit_workflow(...,
  labels=[...])`; the client adds those in `GLEITZEIT_LABELS`), kept with the
  run, in the run list and the report, inherited by replays. The test suite
  labels its runs `test`; the new run list hides them unless "Show test runs"
  is ticked - they were most of the list.

- **Embeddings report the model's exact version.** `ollama/embeddings` with
  `input` (`gz.embed`) returns `model_digest` - asked from the same Ollama
  that embedded; `null` when it cannot be found out (the embedding still
  succeeds).

- **examples/rag_simple.py** - RAG in a few lines, before the full
  example.

### Removed

- **The UI's submit page.** Workflows are submitted with `gleitzeit submit`,
  the Python API or `POST /workflows/submit`; checked without submitting with
  `POST /workflows/validate` (a refused run's report says why, too). The start
  page is the workflow list.

### Fixed

- **Events did not say which task they belong to** - the events route dropped
  the `task_id` every stored event has; they carry `task_id` and `task_name`
  now.

- **Log times were off by the machine's UTC offset** (an hour early in Central
  Europe; the UI showed 8:44 for an event at 9:44). `datetime.utcnow().timestamp()`
  reads UTC as local time; the same in the run-status and replay indexes
  (order only). Now `time.time()`; a test keeps the pattern out.

- **The report's "definition as submitted"** was the loaded form converted
  back (`protocol: shell/v1` where the workflow said `type: shell`); it is the
  history's v0 object now - exactly what was submitted.

### Changed

- **examples/rag.py**:
  - an empty docs folder says so (it failed with an IndexError); the index
    run checks that every batch was embedded, by one model in one version,
    with one vector size; two index runs write their own temporary files;
  - the model's version is compared, not only its name: an index built with
    another version of the embedding model is refused - or the result says
    the version is unknown;
  - the answer's citations are checked (plain Python): each [n] must name a
    piece of evidence;
  - three separate signals: `grounded` (a model's assessment),
    `citations_valid` (checked), `evidence_complete` (every passage found was
    read) - none implies another.

## 0.3.2

Fixes (each reproduced, then fixed with a test): the token file, the
archive's ref and clean-up, process
groups, `retry:` values; a nested map over the outer element; no WebSocket
log noise; a shipped configuration without settings that did nothing. The RAG
example checks every quote against its source and records the index's
lineage.

**Upgrading:**
- `retry:` values are checked at submit: a workflow with e.g. `delay: "ten"`,
  `jitter: "yes"` or both `max_attempts` and `max_retries` is refused (it used
  to be accepted and broke or changed the retry at run time).
- Settings removed from the shipped gleitzeit.yaml did nothing before either;
  a file of your own that has them still works. If a worker sets
  `enabled_task_types`, remove it (docs/configuration.md).
- The archive clean-up deletes unreferenced data one pass (a day) later.

### Fixed

- **`retry:` values were not checked.** Only `max_attempts` and `backoff`
  were; `delay: "ten"`, a negative `max_delay`, `jitter: "yes"` or
  `max_attempts` together with `max_retries` were accepted - and broke or
  silently changed the retry at run time. They are errors at submit now, as
  docs/features/retries.md already said.
- **Processes starting together could fail on the token file.** The API
  token file was created empty and written after; a process starting at that
  moment (the API, the UI, a second `gleitzeit serve`) failed with "Token
  file exists but is empty" - reproduced in 3 of 10 rounds of 40 processes.
  The file now appears with its token in one step.
- **The archived ref could move back.** Moving a run's ref in the archive
  (the external copy of its history's head) read, checked and wrote in
  separate steps; two updates at once - an archive worker per machine, or a
  backup next to the run being archived - could both read the old version,
  and the older write landed last. A lock per run (in Redis) makes it one
  step.
- **The archive's clean-up could delete the data of a run being archived.**
  Archiving writes a run's blobs first and its manifest last; a clean-up
  pass in between (with several machines: another node's archive worker) saw
  the blobs unreferenced and deleted them - the run was archived without its
  data and removed from Redis. The sweep now takes two passes: what a pass
  finds unreferenced is deleted by the next one, if still unreferenced.
  Unreferenced data is therefore removed a day later than before.
- **Stopping a worker that had already exited could kill another process
  group.** `gleitzeit serve` signals a worker's whole process group (to reach
  its children). For a worker that had exited, it signalled the group of its
  old PID - which may belong to another process by then, e.g. another worker
  (each leads its own group). Now a group is only signalled while the PID is
  free - then it holds only the worker's leftovers.
- **A nested map over the outer element** (`map: ${item}` or
  `map: ${item.field}` in a map's body) was refused at submit with a
  misleading message ("add depends_on: [item]"). It works now; at the top
  level the message says that `${item}` is only defined in a map's body.
- **Every closed browser tab logged an ERROR** in the API ("Error processing
  WebSocket message: (1000, ...)" - code 1000 is a normal close). A client
  closing is logged at debug level now; a message that is not JSON is
  answered with an error and the connection stays (it used to end it).
- **The shipped gleitzeit.yaml had settings that did nothing** - some
  suggesting features that do not exist (`monitoring.auto_scale.enabled:
  true`, `security.cors`, Redis health and shutdown behaviour, log sampling).
  Removed; docs/configuration.md lists them. `enabled_task_types` was shown as
  an example although a worker with it fails the task types it lacks (tasks
  are not routed by type) - the example is gone, a worker with it warns at
  start, and the docs say not to use it.
- **The Claude reflection examples (04, 08) let the model decide** whether to
  keep the text ("if approved, return it unchanged"). The workflow decides now
  - a verdict task, then keep or revise (routed) - as the local versions do.
- `restart_process` (process manager) restarted a process without the
  environment and working directory it was started with (unused by Gleitzeit
  itself - workers are restarted with their full settings).

### Changed

- **examples/rag.py - auditable hybrid RAG** (after a review):
  - every quote the model gives as evidence is checked against its passage
    (plain Python, no model); only quotes found there become evidence, with
    their position in the passage - invented ones are listed, failed evidence
    tasks too;
  - the index records the run that built it, the embedding model's digest
    and a SHA-256 per passage; it is replaced in one step;
  - a long section is split into parts at paragraphs instead of cut off;
  - search: a passage without a word of the question no longer gets a
    keyword rank (it did, in file order - a small boost for the first
    files); a broken index (no passages, vectors missing, other dimensions)
    is refused;
  - named "auditable hybrid RAG": its steps are fixed - the model does not
    decide when or what to search (that is gz.agent with search as a tool).
  - tests for its plain-Python steps (tests/test_example_rag.py).

## 0.3.1

Examples and fixes: audit and replay end to end, a debate, a supervisor with
specialist agents and RAG with embeddings and citations (examples/
11-14, all with a local model); batch embeddings (`gz.embed`). Fixed: text
such as `${...}` inside data - a document, a model's answer - was resolved as
a reference; the voting example was not a vote. A design proposal for 0.4.0
(search as a task) is not part of this release.

**Upgrading:** what a reference puts in - a result, a map item, a loop's
`${previous}` - is now always passed on as text: `${...}` inside it is no
longer resolved. A workflow that relied on that (references hidden in data)
writes them in the workflow instead. The author's own references, also in a
literal map list or a loop's literal `start`, work as before.

### Added

- **Batch embeddings.** `ollama/embeddings` takes `input` - a text or a list
  of texts - and embeds them all in one call (Ollama's `/api/embed`; result
  `embeddings`, one normalised vector per text). `prompt` keeps the older
  one-text call. In Python: `gz.embed(texts, model)`.

- **examples/audit_and_replay.py** - a run, its verified history,
  one prompt changed and replayed (only that step runs again, the rest is
  reused), and both runs compared task by task.
- **examples/debate.py** - two agents argue opposite sides over
  several rounds, a judge returns a structured verdict.
- **examples/supervisor.py** - a supervisor agent delegates to
  specialist agents (its tools) until it can recommend.
- **examples/rag.py** - agentic RAG over Gleitzeit's docs: an
  `index` workflow embeds the passages in parallel batches and records the
  index's hash; an `ask` workflow embeds the question, searches (hybrid: embeddings and BM25,
  fused by rank), quotes
  evidence per passage in parallel, answers with citations and checks the
  grounding. Each answer can be traced to the index it used.

### Fixed

- **Text in data was resolved as a reference.** A map item, a loop's
  `${previous}` or a result put into longer text that contained `${...}` (a
  document mentioning `${workflow.id}`, a model's answer) was resolved like a
  reference the author wrote: a map over such documents failed ("Cannot
  resolve ${workflow.x}"), and `${some_task}` in a model's answer could pull
  another task's result into a prompt. What a reference puts in is now data,
  passed on as text. The author's own references - also in a literal map list
  or a loop's literal `start` - work as before.
- **The voting example was not a vote.** It waited for the first two of three
  judgements (`{min_succeeded: 2}`) and called that a majority - if the two
  disagreed there was no decision. It now waits for all judgements
  (`all_done`) and decides by a strict majority of all judges, or reports
  that there is none. docs/patterns/join_rules.md explains quorum, consensus
  and voting.
- README and Python doc examples use named functions with `name=` instead of
  lambdas - the run's history then reads `fun_fact[0]`, `draft[0]`, ...

### Docs

- Install: how to get a Redis (macOS, Debian / Ubuntu, Docker) in the README
  and getting-started.
- Python tasks: packages a task imports must be installed where the workers
  run (an example, and the error when they are not).
- Larger systems than three nesting levels: several workflows run by a short
  script (docs/patterns/map.md).
- README: the `openai` task type in the overview.

## 0.3.0

Agents and models: an agent loop in Python (`gz.agent`) with native tool
calling, an OpenAI-compatible handler for Gemini / Gemma, OpenAI, vLLM and
others, the planner pattern, and every agentic example also for a local
model. A loop with branches in its body - the shape of an agent loop - no
longer skips itself. The README and the Python API doc are reworked.

**Upgrading:** a validation task's `on_failure` other than `skip`, `block`,
`fail` or `continue` is an error at submit (a typo let the dependents run).
Every LLM result has its text in `.response` (Ollama and vLLM chat results
gained it; `.message` / `.text` are still there). `examples/07_planner`
is now plan + map; the example that adds tasks at run time is
`09_dynamic_planner`.

### Added

- examples/08_answer_and_review (YAML and Python): per question a draft,
  then critique and revise until approved - several steps and a loop per map item.
- **Planner pattern** (docs/patterns/planner.md): an agent decides the
  subtasks, a worker per subtask - as a plan task plus a map, fully declared
  and validated at submit; subtasks of different kinds through routing inside
  the map body (`gz.when` inside `gz.map`, tested now). examples/
  07_planner is this pattern (YAML and Python); the example that adds tasks at
  run time is now 09_dynamic_planner - for when the agent must change the
  graph itself.

- **`gz.agent(decide, tools=[...])`** - an agent loop in Python
  (docs/patterns/agent.md): each round the model picks a tool (or answers),
  the tool runs as its own task, its result goes into the next round's state.
  Tools are task functions, described to the model by their docstrings. An
  invalid reply, an unknown tool or a failing tool becomes a recorded step the
  model sees - the agent goes on. It builds the same graph as
  examples/yaml/agent_loop.yaml (YAML; 10_agent_loop.py with gz.agent).

- Local-model examples: examples/yaml/ - a twin of every agentic
  example for Ollama (`qwen3.5:4b`); examples/local_models.py - all
  patterns in Python, dynamic planner included (`--model`). Their reflection
  loops decide "approved?" in the workflow, not in the model.
- **OpenAI-compatible handler (`type: openai`)** for any service that speaks
  the OpenAI chat API - Gemini / Gemma 4 (Google AI Studio), OpenAI, vLLM, LM
  Studio, ... Services are named endpoints in gleitzeit.yaml
  (`handlers.openai.config.endpoints` - none is preconfigured);
  keys come from the worker's environment or a key file, never from a task,
  so they stay out of the run history. Results have `.response` and
  `.message` (with `tool_calls`), Gemma's `<thought>` blocks removed; 429 and
  5xx are retried. In Python `gz.openai(prompt, model, endpoint=, tools=)`.
  examples/gemma.py runs the agentic patterns with Gemma 4 (with a
  `gemini` endpoint configured).
- Every LLM result has its text in `.response`: Ollama and vLLM chat results
  (and vLLM completions) had only `.message` / `.text`.
- **Native tool calling for agents.** Ollama chat tasks take `tools`;
  `gz.ollama(prompt, model, tools=[...])` sends task functions as tools
  (`gz.tool_specs`: name, docstring, first parameter) and `gz.agent` reads the
  model's `tool_calls` - a chat reply without one is the answer. With
  qwen3.5:4b the agent example answered 5 of 5 times correctly this way,
  against 1 of 5 with JSON written as text. The local agent examples use it.
- Ollama tasks take `format` (`json` or a JSON schema): the model answers
  valid JSON.
- `gz.agent` reads the reply from any model task's result: `stdout` (CLI),
  `response` (Ollama), `message.content` (chat), `text`, `content`.

- examples/claude_code_review.py: a code review with Claude Code - one
  session per file, in parallel, allowed only to read (`--tools
  Read,Grep,Glob`), then a summary. The README and the Python API doc show
  Claude Code as a task (`claude -p` through `gz.shell`).

### Fixed

- A task name with a trailing newline (`"build\n"`) passed the name check
  (`$` matches before a final newline) - found by the Claude Code review
  example.
- `gz.first` / `gz.quorum` over a lambda named their tasks `first_<lambda>` -
  not a valid name, the workflow was refused; they are named `first` /
  `quorum` now. `run["task"]` / `run.result` of a run refused before any
  task ran raised a KeyError; it raises TaskFailed with the run's error.
- **A loop with branches in its body was skipped.** A loop waited for every
  task of its iteration, so a branch not taken (a skipped tool in an agent
  loop) skipped the whole loop. It now waits for the iteration's final task -
  as a map waits for each item's - and `until` still sees all body tasks.
- A validation task's `on_failure` was not checked: a typo (`skp`) let its
  dependents run, as `continue` does. Values other than `skip`, `block`,
  `fail` and `continue` are now an error at submit, with a suggestion.

## 0.2.0

Consistent documentation, checked against the code (and by a test), and the
bugs found on the way: the validation gate now skips what it disables, workers on several
machines no longer share consumer names, workers use the whole Redis URL
(password, database, TLS), waits end for every final status. Workflows as
Python functions take several tasks per map element, and maps and loops nest.

**Upgrading:** validation is strict now - an unknown field, a duplicate task
name, a workflow without `name:`, unknown keys in `retry:` or a `timeout`
outside 1-3600 s are errors at submit (they were ignored or failed later).
Worker ids gained the machine (`timer-0@<host>`). Removed commands:
`gleitzeit worker start`, `scale`, `admin`, `clean --volumes/--images`.

### Added

- **Python API: several tasks per map element, and nesting.** `gz.map(fn,
  items)` takes any function adding tasks for one element (`research(q)` ->
  `write(notes)`), including a `gz.loop` or `gz.map` - a map with a body;
  `gz.loop` bodies may hold maps and loops (up to 3 levels).
- `gz.item` - a map's element in Python (it was documented but missing).
- `GLEITZEIT_NODE_ID`: this machine's name in worker ids (default: the host
  name).
- **Documentation rewritten** and checked against the code: an index
  (docs/README.md), a workflow definition reference (docs/workflows.md), the
  CLI, the HTTP API and configuration (docs/cli.md, api.md,
  configuration.md), branching (docs/patterns/branching.md), events, one page
  per handler, and a new architecture overview. Outdated analyses were
  removed from the published docs. A test (tests/test_docs.py) keeps links, workflow
  snippets and examples valid.

### Changed

- **Validation is strict about fields.** A field that is not part of a task
  or workflow is an error, with a suggestion (`depend_on` -> did you mean
  `depends_on`?) - it used to be dropped silently, so a typo removed a
  dependency. Two tasks with the same name are an error (`depends_on` bound to
  the last one). A `timeout` outside 1-3600 s is refused at submit (it failed
  at dispatch).
- **Worker ids name the machine:** `task_execution-0@<node>`. They are the
  Redis consumer names; on two machines sharing a Redis the same names let
  one machine re-run messages the other was still processing (a worker
  re-reads its own pending messages). `gleitzeit worker stop timer-0` still
  works while only one machine has a `timer-0`.
- A task's timeout without `timeout:` is its handler's configured default
  (`handlers.python.config.default_timeout`, `handlers.ollama.config.timeout`,
  ...), else 300 s. The loader wrote 300 always, so configured defaults never
  applied.
- Removed: `gleitzeit worker start` (it failed at once, and its workers would
  have used other consumer groups - use `gleitzeit serve --workers-only`), and
  the readers of four streams nothing writes (`task:retry`, `workflow:reload`,
  `retry:check`, `retry:configure`).
- Removed: `gleitzeit scale` (it scaled worker containers of an old Docker
  layout; one `serve` - or one container running it - starts all workers: set
  `count` in gleitzeit.yaml), `gleitzeit admin clear-streams` and `admin
  metrics` (they looked for keys without the `{shard:N}:` prefix and found
  nothing - use `GET /system/queues`, `GET /system/metrics`), `gleitzeit
  clean --volumes` /
  `--images` (an old layout too; use `docker compose down -v`), and the
  placeholder `GET /system/audit/logs` with the client's `get_audit_logs()`.

### Fixed

- **`validation/gate` never skipped anything.** Its rules' `disable_tasks`
  were checked only for an invalid result, and a gate is always valid - every
  gated task ran. Tasks that depend on a gate and are disabled by it are now
  skipped.
- **Waiting for a run could hang:** `wait_for_workflow_async` (and the
  "callback when done" pattern) never returned for a run that was cancelled,
  or that had already ended `completed_with_skips` /
  `completed_with_failures` before it subscribed.
- **HTTP `rate_limit: N` allowed about N*N requests per second** (a semaphore
  of N slots, each held 1/N s); requests now start 1/N s apart.
- Archiving left a map's or loop's once-guards (`tasks:expanded`,
  `tasks:loop_steps`, `tasks:collected`) in Redis.
- Archiving left a run's retry-budget refill key in Redis.
- **A map nested in a map body never finished** when it was not the body's
  last task: its instances inherited the collector's "not the item's final
  task" mark and were not counted.
- A failed `validation/assert` (or an invalid condition) was retried 3 times;
  it now fails at once (`[TASK_VALIDATION_FAILED]`).
- HTTP: a status outside `expected_status` was retried even when it was a
  4xx; it is now reported as `HTTP <status> from <url>` and decided like any
  HTTP status (4xx fails at once, 5xx is retried).
- Ollama / vLLM: with the circuit breaker open, a task raised an internal
  error instead of failing with `[PROVIDER_NOT_AVAILABLE]` (retried later).
- `retry: {jitter: false}` was ignored. Keys and values inside `retry:` are
  checked at submit (`max_atempts` -> did you mean `max_attempts`?).
- A fractional `timeout` was cut off (2.5 -> 2); it is rounded up. A
  workflow without `name:` is an error (it became `unnamed`).
- The shipped configs had settings nothing reads: `handlers.http.config`
  (`allowed_hosts` did not restrict anything), `default_model` (`model` is a
  required parameter), the Ollama `circuit_breaker.enabled` (always on).
- The shipped configs set per-worker handler timeouts
  (`workers: - task_execution: handler_configs: python/v1: default_timeout`)
  that never applied - a task's timeout is decided when its workflow loads,
  from the global `handlers:` section. Removed from the configs.
- `gz.loop(lambda prev: ...)` was named `<lambda>` - not a valid task name;
  such loops (and maps) are now named `loop` / `map`.
- Names of tasks deep inside bodies were not reserved for auto-naming: a
  later task could get the same name (the loader refused the workflow).
- The API put `workflow_id` into the submitted definition (unused).
- examples/vllm_task.py read `task['id']` (KeyError; it is `task['name']`).
- **Workers ignored most of the Redis URL.** They connected to its host and
  port only - user, password, database and `rediss://` (TLS) were dropped, so
  a Redis with a password, another database than 0 or TLS could not be used.
  Workers, API, UI, the Loki exporter and the Redis monitor now use the whole
  URL `serve` was given (the last two used the configuration file's).
- **`serve --port-offset` was added twice** (the services listened on
  port + 2N, the printed URLs said + N), and `serve` ignored the API and UI
  ports and hosts of the configuration file (`extra` of the `api` / `ui`
  workers) although its help said "from config". Options win, then the file,
  then 8000 / 8004; the offset is added once.
- `GET /health/ready` answered 200 with a JSON list when Redis was down; it is
  now HTTP 503 `{"ready": false}`.
- **A cancelled task left no event.** `POST /tasks/{id}/cancel`, a cancelled
  run and `cancel_remaining` now record `task:cancelled` in the run's events
  (only validation blocks did).
- `GLEITZEIT_ARCHIVE_PATH` was ignored whenever the configuration set
  `archive.path` (the shipped one does). Like the other `GLEITZEIT_*`
  variables it now overrides the file; an empty variable counts as not set
  (also for `GLEITZEIT_S3_*`).
- Client: `watch_multiple_workflows` counted a cancelled run, or one that had
  ended before it subscribed, as timed out; `wait_for_task_ws` ended only on
  `task:completed` / `task:failed` (a cancelled, skipped or blocked task ran
  into the timeout). Both now also check the status, like
  `wait_for_workflow_async`.
- `event_types` of `GET /workflows/{id}/events` (and
  `get_workflow_events_history`) matched only one spelling: `task:completed`
  missed the `task_completed` entries made from a task's state. Both match.
- `gleitzeit submit --wait` and `gleitzeit workflow status` did not print the
  error of a run whose definition was invalid (failed, no tasks); they do.
- `gleitzeit logs` in Docker mode looked for a `docker-compose-proper.yml`
  that does not exist; it now shows `docker compose logs` of the compose
  project `gleitzeit`. `gleitzeit worker ...` reads `REDIS_URL` too.
- Docstrings: own pending messages are re-read continuously (skipping those
  in flight), not "between batches"; add_tasks and the graph use task names,
  not ids; event names use `:` (`workflow:completed`).

## 0.1.3

Several tasks per map item, maps and loops nested inside each other (up to 3
levels), and an audit trail that says where every node sits and what
triggered it. Fixes a race that could complete a map early with `[]`, and
workers no longer hold fast tasks behind a slow one.

### Fixed

- **A slow task held up others.** Workers read a batch of up to 10 messages,
  ran them concurrently and read the next batch only when *all* were done -
  one long task (an LLM call) blocked every task behind it while the other
  slots were idle. Workers now keep up to `max_concurrent` messages running
  and take a new one as soon as a slot is free; re-processing their own
  pending messages leaves the ones running alone (they would have run
  twice). A four-step chain next to two 8-second tasks: 8.8 s -> under 5 s;
  a map of 1000 items is collected 0.1 s after its last item (was 5.5 s).
- **A map could be collected early, as `[]`.** When two of a map's
  dependencies completed at the same moment, one DependencyWorker expanded
  the map while another saw it "expanded" with no instances committed yet -
  an empty join is met - and completed it with `[]`; its dependents ran
  without its result. An expanded map / loop without instances now waits.
- A crash between "expand / step / collect once" and doing it left the
  guard set: the redelivered message skipped it and the map or loop waited
  forever. The guard is released when the work fails.

### Added

- **Nesting:** maps and loops inside map bodies and loop bodies, up to 3
  levels - a loop per item (`grow[0]#2`), a map per iteration (`fan#2[1]`),
  a loop in a loop (`inc#1#3`). Each level keeps its own `${item}` /
  `${previous}` / `${iteration}`; a nested loop's `until` uses the names as
  written; inputs from the same item / iteration appear under the written
  name (`inputs["fan"]`). Every node's `scope` lists all levels; a failure
  deep inside a tolerant map's item stays in that item. The first instance
  of every level is validated at submit.

- **Several tasks per map item:** `map:` with `tasks:` (a body) instead of
  one task - `research[0]` -> `write[0]`, ... per item; the item's result is
  the body's final task's; the map waits for the items' final tasks. With a
  tolerant join a failure or cancel inside an item stays in the item (what it
  blocks or cancels there is absorbed too): the item is `None`, the run
  continues. Body task names are unique across the run (validated), item 0
  is validated as the graph it will be; replay converts map bodies.
- **The audit trail records where every node belongs:** map and loop
  instances carry a `scope` (outermost first: `[{"kind": "loop", "task":
  "improve", "iteration": 2}]`) as part of their content-addressed node, and
  every map/loop commit's cause names the task whose completion triggered it
  (`"after": "revise#1"`) - why a node exists is answered by the history
  alone. Shown in `GET /workflows/{id}/graph`.

## 0.1.2

Workflows as Python functions that read like the patterns they implement -
`gz.map`, `gz.loop`, `gz.first`, `gz.quorum`, `gz.all`, `gz.approval`,
`gz.when` - and maps that scale (1000 items: 68 s -> 9 s).

**Changed (Python API):** `task.map(...)` and `map=` on the task helpers are
replaced by `gz.map(fn, items)`.

### Changed

- **Python API: `gz.map` and `gz.loop` as functions** (`import gleitzeit as
  gz`): `gz.map(fn, items)` - `fn` a `@gz.task` or any function adding one
  task (e.g. a lambda around `gz.shell`); replaces `task.map(...)` and
  `map=` on the task helpers. `gz.loop(review, start=..., until=...)` also
  takes a single task as its body. A workflow function's `return` value is
  `run.result`.
- **Combinators** for common multi-agent patterns: `gz.first` (a race - the
  first result, the others stopped), `gz.quorum(n, ...)`, `gz.all(...,
  tolerate=True)`, `gz.approval(signal)` (wait for a person), `gz.when(condition,
  value, then=, otherwise=)` (decided at run time). Each is built from map,
  join rules, validation and signals. Validation tasks also take a whole
  result as `context` (its fields by name, the whole as `value`).
- `max_items` is optional: default 100 (YAML and Python); more items fail the
  map with a hint.
- In a loop's `until`, the fields of the iteration's result can be used
  directly (`approved == True`).

### Fixed

- **Large maps were quadratic.** After every task completion the
  DependencyWorker read the status of every task of the run (to see whether
  the run's status changes) and parsed the run's graph several times. A map
  of 1000 near-empty items took 68 s (63 s DependencyWorker CPU, 1.1 million
  Redis commands); now 9 s (7.6 s, 80 000). The status is only recomputed
  when the in-flight counters say it can change; the parsed graph is kept per
  run while its HEAD is unchanged; dependents are indexed.
  `scripts/bench_map.py` measures it.

## 0.1.1

Agentic patterns: a planner can extend its own run, people approve steps from
outside, seven tested multi-agent examples - and map, loops and join rules in
the Python API.

**Breaking:** a task is named with `name:` only. `id:` is an error now
(`write name: fetch`); with both on one task, `id` was the name and `name` a
label - move the label to `description`. Python API: `name=` instead of `id=`.

### Changed

- **A task has one name: `name:`** (breaking). It is what `depends_on`,
  `${name.field}`, `inputs["name"]`, the UI and the API use (letters, digits,
  `_`, `-`). `id:` was accepted as well - and with both, `id` named the task
  and `name` was a label. `id:` is now an error with a hint (`write name:
  ...`; a label goes in `description`); a task without a name is an error.
  Python API: `name=` (no `id=`). API: the graph and add-tasks answers say
  `name` (was `key`). Examples, docs, the UI's sample workflows and the tests
  use `name:`; replay (also of a single task, and of workflows with loops)
  submits names.

### Added

- `${workflow.id}` and `${workflow.name}` in task parameters - e.g. for a
  planner task that adds tasks to its own run (`client.add_tasks`).
- **Sending signals from outside**: `POST /workflows/{id}/signals/{name}`
  (payload, sender), `client.send_signal(...)`, `gleitzeit signal send RUN
  NAME --payload '{...}'` - e.g. a person approving a step a `signal/wait`
  task waits for. Kept until a task waits for it. Delivered by the same code
  as `signal/send` tasks (core/signals.py).
- **Map, loops and join rules in the Python API**: `task.map(items,
  max_items=...)`, `map=` with `gleitzeit.item` / `gleitzeit.item_index` on
  any task type, `join=` / `optional=` / `cancel_remaining=` on every task
  (with a tolerant join, a result argument of a task that did not complete is
  `None`), `gleitzeit.loop(body, start=, until=, max_iterations=)`. Map
  results have attribute access too (`run["say"][0].stdout`). See
  docs/PYTHON_API.md.
- **examples/**: seven tested workflows for multi-agent patterns -
  fan-out, race, local voting, reflection loop, router, human approval,
  planner - with the Claude Code CLI and Ollama, and what we learned running
  them.

### Fixed

- Timeout messages named the task by its internal UUID ("Task 09b9... timed
  out"); they name it as written ("Task research_1 timed out after 180s"),
  the UUID stays in the error data.
- `gleitzeit workflow status` always said "No status data available" (it read
  a key nothing writes); `workflow list` scanned the keyspace (random order,
  no archived runs). Both go through the API now: status, times and every
  task with its error; the list newest first, `--status` to filter.
- A key the author set in `inputs` was overwritten by the result of a
  dependency with the same name (`inputs: {plan: "${plan.stdout}"}` with a
  dependency `plan` got the whole result). The author's value is kept.
- `submit --show-result` showed the final tasks of the submitted file - not
  tasks added while the run ran; it uses the graph at its latest version now.
- A run stayed `running` while it waited for a signal (or timer) whenever a
  task after the waiting one had not started yet - "draft -> approval ->
  publish" never showed `waiting`. The run's status now comes from what is in
  flight (one rule for the DependencyWorker and the reconciliation); tasks not
  dispatched yet don't count.

## 0.1.0

Workflows that change while they run - and keep a verifiable record of it.

- **Map** (one task per item) and **loops with a limit** (revise until
  approved, at most N times), on top of
- **a versioned run graph**: every run has an append-only, content-addressed
  history (v0 = the definition as submitted); maps, loop iterations and
  **tasks added to a running workflow** (by an agent or a person) are commits
  with their cause and author, backed up to the archive store within seconds
  and verifiable (`GET /workflows/{id}/history?verify=true`).

Existing workflows run unchanged. Details below.

### Added

- **Loops with a limit**: `loop: {tasks, until, max_iterations, start,
  on_limit}` - the body runs as `critique#1`, `revise#1`, then `#2` ... until
  the condition holds over an iteration's results or the limit is reached;
  `${previous}` and `${iteration}` in the body. Each iteration is a commit in
  the run's history (cause `loop`). See docs/patterns/loop.md.
- **Map**: `map: ${task}` (or a field, or a literal list) and `max_items`
  run one task per item - `${item}`, `${item.field}`, `${item_index}` in
  its parameters - and collect the results in item order. Each expansion is
  a commit in the run's history (cause `map`); the map's join rule applies to
  its items (`all_done`, quorums, `first_succeeded` with `cancel_remaining`).
  See docs/patterns/map.md.
- **A run's history** (core/commits.py): every run gets v0 - its definition
  and tasks as content-addressed objects (sha256 of canonical JSON); the same
  definition has the same address in every run. Commits on top add tasks
  atomically (compare-and-swap on HEAD, only while the run is active; the
  tasks are indexed and counted in the same step). `run_graph` reads the graph
  at HEAD; the archive manifest carries the history; `verify_chain` re-hashes
  it. The DependencyWorker finishes a run only if no tasks were added meanwhile.
- **Adding tasks to a running workflow**: `POST /workflows/{id}/tasks`
  (`client.add_tasks(workflow_id, tasks, author=...)`) - for an agent planning
  the next steps or a person fixing a run without restarting it. The tasks may
  depend on existing ones (by the ids you gave them), run as soon as their
  join rules allow, and are recorded as a commit with the author. Only for a
  running, waiting or scheduled workflow.
- `GET /workflows/{id}/history` (`?verify=true` re-hashes it) and
  `GET /workflows/{id}/graph?version=N` - live and archived runs.
- **History backup**: every commit is copied to the archive store
  (filesystem or S3: `objects/sha256/...`, `refs/runs/<id>.json`) within
  seconds, through an outbox written in the same step as the commit.
  `?verify=true` compares the run's HEAD with the backed-up ref (an external
  copy of the chain head: `in_sync`, `behind`, or `differs` - altered);
  `/system/metrics` shows commits waiting for backup. Archive clean-up keeps
  objects of live runs.
- The workflow page shows the history (when tasks were added) and whether
  it verified. Docs: docs/features/run_history.md.

### Fixed

- Client errors show the server's message (validation errors listed) instead
  of the raw JSON body.

## 0.0.12

Join rules, cancelling single tasks, and groundwork: readiness, completion
and a run's graph each have one implementation now - several bugs came from
copies that had drifted apart.

**Changed behaviour:** cancelling a task (`POST /tasks/{id}/cancel`,
`client.cancel_task`) cancels that task only; the run continues. Use
`POST /workflows/{id}/cancel` to stop a run.

### Added

- **Join rules** (`join:` on a task with dependencies): `all_done`,
  `any_succeeded` (merge after a validation choice), `{min_succeeded: N}`
  (quorum - runs without waiting for the rest), default `all_succeeded` as
  before; `optional: true` for a task whose failure should not fail the run.
  A failure every dependent tolerates is absorbed; the run then ends
  `completed_with_failures`. Tasks with a join get `inputs["_join"]`.
  Resume re-decides blocked merges. See docs/patterns/join_rules.md.
- `join: first_succeeded` and `cancel_remaining: true` (with
  `min_succeeded` / `first_succeeded`): the dependencies still open when the
  join fires are cancelled - the other agents stop.

### Changed

- **Cancelling a task cancels the task only** (`POST /tasks/{id}/cancel`):
  the run continues, the task's dependents follow their join rules
  (cancelled by default), and the run ends `cancelled` once the rest has
  finished - unless the cancel was absorbed. Until 0.0.11 it cancelled the
  whole run; `POST /workflows/{id}/cancel` still does. Cancelled tasks now
  count towards completion, and a completion or failure that arrives after
  the cancel does not overwrite it.

### Fixed

- A task failure and the completion of another task arriving together could
  end the run before the failure was processed, and count the failed task
  twice (`failed_tasks=2`). A failure now counts once the DependencyWorker
  has processed it.
- A firing timer could complete a task that was already blocked or skipped
  (the timer worker's list of final statuses lacked them). Final statuses
  now come from one place (`core/statuses.py`) everywhere - server, client,
  UI.
- `Run.ok` (Python workflows) is true for `completed_with_skips` too - a
  validation skipping a branch is not a failure.
- Resuming a failed workflow ran a task that a validation (`on_failure:
  fail`) had stopped, without evaluating the validation again. All dispatch
  paths now share one readiness rule and one admission (validation check,
  claim).
- Validation messages name the validation as written (`Validation 'check'
  failed`), not by its internal UUID (still in the event data).
- In-flight counters leaked: a timer stayed in `scheduled_tasks`, a signal
  task in `waiting_tasks` after it ended, `signal/send` counted as waiting,
  and resume counted every task as running. One rule now decides the counter
  at dispatch and when the task ends; they return to 0.
- The reconciliation used its own completion rule (completed == total): a run
  with skipped tasks that the DependencyWorker missed would have been failed
  as stalled. It now decides with the DependencyWorker's rule, from the task
  statuses, and finishes it as `completed_with_skips`; runs it finishes are
  archived (they were never added to the archive index); it no longer
  rewrites `completed_tasks`/`failed_tasks` (racing with the DependencyWorker
  could count a task twice).
- `GET /workflows/{id}/tasks/{task}/dependents` found nothing when given a
  task's name (dependencies are stored by id); both dependency endpoints
  accept the name or the id.
- A redelivered final failure (streams deliver at least once, e.g. after a
  worker crash) was counted twice: `failed_tasks` +1 again, `running_tasks`
  negative. Each failure is now counted once.

### Added

- `gleitzeit serve` reports how durable Redis is (append-only file,
  snapshots only, or nothing) - all live state depends on it.

## 0.0.11

- **Fresh installs work again.** FastAPI 0.165.1 (released 3 Dec 2026)
  together with opentelemetry-api 1.46 fails every request with HTTP 500
  (FastAPI calls an OpenTelemetry function with arguments 1.46 made
  keyword-only). `pip install gleitzeit` picks both, so 0.0.8-0.0.10 installed
  today did not serve the API or UI. Gleitzeit now requires
  `opentelemetry-api<1.46`.

## 0.0.10

Bug fixes - cancelling, and waiting for runs with skipped tasks. No new
features; existing workflows behave the same.

### Fixed

- **Cancelling a task** (`POST /tasks/{id}/cancel`, the UI): a running task
  was not stopped - it finished, its dependents ran and the run completed,
  while the API answered "cancelled"; a waiting task (signal, timer) left the
  run hanging. Now the task is cancelled and, as a failed task does, stops its
  run: running tasks of a cancelled run are stopped by their worker (python
  and shell tasks kill their process), a late result or a signal timeout no
  longer overwrites `cancelled`.
- Tasks not dispatched yet were missing from `GET /workflows/{id}/tasks` (and
  the UI) - they are listed as `pending` and can be cancelled.
- A finished run or task can no longer be cancelled (409; a completed run
  could be turned into "cancelled").
- Cancelling a run overwrote `skipped` tasks with `cancelled`.
- Waiting for a run with skipped tasks (`workflow.run()`, `gleitzeit submit
  --wait`) ran into the timeout: `completed_with_skips` was not a final status
  for the client (likewise `skipped`/`blocked` tasks).
- UI: status filters and colours for `completed_with_skips`, `cancelled`,
  `skipped`, `blocked`, `waiting`; "Cancel Workflow" for every unfinished run
  (it was offered only while `running`).

## 0.0.9

A Docker install that needs neither the repository nor Python:

- `gleitzeit docker init [DIR] [--up]` writes a self-contained Docker setup
  (Dockerfile installing this version from PyPI, docker-compose.yml with
  Gleitzeit, Redis and RustFS, gleitzeit.yaml, .env with random credentials)
  and optionally starts it.
- `scripts/install-docker.sh` does that with only Docker installed, waits
  until Gleitzeit is healthy and prints the URLs and the API token:
  `curl -fsSL https://raw.githubusercontent.com/leifmarkthaler/gleitzeit/v0.0.9/scripts/install-docker.sh | sh`
- Python 3.13 listed (clean installs tested on 3.11, 3.12 and 3.13).
- The API (`/`, OpenAPI) and UI health reported a hard-coded version; they
  report the package version.

## 0.0.8

A stabilisation release: startup and shutdown, retries, data flow, signals and
the Python handler work as documented; the API and UI are secured; finished runs
move into an archive; replay, attempts and lineage are new. 0.0.7 data in Redis
is picked up (indexes are backfilled on first start).

### Upgrading from 0.0.7 - breaking changes

- **API token required.** Every API endpoint except `/health`, `/health/ready`
  and `/health/live` needs `X-API-Key: <token>` (or `Authorization: Bearer`).
  `gleitzeit serve` creates the token on first start (`~/.gleitzeit/api_token`);
  `gleitzeit token` prints it. The Python client and CLI find it themselves; on
  other machines pass `GleitzeitClient(api_key=...)`. The UI asks for it once.
  See [docs/api/API_AUTHENTICATION.md](docs/authentication.md).
- **Removed:** users, roles, JWT, sessions and auto-login (`/auth/*`, client
  `auto_login`/`session_id`/`jwt_token`/`username`/`password`,
  `create_session`, ...); `POST /workers/stop` (use
  `POST /system/workers/{id}/stop`); `GET /system/sessions`; nested workflows
  (`type: workflow`) and the legacy orchestrator; the never-working replay
  worker and `gleitzeit replay` CLI; unreachable workers (file loader, health
  monitor, time advance); rate limiting, audit and IP-allowlist middleware
  (they were never active).
- **Retries:** only transient errors are retried (network errors, timeouts,
  HTTP 5xx, lost task attempts). Errors in task code (e.g. a Python exception)
  fail the task at once, regardless of `retry:`.
- **Data flow:** `inputs[...]` and `${task.field}` use the task ids you wrote
  (not internal UUIDs); `${task}` is the whole result.
- **`gleitzeit submit`** goes through the API (and has `--wait`); it no longer
  starts an orchestrator.
- **Large results** (over 64 KB) are stored once as blobs: the raw task state
  holds a reference `{"$blob": ..., "size": ..., "run": ...}`.
  `GET /tasks/{id}/result` and `client.get_task_result()` return the value;
  handlers always receive values.
- **Easy client removed** (`gleitzeit.easy`, `t()`/`w()`): replaced by
  workflows as Python functions (`@gleitzeit.task`, `@gleitzeit.workflow`,
  see Added). It read Redis directly and its checks did not work.
- **Workflow ids are unique:** submitting an id that is already used (live
  or archived) returns 409 - it used to merge into the existing run.
- **Config** (`gleitzeit.yaml`): `auth:` now only has an optional `token`;
  new `storage:` and `archive:` sections; new worker type `archive`.
- **Python tasks** run in a subprocess by default (as the Gleitzeit user);
  `handlers.python.execution.mode: container` runs each task in a hardened container and fails
  instead of silently running unisolated when Docker is unavailable.

### Added

- **Archive** of finished runs: after `archive.keep_in_redis_days` (completed 7,
  failed/cancelled 30) a run is written as an immutable manifest plus
  content-addressed blobs to a directory or any S3-compatible store (RustFS,
  MinIO, AWS S3), then removed from Redis. Archived runs stay readable,
  listable and replayable. Work streams are trimmed safely.
  [docs/features/archive.md](docs/features/archive.md)
- **Replay** as new runs linked to the original: from a task, with a
  corrected definition, or a single task with its exact input; lineage; the
  original is never changed. **Attempts**: every attempt of a task with
  worker, times, status and error; inputs are reconstructed exactly.
  [docs/features/replay.md](docs/features/replay.md)
- **Resume** of failed workflows: `POST /workflows/{id}/retry` /
  `POST /tasks/{id}/retry` continue a failed run in place.
- **Blob store** for large values (`storage.blob_threshold_kb`,
  `storage.max_value_mb`).
- **Lost-task detection:** a task still running well past its timeout is
  reported as failed (and retried) instead of hanging its workflow forever.
- **Worker commands** by exact id: stop (not restarted by `serve`), restart,
  reload - API, UI and `gleitzeit worker stop`.
- **Docker:** one image running `gleitzeit serve`, Redis, and RustFS as the
  archive; `make up` creates random archive credentials.
- **UI:** login, attempts and input, replay buttons, lineage, archived badges;
  times in local time.
- Ollama `think` parameter (reasoning models answer directly).
- **Shell tasks** (`type: shell`): run a command-line program - no shell,
  minimal environment, optional `allowed_commands`; e.g. the Claude Code CLI
  ([docs/handlers/SHELL_HANDLER.md](docs/handlers/shell.md),
  `examples/yaml/claude_text.yaml`, also on the UI Submit page).
- `gleitzeit submit --show-result` prints the result of the final tasks.
- References index lists: `${task.0}`, `${task.rows.-1}`.
- **Workflows as Python functions:** `@gleitzeit.task` (a function that runs
  as a task), `@gleitzeit.workflow`, `shell()`/`http()`/`ollama()`/...;
  passing results makes dependencies; `run()` returns results by task id;
  `to_yaml()`, `gleitzeit.run_file()`. [docs/PYTHON_API.md](docs/PYTHON_API.md)

### Fixed (selection - see the commit history for all)

- `serve`: started duplicate workers, ignored `count`, could not be stopped
  with Ctrl+C; `gleitzeit stop` killed unrelated processes.
- A worker could freeze when it logged a line longer than 64 KB (the API
  stopped answering).
- Pending messages were never recovered (lost tasks after crashes); workers
  ignored SIGTERM during long sleeps.
- Workflow status flipped back to "pending"; fan-in tasks could run twice;
  skipped/blocked tasks did not resolve downstream.
- Signals: broadcasts only reached the sender; `wait_any`/`wait_all` and
  timeouts did not work.
- Simultaneous task failures could leave a task "running" forever.
- Idle CPU: timer, signal and registry lookups SCANned the whole keyspace
  (two timer workers used ~30 % CPU each; Redis served ~15,000 commands/s
  idle - now ~100).
- Lists and metrics loaded every run; the UI task list made up to 2000 API
  calls per page; several endpoints SCANned the keyspace on every call.
- The reconciliation worker failed on every workflow (WRONGTYPE).
- Security: any API key was accepted, a default JWT secret, unauthenticated
  worker control, CSRF and stored XSS in the UI.
- Deleting a workflow left most of its keys and two global indexes grew
  forever; nothing in Redis was ever removed (the event TTL was never applied).
- Retries: an exhausted retry budget (~25 retries/minute per service, shared
  by all workflows) failed the remaining tasks permanently - it now defers
  them; whether an error is retried no longer depends on words in its
  message ("not found", "invalid"), but on Gleitzeit's error code and the
  HTTP status (4xx permanent except 408/429, 5xx transient).
- Cancelling: each cancelled task cancelled the workflow again (~n² messages);
  the workflow status went to an unused key.
- The API health endpoint and the client reported version 0.0.7.
- **Validation** (one place: the loader, also `POST /workflows/validate`):
  unknown parameters are rejected with a hint (`method` in an http task's
  params was ignored silently - a POST became a GET); references to tasks the
  task does not depend on (it could run first) and circular dependencies are
  rejected; `/workflows/validate` returns warnings for `${name}` that names no
  task. Handlers declare every parameter they read.
- **References:** one that cannot be resolved (missing field or result) fails
  the task with `[TASK_PARAMETER_ERROR]` - it used to be passed on as the text
  `${...}`. `${name}` of no task is plain text (Python f-strings, shell
  variables); `$${...}` is a literal `${...}`; a result of `None` resolves.
  The examples had such errors: `${TIMESTAMP}` and other placeholders that
  never existed, an `extract` parameter, Ollama `temperature`/`max_tokens`
  outside `options`.
- With current dependency versions (what `pip install` gets): redis-py 8
  timed out every worker's blocking read, Starlette 1.x broke every UI page.
  Both fixed; the package is tested installed from its wheel.
- HTTP tasks: `extract_path` works (`jsonpath-ng` is a dependency now - it was
  missing, so the parameter always failed); its errors and those for missing
  auth data used error codes that do not exist, so the message was lost
  ("Unexpected error: VALIDATION_FAILED").
- `GET /tasks/{id}/result` decoded results twice: a string that looked like
  JSON (`'{"a": 1}'`, `"42"`) came back as a dict or number.
- Python and shell tasks get `USER` (programs such as the Claude Code CLI
  need it to find their login in the macOS keychain).

### Upgrade notes

- On first start the archive worker indexes existing runs and archives those
  past their retention into `~/.gleitzeit/archive` (configurable).
- Workflows stuck from 0.0.7 (e.g. waiting for a broken signal) can be
  cancelled (`POST /workflows/{id}/cancel`); lost running tasks are now
  detected automatically.

### Known issues (still open)

- Workflow-wide and global retry overrides (`retry:config:workflow:*`,
  `retry:config:global`) are not reached: tasks always carry their own
  `retry` settings (defaults included). The `successful_retries` metric stays 0.
- `timer/schedule` accepts `interval`/`max_runs` but fires once.
- Two `workers:` entries with the same `worker_type` get the same worker ids.
- The Ollama/vLLM handler `timeout` setting has no effect (tasks use their own
  `timeout`, default 300 s).
- A signal broadcast scans the waiter keys (once per broadcast); signal
  registry keys have no shard hash tag (Redis Cluster).
- `/discovery/instance/current` probably reports "not initialized".
- Not yet reviewed: the CLI groups `worker`/`workflow`/`admin`/`process`
  beyond `worker stop`/`list`; a crash between claiming and firing a timer;
  running workers on several machines has not been tested.

