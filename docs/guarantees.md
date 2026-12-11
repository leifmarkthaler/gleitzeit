# Guarantees and limits

What Gleitzeit records and can check - and what it does not promise. Each
point links to the page with the details.

| | | |
|---|---|---|
| The workflow as submitted | **kept**, content-addressed | [run history](features/run_history.md) |
| Changes to the graph while it runs (map items, loop rounds, tasks added by agents or people) | **kept** as commits in a hash chain, with their cause | [run history](features/run_history.md) |
| That the graph's history was not altered | **checkable**: re-hashed on request and compared with a copy in the archive | [run history](features/run_history.md#backup-and-verification) |
| Each task's input, result, attempts, errors and retries | **recorded** with the task, and **sealed** when the run has finished: a record per task (digests, no values) under a Merkle root, bound to the graph's history | [evidence](features/evidence.md) |
| That a finished run's records were not changed | **checkable**: recomputed and compared with the seal and its copy in the archive - a change is named by task; `deep` also re-hashes every value and file | [evidence](features/evidence.md) |
| Files the tasks wrote and read | **recorded** by SHA-256 - a file's content is checkable against its address | [files](features/files.md) |
| Replay | a finished run again as a new linked run - from any version of its history, from a task onwards, or with a changed definition; only what receives a different input runs again | [replay](features/replay.md) |
| Replay of an archived run | **yes** | [archive](features/archive.md) |
| A run in standard formats | **exported** as W3C PROV or a Workflow Run RO-Crate, reconstructed from the records; formal PROV validation on request | [export](features/export.md) |
| A task that fails for a transient reason | **retried** (by its `retry`), every attempt recorded | [retries](features/retries.md) |
| Work in flight when a worker or machine dies | **taken over** by another worker; delivery is at least once | [recovery](features/recovery.md) |

## Not guaranteed

- **What the seal does not cover.** A run is sealed once it has finished and
  settled - while it runs, its records are not sealed yet. A change made
  before sealing, or a replacement of the records *together with* the
  archive's copy of the seal, is not detected: the archive is only as
  write-once as its storage (use S3 Object Lock or an equivalent for that).
  Seals are not signed - who sealed is not proven (with checked identities,
  later).
- **Inputs a task fetches on its own.** Only declared inputs are evidence:
  parameters and the files given with `files:` / `images:`. A path opened in
  code or a URL fetched by a task is not recorded; `replay: always` keeps such
  a task from being reused wrongly in a replay - it does not make that input
  auditable. Every input that matters for a result should be a declared one.
  Handler defaults from gleitzeit.yaml (a default model, default options, the
  Python mode) are recorded with each task and compared by a replay - not
  everything else on the machine (the Python version, installed packages).
- **The same answer from a model again.** A replay asks a model again only
  where its input changed (or with `from_task` / `replay: always`); then its
  answer can differ even with the same prompt and settings. What
  was asked and answered is recorded; for embeddings also the model's exact
  version (`model_digest`).
- **Side effects exactly once.** A task can run twice (a retry, a worker that
  died before it reported) - Gleitzeit drops the second result, but it cannot
  undo what the task did outside: a POST, a database write, an e-mail. Make
  such tasks idempotent (a key the other side checks), or let a person
  approve them ([signals](features/signals.md)).
- **Who someone is.** There is one API token for the whole installation;
  `author` on added tasks and `sender` on signals are names the caller gives,
  not checked identities ([authentication](authentication.md)).
- **Certification.** Gleitzeit supports audits; it is not a certified
  compliance product (medical device, GxP, ...).
