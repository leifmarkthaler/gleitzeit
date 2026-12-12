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
| Leaving Redis for the archive | **one fenced decision**: an archiver that lost its lease deletes nothing and cannot replace the run's archived manifest; none commits past its hard deadline (Redis' clock); a run leaves Redis only when every blob, object, seal and file its manifest names is in the archive - otherwise it stays and is reported; interrupted archiving is completed later; writes that arrive after the archival commit change nothing and recreate nothing (single Redis primary - see below) | [archive](features/archive.md#the-archive-protocol-059) |
| Archived content | **kept**: nothing is deleted from the archive in 0.5.9 - garbage collection reports, retention retires (hides and refuses) | [archive](features/archive.md#retention-retirement-not-erasure) |
| A run id | **never used for another run**: live, archived or retired, it stays taken | [archive](features/archive.md#a-run-id-is-never-used-again) |

## Not guaranteed

- **Erasure.** `keep_in_archive_days` retires runs - hidden and refused, their
  content stays in the archive. Nothing is erased; removing the archive's
  storage is the only way to erase its content in 0.5.9. The archive grows
  with every run.
- **A multi-write script failing part way.** Redis does not roll back a Lua
  script. Scripts are ordered so that one failing after any write is completed
  by delivering its message again (tested by injecting a failure after every
  write). The run's counters (the DependencyWorker's completion, failure,
  cancel and map-expansion bookkeeping) are not: a failure between their
  marker and their counters is not repaired. They check their keys' types
  first, so only a Redis fault - not a wrongly typed key or memory (checked
  by Redis before a script's first write) - can cause one.
- **Deleted or cut-back seals.** Verification notices when a run's seals are
  missing or older than the run's own record of its latest seal, and when an
  independently retained archive holds a seal the run no longer has. This
  detects accidental or partial loss. It does not protect against an attacker
  with unrestricted write access to Gleitzeit's Redis, who can modify both the
  seals and the run's record of them consistently. Detection of deliberate
  deletion or rollback requires an independently retained reference to the
  expected seal or seal history. Digital signatures can authenticate retained
  seals but do not, by themselves, establish that the latest seal is still
  present.
- **Redis failover.** The archive protocol's fencing assumes one Redis
  primary. With asynchronous replication a promoted replica can miss the
  latest lease, fence or commit - two archivers, or a fence going backwards,
  are then possible. `WAIT` reduces the chance of losing an acknowledged write;
  it does not make Redis a consensus system. Failover-safe fencing is not
  claimed.
- **Whoever can write Redis, and the workers.** Trusted workers and anything
  with unrestricted write access to Redis are inside the trust boundary: they
  can change records before they are sealed, or bypass the checks of the
  scripts. The checks keep late and stale writers of Gleitzeit itself in line,
  not a hostile one.
- **Digests of earlier versions.** Values that are not canonical JSON were
  digested with Python's JSON encoder (`json-` prefix) before 0.5.9 and are
  checked the same way; a verifier in another language may not reproduce them.
- **Signals.** One signal completes every task waiting for it at that moment;
  a task that starts waiting later waits for the next signal (or takes one sent
  earlier that nobody took yet). One per waiting item of a map or loop is not
  offered.
- **Retired run ids.** Their markers are keyed digests: pseudonymised, not
  anonymous - whoever holds the key can test candidate ids. Removing a marker
  (an administrator's decision, recorded) makes the id usable again.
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
