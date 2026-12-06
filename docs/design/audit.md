# Design: what a run did - executions, files, agents

Status: **draft** - for discussion, nothing built yet. Not scheduled; a large
part of what Gleitzeit is for, so it is written down early. Builds on the run
history (docs/design/control-flow.md), blobs and the archive
(docs/features/archive.md), the report (docs/design/reports.md); fits with
search (docs/design/search.md), whose evidence record is the same idea for
retrieval.

## Why

When agents act - run programs, read documents, look at images, add tasks to a
running workflow - the questions afterwards are:

- **What exactly was run?** The command as executed, where, as whom, with
  which environment - and what came back, on every attempt, not just the last.
- **What did the agent see?** Which file, which image, which document -
  the exact bytes, not a path that may point to something else by now.
- **What did it produce?** Files written, not only the result value.
- **Who decided it?** Which model call proposed the command, which agent added
  the task, from which round of its loop.
- **Can I trust the record?** Nothing changed afterwards.

Gleitzeit already records what was **planned** - the run graph is a
hash-chained history; every map expansion, loop iteration and task an agent
adds is a version with cause and author. This design adds what **happened**:
executions, files and agent actions, recorded the same way - content-addressed,
append-only, verifiable, kept with the run into the archive (S3).

Principles:

- **Record, don't interpret.** Store what was executed, read and written;
  views (tabs, reports) are derived.
- **Content-addressed.** A file or output is stored once by its SHA-256; a
  record points to it. The same document in 50 runs is stored once.
- **Metadata always, content by choice.** That a file was read (path, hash,
  size) is always recorded; its bytes only where the workflow or the server
  says so (privacy - documents can be patient data).
- **Never secrets.** Environment values are not stored, only names; values
  that look like secrets are masked in commands.
- **One path from live to archive.** Redis while a run is recent, the archive
  (directory or S3) after - as results and blobs today.

## 1. Execution records

Every attempt of a task gets an execution record - today an attempt keeps
number, worker, start, end, status and an error text (cut at 4,000
characters); the output of a failed attempt that is retried is lost.

```json
{
  "attempt": 2,
  "execution_id": "exec_9f2c…",
  "started_at": "2026-12-06T10:22:41.120", "finished_at": "2026-12-06T10:22:43.904",
  "worker": {"id": "task_execution-1@host-a", "host": "host-a", "user": "gleitzeit", "version": "0.4.0"},
  "status": "failed",
  "handler": "shell/exec",
  "shell": {
    "program": "/usr/bin/curl",          "argv": ["/usr/bin/curl", "-sS", "https://…"],
    "cwd": "/srv/work/run-…/fetch",      "env_names": ["PATH", "HOME", "LANG", "API_URL"],
    "exit_code": 7,                      "timed_out": false
  },
  "output": {"stdout": {"$blob": "sha256:…", "size": 182311}, "stderr": "curl: (7) Failed to connect …"},
  "files": [ … ],                        // section 3
  "error": "…",
  "record": "sha256:…"                   // the record's own hash (section 2)
}
```

- **Shell first** (the clearest gap): resolved program path (`shutil.which`),
  argv as executed, cwd, the *names* of the environment variables (values of
  the task's own `env` only if the workflow allows it - never the worker's),
  exit code, timeout, stdout and stderr in full - large ones as blobs.
- **Every handler** contributes a small `handler` section: `python` the code's
  hash, `http` method, URL (query values masked), status code, `ollama` /
  `openai` the model and its digest (already recorded for embeddings), token
  counts where the provider reports them.
- **Every attempt keeps its output** - a retried command's first failure is
  evidence too.
- Where: the attempts list (`{shard:N}:task:attempts:<task id>`), extended -
  per attempt one record; outputs over the blob threshold as blobs (they
  already are, for results). The archive manifest carries them as today's
  attempts.
- The task's **input** stays reconstructed, not copied (core/task_record.py) -
  exact, because completed results never change.

## 2. The evidence chain - tamper-evident executions

The run graph's hash chain deliberately leaves execution out ("commits
describe what should run; execution … is never part of a hash") - a graph
version must not change because a task finished. Executions get a chain of
their own, per run:

```
evidence[0] = H(record_0)
evidence[n] = H(evidence[n-1] + H(record_n))
```

- Appended when an attempt finishes (the record is final then), in one Redis
  step with the record itself (atomic script, the run's hash slot).
- The run state keeps the head (`evidence_head`, `evidence_count`); the
  manifest stores the chain.
- **Verified with the history**: "history verified" covers both - the plan
  (graph commits) and what happened (evidence). The report's `history` gets
  `evidence: {records, verified, problems}`.
- Records reference blobs by hash, so the chain covers the outputs and files
  too: change a stored stdout and its blob's hash no longer matches.
- Outside the run: the head can be written somewhere else as well (a log, a
  signed timestamp, a second bucket) - optional, for audits that need proof
  against someone with access to the store.

## 3. Files

A file record - one per file a task read or wrote:

```json
{"role": "input", "path": "/data/letters/2026-11-30.pdf", "sha256": "…", "size": 482113,
 "mime": "application/pdf", "content": {"$blob": "sha256:…"} | null, "by": "file/v1 load"}
```

**Inputs** - recorded by the handlers that read them:

- `file/v1` (load, load multiple) - the files it read;
- images and documents given to models (section 4);
- search results' documents (docs/design/search.md - already hashed there).

**Outputs** - two ways, both opt-in per task:

```yaml
- name: render
  type: shell
  params: {command: pandoc, args: ["letter.md", "-o", "letter.pdf"]}
  outputs: [letter.pdf]          # these are collected, hashed, stored
  # or: workdir: capture         # a fresh folder per attempt; whatever is in it afterwards
```

- `outputs:` is precise and cheap; `workdir: capture` catches everything
  (agents do not always say what they will write) - the task runs in a fresh
  directory, its contents are recorded afterwards (size limits apply).
- A recorded output is a value like any other: later tasks can refer to it
  (`${render.files.letter.pdf}` - a reference to the stored bytes), so a
  workflow can pass files between tasks on different workers without a shared
  disk.

**Content** - stored as blobs (same store, same content addressing, same move
to the archive / S3). Whether the bytes are kept:

```yaml
# gleitzeit.yaml (server default)            # per workflow, if the server allows
audit:                                       audit:
  files: metadata      # off | metadata | content      files: content
  max_file_size: 20MB
  env_values: false
```

`metadata` (default): path, hash, size, type - enough to say *which* file
(compare a hash with the file on disk later). `content`: the bytes too - the
audit can show exactly what the agent saw, and a replay can use the same bytes
again (like search evidence) even if the file has changed.

## 4. Images and documents for models

`ollama` and `openai` (and vLLM through it) take images:

```yaml
- name: describe
  type: ollama
  params:
    model: qwen2.5vl
    prompt: "What does this X-ray show?"
    images: ["${scan.files.image.png}", "/data/scans/42.png"]   # a recorded file, a path, a URL
```

The handler reads them (or takes the stored bytes), passes them on in the
provider's format, and records them as input files (section 3). OCR is the
same pattern: a document in, text out - the Files tab shows both side by side.

## 5. Agents

"An agent" in a run is not one thing; the record makes it visible from what
exists:

- an **agent loop** (`gz.agent`, docs/patterns/agent.md): a loop whose rounds
  are a model call (the decision) and a tool task - its scope in the graph
  already groups them;
- a **model task** whose answer drives later tasks (routing, planning);
- an **author** of tasks added while the run runs (`added_by`, the commit's
  author and cause).

The agent view joins them per agent, round by round: the model call (model,
digest, prompt / messages - stored as for any task input -, answer, tokens) →
the decision → the tool executions (section 1, with their files) → the tasks
it added (commits). A commit made by an agent can name the task whose answer
proposed it (`cause: {task: "decide[3]"}`), linking a command to the model
call that proposed it.

Nothing here needs a new kind of record beyond sections 1-3 and a `cause.task`
in commits; the view is derived.

## 6. In the UI

- **Files** tab on the run page: inputs and outputs - task, role, path, size,
  type, hash; images and PDFs previewed; text side by side with its source;
  open / save the stored bytes; a link to the object in S3 where the archive is
  S3. Files with only metadata say so.
- **Agents** tab: per agent a timeline - decision → action → evidence; model
  calls with tokens, commands with exit code and output, files seen and
  produced, tasks added. A run without agents does not show the tab.
- **Task page**: the **Attempts** tab shows each execution record in full
  (command, cwd, env names, exit code, output per attempt); a verified mark per
  record.
- **History**: "history verified" covers plan and evidence.

## 7. API, report, archive

- `GET /tasks/{id}/attempts` - the records (extended);
  `GET /workflows/{id}/files` - every file record of the run;
  `GET /files/{sha256}` - the stored bytes (where kept, with the run's access);
  `GET /workflows/{id}/agents` - the derived agent view.
- Report: `files` (counts, inputs / outputs), `history.evidence`, per task the
  number of executions; Markdown: a short "what was executed" section.
- Archive: the manifest carries records and the evidence chain; file contents
  are blobs (`blobs/sha256/…`) - kept and removed by the same rules
  (`keep_in_archive_days`, mark and sweep).

## 8. Privacy and limits

- File contents are off by default (metadata only); per server, narrowed per
  workflow - a workflow cannot switch on what the server switched off.
- Environment values never stored by default; names always.
- Masking: URL query values, `Authorization`-like arguments, values of keys
  named `*key*`, `*token*`, `*secret*`, `*password*` in commands and params.
- Size limits per file and per run; a file over the limit is recorded with
  metadata and `content: "too large"`.
- Encryption at rest is the store's (S3 server-side encryption, an encrypted
  disk); retention the archive's. Deleting a run removes its records and - by
  mark and sweep - contents no other run references.
- Patient data and the like: `audit.files: content` should be a conscious
  setting per deployment; the docs say so plainly.

## 9. Testing

- Execution records: a failing-then-succeeding shell task keeps both attempts'
  output; records survive archiving and read back identical.
- Evidence chain: verified for a normal run; a changed record, a changed blob,
  a removed record are each detected; crash between record and chain append
  is impossible (one atomic step) - test the script.
- Files: metadata vs content mode; the same file in two runs stored once;
  outputs via `outputs:` and `workdir: capture`; size limits.
- Masking: a table of commands / URLs / params and what must not appear.
- Images: a vision model run with a recorded image (skipped without one).
- Replay with recorded content uses the stored bytes.

## Order

1. **Execution records for shell** - every attempt with full output and
   context (section 1). Smallest step, closes the clearest gap.
2. **Evidence chain** (section 2) - verified with the history.
3. **File records** - inputs from `file/v1`, metadata mode; then content mode
   and outputs (`outputs:`, `workdir: capture`).
4. **Images for models** (section 4).
5. **Records for the other handlers**, `cause.task` in commits.
6. **UI** - Attempts in full, Files tab, Agents tab; API and report fields.

## Open questions - with suggested answers

- **`outputs:` or `workdir: capture`?** Both; `outputs:` first (precise,
  simple), capture for agent-written shell tasks.
- **Store file contents by default?** No - metadata by default, content opt-in
  (privacy, size).
- **Evidence chain per run or global?** Per run (like the graph) - runs are
  archived, replayed and deleted independently; an external anchor for the
  head covers the "global" need.
- **Replay: re-read a file or use the recorded bytes?** Recorded bytes when
  kept (the run sees what it saw before); re-read when replaying from the
  reading task (as search: replay from the search task to search again).
- **Sandboxing** (agents running shell in containers) is related but separate:
  this design records what ran; where it may run is a different decision.
