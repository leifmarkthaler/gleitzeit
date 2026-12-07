# Guarantees and limits

What Gleitzeit records and can check - and what it does not promise. Each
point links to the page with the details.

| | | |
|---|---|---|
| The workflow as submitted | **kept**, content-addressed | [run history](features/run_history.md) |
| Changes to the graph while it runs (map items, loop rounds, tasks added by agents or people) | **kept** as commits in a hash chain, with their cause | [run history](features/run_history.md) |
| That the graph's history was not altered | **checkable**: re-hashed on request and compared with a copy in the archive | [run history](features/run_history.md#backup-and-verification) |
| Each task's input, result, attempts, errors and retries | **recorded** with the task - not part of the hash chain | [replay](features/replay.md), [reports](features/reports.md) |
| Files the tasks wrote and read | **recorded** by SHA-256 - a file's content is checkable against its address | [files](features/files.md) |
| Replay | a finished run again as a new linked run - from a task of its definition onwards, or with a changed definition; what did not change is reused. Not from tasks added while it ran | [replay](features/replay.md) |
| Replay of an archived run | **yes** | [archive](features/archive.md) |
| A task that fails for a transient reason | **retried** (by its `retry`), every attempt recorded | [retries](features/retries.md) |
| Work in flight when a worker or machine dies | **taken over** by another worker; delivery is at least once | [recovery](features/recovery.md) |

## Not guaranteed

- **Results are not sealed.** The hash chain covers what should run (the
  graph), not what happened: inputs, results and attempts are recorded with
  the tasks in Redis and in the archive, where someone with access to the
  storage could change them unnoticed. Files are the exception - their
  address is their content.
- **The same answer from a model again.** A replay calls the model again; a
  model's answer can differ even with the same prompt and settings. What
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
