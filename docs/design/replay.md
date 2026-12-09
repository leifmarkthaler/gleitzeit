# Design: replay from a version, and reuse decided by input

Status: **approved, frozen** (2026-12-09) after two design reviews (ChatGPT:
one fingerprint for diff and replay, version replay replays a recorded
structure, files, side effects, control flow before reuse; then: static reuse
needs its evidence too, planned vs possible execution, the last acceptance
test). Being built on 0.5.4.
Today's behaviour: [features/replay.md](../features/replay.md). Related:
[diff.md](diff.md), [control-flow.md](control-flow.md) ("Replay is a branch",
"execution key").

## Why

Two gaps in today's replay:

1. **A replay always starts from v0** - the definition as submitted. Tasks
   added while the run ran (by an agent or a person, `POST
   /workflows/{id}/tasks`) are not part of it (features/run_history.md,
   "Not yet").
2. **What follows a decision always runs again.** The replay plan treats
   every validation task (routers, `gz.when`, gates) as a rerun root and the
   rerun spreads statically downstream, even when the validation decides as
   before - a replay of example 16 with only its report changed asked the
   model to pick again (TODO.md). The same holds below any changed task whose
   output came out the same.

The aim: **a replay runs again only what receives a different input** - one
changed prompt in a workflow with 100 model calls runs that call and what its
answer feeds, and keeps the original sampled answers everywhere else. That
isolates the effect of a change (a controlled comparison); forcing everything
to run again (`from_task`) measures variability instead.

## 1. One recorded input, one fingerprint

Diff, replay planning and runtime reuse (map/loop instances today, *check*
below) must mean the same by "same input". One function, versioned,
`gleitzeit-input-fingerprint/2`, replacing the diff's v1 (unreleased):

```json
{"format": "gleitzeit-input-fingerprint/2",
 "params": <the resolved parameters as the handler reads them>,
 "files": [[task, name, sha256], ...]}
```

- **params**: the task's parameters with `${...}` references and the
  dependencies' results filled in - exactly what its handler receives (the
  rule `dependency_worker._same_input` uses today: `inputs` only for handlers
  that read them; a large value by its blob digest, never loaded). So a
  dependency's output that changed **in a field the task does not read**
  leaves its fingerprint unchanged. (A Python task receives its dependencies'
  results whole in `inputs` - for it every field is read.)
- **files**: the files it reads (`files:`, `images:`) by content.
- **Definition equality is a separate condition** (the signature replay and
  diff use) - reuse needs both: same definition, same recorded input.
- Computed from the run's records: for a live run its task states, for an
  archived one its manifest (`ManifestRedis` answers the same calls) - the
  same code, so live and archived originals agree.
- **Missing evidence is not equality**: if the input cannot be reconstructed
  (an upstream result gone, a file's content not readable), there is no
  fingerprint - the diff says `unknown`, a replay runs the task.

The diff switches to it: `input` then differs only where the task's resolved
input did, and `propagated` means "its recorded input changed", not "an
upstream output changed".

## 2. Replay from a version

A run's history has versions: v0 (submitted), then commits with a cause -
`added` (tasks added at runtime, with their author), `map`, `loop`
(expansions). A replay **from version N** starts from v0 plus the tasks added
in versions 1..N, in submittable form (names, `depends_on` by name);
`version: "head"` takes every added task. **Default: v0** (as today); the
version a replay started from is shown in the CLI, the UI and its report.

**It replays a recorded structure; it does not regenerate structural
decisions.** If an agent added `search_pubmed`, `search_arxiv` and
`summarize`, a replay from that version contains those tasks even if the
agent, run again, would decide differently. To let the agent decide again,
replay from a version before its additions.

- **Expansions are recomputed**, not taken over: map items and loop
  iterations come from the replay's own run (their unchanged instances are
  reused by input). So N selects which added tasks are included.
- **An added task that depends on an expansion instance** (`fetch[3]`) or on
  a task of a later version cannot be part of the replay's definition: the
  replay request is **refused** (422) with those tasks listed - never
  silently left out, never a dependency that waits forever. Replay from an
  earlier version, or from head.
- Archived originals: the manifest has the added tasks (`graph.added`).
- Recorded in the replay's plan and lineage: `from_version` and that
  version's commit address.

**Adding a task that is already there** (always, not only in replays): same
name and same definition (signature) - accepted as already there, nothing
committed; a different definition under an existing name - 409. Atomic: a
commit is a compare-and-set on the history head (`commits._COMMIT_LUA`); two
concurrent adds - one commits, the other re-reads and finds the task. So an
agent whose tool call is retried, or re-run in a replay from head, adds
nothing twice.

## 3. Reuse decided by input

The replay plan sorts every task into one of three groups:

| Group | Which tasks | At run time |
|---|---|---|
| **rerun** | `from_task` and everything downstream of it; changed and new tasks; tasks that did not complete in the original; validation tasks; tasks marked `replay: always` | run |
| **reuse** | nothing upstream of them is in *rerun* or *check*, unchanged definition (as today) | the original's result when the replay starts - if it and everything it refers to (blobs, files) can be read; else it moves to *check* (and so runs: no evidence) |
| **check** | downstream of a rerun task only through changed / new / validation / `replay: always` tasks - not through `from_task` | when ready: reused if the original completed, the definition is the same and the fingerprint (section 1) is equal; else run |

- a validation that decides as before: what follows has the same input -
  reused; one that decides differently skips it, or the other branch runs;
- a corrected task with the same output: its dependents are reused;
- a corrected task with another output: its dependents run where their
  resolved input changed - and theirs after them only if theirs changed in
  turn.

**Evidence for every reuse.** Static or checked, a result is reused only if
the original's result and everything it refers to - large values (blobs),
files - can be read from Redis or the archive. A missing blob never becomes
a successfully completed reused task: the task runs instead.

**`from_task`** keeps its meaning: run it and everything after it - when the
world changed (a source, a model) and the recorded input cannot show it.
**`replay: always`** (a task field): this task always runs in a replay - its
output depends on something outside its recorded input (live data, the
time); its dependents are checked by input again.

**Model tasks** are reused like any other when their input is the same; a
reused answer is the one sampled in the original. A new sample:
`replay: always` or `from_task`.

### Control flow before reuse (an invariant)

A task is considered for reuse only once the current run has made it
eligible: its dependencies resolved and its validations / gates passed
(`_admit`, then `_dispatch`, then the reuse check - the order the code has
for map instances today, kept for *check*). A task the current control flow
skips or blocks is skipped or blocked - **never reused**, even if the
original ran it; a branch skipped in the original and enabled now has no
completed original - it runs. Forcing (`from_task`, `replay: always`) never
overrides eligibility. The statically reused group cannot lie below a
validation (validations are *rerun*, their downstream is *check* or *rerun*).

### Files

The files a task reads through `files:` / `images:` are files of the run,
stored by SHA-256 - immutable; they are part of the fingerprint, so a
changed file means a changed input. Statically reused tasks read files of
unchanged upstream tasks. What a task reads **outside** that mechanism - a
path opened in Python code, a URL fetched - is not recorded and cannot be
compared: mark such tasks `replay: always` (or replay `from_task`).

### Side effects

**Reusing a result does not repeat what the task did; running it again
does.** A task that sent an email, wrote a database or called an external
API does it again when it runs in a replay - Gleitzeit does not know which
tasks have effects outside. Input-sensitive reuse makes that rarer, not
impossible; a replay is not inherently safe for workflows with side effects.
The documentation says so, and the replay answer lists what will run.

## 4. Archived originals

The original's results and recorded inputs come from Redis, else from its
archived manifest - read once when the replay starts and kept by the
dependency worker while the replay runs, so an original archived *during* a
replay is read consistently. This also lifts today's limitation for map and
loop instances ("only runs in Redis are compared").

## 5. What changes for users

- `POST /workflows/{id}/replay` gains `version` (int or `"head"`); the answer
  lists the version and three groups, named for what they promise:
  `rerun` - **scheduled to run** (subject to eligibility: a validation may
  still skip it); `reuse` - **planned reuse** (falls back to running if its
  evidence is gone); `check` - **may run**, depending on recorded inputs.
  Anyone worried about side effects reads `rerun` and `check` together.
- A replay's task records why: `reused_from` (as today) and `replay: rerun |
  reused | checked-reused | checked-ran` (with the first differing input).
- **CLI** (missing today): `gleitzeit workflow replay <id> [--from-task T]
  [--version N|head] [--workflow FILE] [--wait]` - prints the version and
  what will run.
- **UI**: the History tab's versions get "Replay from here"; a replay's page
  shows the version it started from.
- **Execution provenance and observed differences are distinct**: a reused
  task has the original's output (diff: same output); a task that ran may
  still come out the same. The replay's diff shows observations; the replay
  record shows provenance.

## 6. Not in this design

- Reuse across unrelated runs (a cache by execution key) - not by default
  (control-flow design, question 7).
- Starting inside a map expansion (from "item 3 of 5").
- Replaying chains of linked runs (TODO).
- Managing side effects (declaring, compensating) - documented, not solved.

## 7. Decisions (after the review)

1. Default version: **v0**; the version is always shown.
2. **The general rule** (*check* below changed, new, validation and
   `replay: always` tasks), not only below validations; `from_task` is the
   explicit "run everything after".
3. The opt-out is **`replay: always`** - there is no cache.
4. Adding an existing task: **always** a no-op when identical, 409 when
   different; atomic through the commit's compare-and-set.

## 8. Acceptance tests

Each against a live and an archived original where it applies.

- Version: from v0 / N / head the replay has exactly the added tasks up to
  N, by name, with their dependencies; expansions recomputed; an added task
  that depends on an expansion instance - the request is refused, listing it.
- A validation deciding as before: downstream reused by check (no model
  call); deciding differently: the other branch runs, the old one is skipped.
- A branch completed in the original, now disabled: skipped, never reused; a
  branch skipped in the original, now enabled: runs.
- A changed task with the same output: dependents reused by check; with
  another output: direct dependents run, further ones only if their input
  changed.
- A changed upstream field the dependent does not read (a non-Python
  handler with `${dep.field}`): the dependent is reused.
- A changed file read (same parameters): the checked task runs.
- Missing evidence (an upstream result gone, an unreadable file): the task
  runs.
- `from_task`: everything after it runs, nothing checked below it;
  `replay: always`: runs, its dependents checked.
- Concurrent identical adds: exactly one task; concurrent conflicting adds:
  one commits, the other gets 409.
- A replay of a replay: lineage and `reused_from` point to the run that
  produced the result.
- A worker crashing during a reuse: completed once (the reuse is one Lua
  script - `_CLAIM_AND_REUSE`).
- The original archived while its replay runs: the same reuse decisions.
- Diff and fingerprint agree: a task reused by check has, in the replay's
  diff, the same definition, an equal input fingerprint and an equal output;
  a task recorded `checked-ran` had a different fingerprint or none (its
  output may still be equal). Tasks that run for other reasons - validations,
  `replay: always`, `from_task`, a changed definition - may have an equal
  fingerprint.
- A missing blob or file of the original: the task (statically reused or
  checked) runs; never a completed task without its value.
