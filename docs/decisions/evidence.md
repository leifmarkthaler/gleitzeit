# Design: sealing what a run did (the evidence seal)

Status: **built** (0.5.5). User documentation: [features/evidence.md](../features/evidence.md).

## Why

`docs/guarantees.md`, "Not guaranteed": **results are not sealed.** The
history's hash chain covers what should run - the definition and every change
to the graph (map items, loop rounds, tasks added by agents or people) - not
what happened: inputs, results, attempts, errors. They are recorded with the
tasks, in Redis and in the archive, where someone with access to the storage
could change them unnoticed. Files are the exception (their address is their
content).

For audits and research the evidence matters as much as the plan: which
input a model task received and what it answered. The goal: **a finished
run's records are sealed** - any later change to a result, an input, an
attempt, an error or a file record is detected, and named.

## 1. What is sealed - one record per task

For every task of the run at its head (definition, map items, loop rounds,
tasks added at runtime), a canonical record:

```json
{"task": "<key>", "id": "<task id>", "status": "completed",
 "result": "sha256:...",            "error": "sha256:..." | null,
 "input": "<input fingerprint>",    "files_written": [[name, sha256]], "files_read": [[task, name, sha256]],
 "attempts": "sha256:<canonical attempt list>",
 "reused_from": "<run>/<task>" | null, "reused_via": ..., "replay_decision": ...}
```

- `result` / `error`: digests (a blob by its digest, not loaded); `null` vs
  absent kept apart as in the diff.
- `input`: the input fingerprint (core/fingerprint.py - the same the diff and
  the replay use) **as recorded when the attempt ran**, in three steps: the
  parameters' fingerprint when the attempt starts (what the handler is
  given); the files it reads (`files:`, `images:` - resolved, stored by
  content and recorded before the handler starts, so known then); the
  attempt's record completed when it ends (status, result, files written).
  Reads a handler does on its own (a path opened in code) are not recorded
  and are no evidence - such tasks are `replay: always`. That is what the handler was
  given; the fingerprint reconstructed from the run's records is what the
  records say it should have been - verification compares the two (a
  difference is reported, not hidden). Runs from before 0.5.5 have only the
  reconstruction, marked as such.
- `attempts`: the attempt records (number, worker, times, status, error).
- No values in the seal - digests only; the seal can be shown and exported
  without the run's data.

**The run's own record**, one more leaf: its final status, its result
(`result:`, by digest), its lineage (`replay_of`, `from_version`, reused
runs), its checks summary, the Gleitzeit version that ran it and - where
known - the environment (Python version, platform, the workers' versions).
Without it, every task could verify while the reported outcome of the run had
been changed.

### The attempt's evidence, phase by phase

| Phase | Evidence captured |
|---|---|
| Preparation | resolved parameters, declared files (`files:`, `images:`) by digest |
| Dispatch | the input fingerprint |
| Execution | what the handler does through Gleitzeit (its files written, model calls) |
| Completion | result, error, status, attempt metadata |
| Run finish | the evidence root and the seal |
| Archive confirmation | the seal anchored |

**Every input relevant to a result must be a declared workflow input** -
`files:` / `images:` / parameters, not a path a handler opens on its own. Only
declared inputs are evidence. `replay: always` keeps a task with undeclared
inputs from being reused wrongly; **it does not make those inputs
auditable** - guarantees.md says so.

`leaf = sha256(0x00 || canonical record)`; the run's **evidence root** is the
Merkle root over the leaves - the run record first, then the tasks sorted by
task id - one changed task changes the root, and the leaves name which.

### Canonical form, versioned

A seal made today must verify in years, whatever Gleitzeit's serialisation
becomes. Every seal names its rules:

```json
{"seal_schema": 1, "canonicalization": "jcs-rfc8785", "hash": "sha256",
 "merkle": "rfc6962-mth"}
```

- **Canonical JSON: RFC 8785 (JSON Canonicalization Scheme)** - sorted keys,
  UTF-8, its number serialisation (no float differences between languages),
  strings as given (no Unicode normalisation: the recorded bytes are hashed).
  Values that JSON cannot carry are recorded by digest only.
- **Merkle tree: RFC 6962's Merkle Tree Hash** (Certificate Transparency) -
  leaf `sha256(0x00 || data)`, node `sha256(0x01 || left || right)`, split at
  the largest power of two; the empty tree is `sha256("")`; no duplication
  of odd leaves (the second-preimage weakness of naive trees).
- **Missing vs null**: a field with no value is absent from the record; an
  explicit `null` is kept - they hash differently.
- A later schema (2) is verified by its own rules; verification picks the
  rules the seal names.

## 2. When: at the end of a run, not at every write

An earlier draft appended to a chain at every write. A task's final status is
written in about twenty places (completion, failure, retry, cancel, skip,
block, timer, signal, both kinds of reuse, the API); a chain appended at each
would need a hook in every one - a gap in any is silent - and the tasks of a
map completing together would contend for one chain head.

Instead: **one seal when the run finishes.** `archive.mark_finished` - which
every path that finishes a run calls, and where the run's checks are computed
today - also seals it, in the background.

**A consistent snapshot.** A background sealer could read a mix: the run is
resumed (a retry) while it reads. The run state gets a **finish generation**
(incremented by `mark_finished` and `unmark_finished`); the sealer notes it
before reading, reads every record, and writes the seal only if the
generation is unchanged and the run still finished (one Lua step) - else the
half-made seal is discarded (the next finish seals again).

```
seal_n = sha256(JCS {"seal_schema": 1, "canonicalization": "jcs-rfc8785",
                     "hash": "sha256", "merkle": "rfc6962-mth",
                     "run": <id>, "version": n, "previous": seal_{n-1} | null,
                     "finish_generation": g, "retrospective": false,
                     "graph_head": <the history's head commit>,
                     "evidence_root": <Merkle root>, "tasks": <count>,
                     "sealed_at": <time>})
```

The rules are inside what is hashed - a seal cannot be re-read under other
rules without changing it.

**Idempotent, in one step.** The seal is committed by one Lua script that
checks: the run is still finished, its finish generation is the one read, no
seal exists for that generation yet, and the run's latest seal is the
`previous` this one names - then writes the seal and its outbox entry for the
archive together. Two sealers of one generation: one commits, the other's
script does nothing. After a run is sealed its task records are not written
again except by reopening it (which changes the generation); a write that
bypasses that - a late duplicate completion, a manual change - is exactly
what verification reports as a `mismatch`.

- **The plan and the evidence bound together**: the seal names the history
  head, so one seal covers what should have run and what did.
- **A resumed run** (retry of a failed run - `unmark_finished`) is sealed
  again when it finishes again: seal 2 names seal 1 as `previous` - the
  seals of a run form a chain. What each can prove is kept apart (section 4):
  the chain of seals verifies on its own; the current records verify against
  the latest seal; an earlier seal's *evidence* verifies only against what
  it sealed - so **before a sealed run is reopened, its sealed state is
  archived as a snapshot** (`seals/<run>/<n>/manifest.json`: records and
  values as they were). Without the snapshot an earlier seal would only show
  that *something* was sealed, not let anyone check it.
- **The window, stated**: while a run is running, its records are not yet
  sealed (as today). An option for long runs: a seal checkpoint every N
  minutes (open question 2).
- Sealing never changes a run's outcome: if it fails, the run stays
  `pending` and the archive worker seals it before archiving it (a *late*
  seal, marked as such).

**States** (in the run state and the report): `pending` (finished, not yet
sealed), `sealed` (the root made here), `anchored` (the archive's copy
written and read back), `verified` (records checked against the anchor - a
verification's outcome, with its time), `mismatch` (they differ - which
tasks). The outbox delivers to the archive asynchronously: a run is
`sealed` before it is `anchored`, and says so.

## 3. Anchoring - like the history's backup

A seal kept only in Redis proves little against someone who can change Redis.
Each seal is written, with its leaves, as an immutable object to the archive
(`seals/<run>/<n>.json` - leaves by task id, the record digests, the seal),
through the same outbox the history's commits use (`objects:outbox`, the
archive worker's backup loop). The run's state keeps the latest seal
(`evidence_seal`, `evidence_version`, `sealed_at`).

What that proves - stated as in the export design: records changed after
sealing are detected (the recomputed root differs from the anchored one) and
named (the leaf that differs); a change before sealing, or a replacement of
the records together with the anchor, is not. **The archive's objects are only
as immutable as the store makes them**: a filesystem archive or an S3 bucket
without protection can be rewritten by whoever administers it - for real
immutability use S3 Object Lock (compliance mode) or an equivalent write-once
store; the documentation says so, and the System page shows whether the
archive store is write-once where the backend can tell. Signing seals (who
sealed) would come with checked identities, which are not built yet.

## 4. Verification

`GET /workflows/{id}/history?verify=true` (and the report's "history
verified") gains the evidence:

Two depths:

- **standard** (default): records, references, digests and the seal chain -
  fast; a blob or file is taken by the digest its record names.
- **deep** (`verify=deep`, and before archiving): also reads every blob and
  file and **re-hashes its content** - a value changed in storage under its
  old address is found. Slower; for audits.

Three questions, answered separately:

1. **The chain of seals** - each seal's hash, its `previous`, the anchored
   copies: consistent? (needs only the seals)
2. **Current evidence against the latest seal** - recompute every record from
   the run's records, the root; compare with the latest seal and its anchor;
   name the tasks that differ. Also: the fingerprint recorded at execution
   against the one reconstructed now.
3. **Earlier evidence against an earlier seal** - against that seal's
   archived snapshot (section 2); without a snapshot (runs reopened before
   0.5.5): `not verifiable`, said so.

Result: `evidence: {state, version, sealed_at, anchored, chain_verified,
verified, changed: [task keys], earlier: [{version, verified | "no snapshot"}]}`.

The UI's History tab shows it beside the graph's verification; the report has
it; the diff can use leaves to say "sealed and unchanged" per task.

## 5. Archive

The manifest carries the seals and leaves. `archive_run` verifies the
evidence (deep) before deleting the run from Redis (as it reads the manifest
back today); an archived run verifies from its manifest against the anchored
seal - the same code, live or archived.

**Failure policy - never lose evidence to a failed check:**

- verification fails before archiving: the run is **not** removed from Redis;
  it is marked `mismatch`, logged as an ERROR (the Redis monitor's log
  stream) and listed; archiving it needs an explicit decision;
- the snapshot of a sealed run cannot be stored when the run is to be
  reopened (retry): **the reopening is refused** (409, with the reason) until
  it can be;
- sealing fails: the run stays `pending`, the archive worker seals it later
  (section 2); a run is never archived unsealed.

## 6. What changes for users

- Nothing to do: every run is sealed when it finishes.
- `docs/guarantees.md`: "Results are not sealed" becomes what is guaranteed
  (finished runs, after sealing) and what is not (the window while running; a
  replacement of records and anchor together; who sealed).
- The PROV export ([export](../features/export.md)) carries the seal, the
  Merkle root and the rules - in `full` as recorded, in the other profiles as
  keyed pseudonyms, which are not roots to verify against. Per-task leaf
  digests are not exported.

## 7. Not in this design

- Sealing every write as it happens (a chain per write) - kept as a
  later option if the window while running matters (checkpoints first).
- Signatures, external timestamping (RFC 3161), transparency logs.
- Sealing file contents beyond their digests (they are content-addressed
  already).

## 8. Decisions

1. **A Merkle tree** (RFC 6962) - per-task proofs for the export.
2. **No checkpoint seals** while a run runs - later, if long runs need them.
3. **Runs finished before 0.5.5** are sealed once, in the background,
   **marked retrospective** (`sealed_late`: unchanged since then, not since
   the run ended).
4. **The input fingerprint is recorded per attempt at execution** and
   reconstructed for verification - both compared.

## 9. Acceptance tests

- A finished run is sealed; verification passes, live and archived (same
  result).
- A result, an error, an attempt record, an input (a dependency's result), a
  file record changed afterwards: verification fails and names that task -
  live and archived.
- A resumed run: seal 2 with seal 1 as previous; both verify.
- Map items, loop rounds, tasks added at runtime, reused tasks (static and
  checked) are all in the seal.
- A seal that failed: the archive worker seals late, marked so.
- Determinism: the same records give the same **evidence root** (the seal
  itself also holds its time and version).
- Canonical form: JCS test vectors (RFC 8785) and RFC 6962 Merkle vectors
  (empty, one, odd and power-of-two leaf counts) pass.
- A retry starting while the run is being sealed: the half-made seal is
  discarded, the next finish seals - never a seal of mixed records.
- States: `sealed` before `anchored`; `anchored` only after the archive's
  copy is read back.
- A resumed run: its earlier evidence verifies against the archived
  snapshot; the chain of seals verifies; the current records against the
  latest seal.
- The run record: a changed run status or result is detected while every
  task verifies.
- The fingerprint recorded at execution differs from the reconstruction (a
  dependency's result changed afterwards): reported.
- Deep verification: a blob's content changed under its address - standard
  passes (it checks records), deep reports it; the same for a file.
- The rules (schema, canonicalisation, hash, Merkle) are in the hashed
  envelope: changing one changes the seal.
- Two sealers of one generation: exactly one seal; a seal naming a stale
  `previous`: refused.
- A late write after sealing (a duplicate completion, a manual change):
  `mismatch`, named.
- Failure policy: archiving a run that fails verification leaves it in Redis
  (marked, logged); reopening a sealed run whose snapshot cannot be stored is
  refused (409).
- The anchor: deleting or changing the seal in Redis is detected against the
  archive's copy.
- Sealing does not change the outcome or slow finishing (in the background);
  a large run (1,000 tasks) seals in seconds.
