# Design draft: run reports

Status: **draft** - not implemented. For discussion.

## Why

Gleitzeit should orchestrate and record; the actual logic lives elsewhere -
local scripts and files (`shell`, `python`), local LLMs (`ollama`, `vllm`, the
Claude Code CLI). What is missing is a **human-readable record of a run**: what
was asked, what came out, what failed - readable without the UI or the API,
next to your other files, and still there in a year.

A report is a **static Markdown template** in the workflow definition. When the
run ends, Gleitzeit fills in the values and stores the result with the run
(and optionally as a local file). The template decides what goes into it;
Gleitzeit does not generate text.

Goals:

- **Auditing:** every run (completed, failed, cancelled) gets its report; it is
  immutable once written and archived with the run.
- **Local files:** the report can be written as a `.md` file - readable,
  diffable, versionable without Gleitzeit.
- **Decoupling:** the report only *reads* results. Logic stays in the tasks;
  LLM-written text comes from a task and is *embedded* by the report.

Not goals: a template language (no loops or conditions), reports written by an
LLM, HTML/PDF output (a Markdown file can be converted by other tools).

## In a workflow

```yaml
name: claude-text
tasks:
  - name: draft
    type: shell
    params: {command: claude, args: [-p, "Write a paragraph about ...", --tools, ""]}
  - name: edit
    type: shell
    depends_on: [draft]
    params: {command: claude, args: [-p, "Improve:\n\n${draft.stdout}", --tools, ""]}

report: |
  # ${edit.stdout|first_line}

  Run ${run.id} - **${run.status}** in ${run.duration}

  ## Final text
  ${edit.stdout}

  ## Draft
  ${draft.stdout}

  ${run.errors}

report_file: claude-text/${run.started|date}-${run.id}.md    # optional
```

In Python:

```python
@gleitzeit.workflow(report=REPORT_TEMPLATE, report_file="digests/${run.id}.md")
def digest(count=3):
    ...

run = digest.run()
print(run.report)
```

## Template

The same references as in task parameters, plus run information and a few
formatters.

| Reference | Value |
|---|---|
| `${task}`, `${task.field}`, `${task.rows.0}` | a task's result (as in params) |
| `${run.id}`, `${run.name}`, `${run.status}` | the run |
| `${run.started}`, `${run.finished}`, `${run.duration}` | times (local time of the server), duration as `1m 12s` |
| `${run.errors}` | a Markdown list of failed tasks with their errors (empty if none) |
| `${run.tasks}` | a Markdown table: task, status, duration, attempts |
| `${run.replay_of}` | the original run, for replays (empty otherwise) |

Formatters, after a `|`:

| Formatter | |
|---|---|
| `json` | the value as indented JSON in a code block |
| `first_line` | the first non-empty line of a text |
| `table` | a list of dicts as a Markdown table (columns from the keys) |
| `truncate:N` | at most N characters, with "... (M more)" |
| `date` | a timestamp as `YYYY-MM-DD` (for file names) |
| `default:text` | the text if the value is missing or empty |

How values are inserted:

- Strings as they are; numbers and booleans as text; dicts and lists as
  compact JSON (use `|json` or `|table` for readable output).
- **A value that is missing** (the task failed, was skipped, blocked or
  cancelled; the field does not exist) does **not** break the report: it
  becomes a visible marker, e.g. `⟨no result: edit failed⟩`, unless
  `|default:...` is given. The report of a failed run is the one needed most.
- `${name}` where `name` is no task (and not `run`) stays text, as in params;
  `$${...}` is a literal `${...}`.
- The rendered report is limited to 1 MB; larger values are cut with a marker.

## When and where it is rendered

**Once, when the run reaches its final status** - completed, completed with
skips, failed, cancelled, or rejected by validation.

A run currently ends in five places (the WorkflowLoader on a validation
error; the DependencyWorker on a task failure, on completion and on cancel;
the API on cancel). All of them call `mark_finished()`, some of them *before*
writing the final status. Proposal:

1. `mark_finished()` becomes the one place that says "this run ended": the
   call sites write the status first, then call it. It adds an entry to a
   `workflow:finished` stream (next to the existing finished index).
2. A **ReportWorker** (one consumer group, like the other workers) reads that
   stream, renders the report (`core/report.py`), stores it, writes the file,
   acknowledges. At-least-once: rendering is idempotent; a crash means it is
   rendered again.
3. Rendering waits for nothing else: if the state is not final yet (a race
   with a late write), the message is retried shortly after.

Rendering never changes the run: errors while rendering (a bad formatter
argument, a file that cannot be written) are logged and noted in the report
itself (`⟨report error: ...⟩`), the run's status stays as it is.

Why a worker and not inline at the five places: one implementation, crash-safe
through the stream, and slow work (reading large results, writing files) is
not added to the path that finishes runs.

## Storage

- **Redis:** the rendered text in the run's state (`report`, `report_at`);
  above the blob threshold (64 KB) through the blob store like large results.
- **Archive:** the manifest gets the report - archived runs keep it; manifests
  are immutable, so the archived report is final.
- **`report_file`:** written atomically (temporary file, then rename), never
  overwriting a different run's file. Relative paths are relative to
  `reports.dir` (default `~/.gleitzeit/reports`); the path may use `${run...}`
  references only (not task results - no paths from data).

Security - anyone who can submit workflows (an agent, too) decides the path:
relative paths may not leave `reports.dir` (`..` is rejected); absolute paths
only below directories listed in `reports.allowed_dirs` (empty by default).
The file is written as the Gleitzeit user.

## Resume and replay

- **Replay** is a new run: it gets its own report (from its - possibly
  corrected - definition), with `${run.replay_of}` pointing to the original.
  Comparing two reports is a plain diff of two files.
- **Resume** (`retry`) makes a failed run active again; when it ends again,
  the report is rendered again. The earlier report is kept as `report.1`
  (audit: what did it look like when it failed?), the file as `...-1.md`.

## Reading reports

| Where | How |
|---|---|
| API | `GET /workflows/{id}/report` - `text/markdown`; `?format=json` adds status and render time; archived runs from the manifest |
| CLI | `gleitzeit report <workflow-id>`; `gleitzeit submit --show-report x.yaml` |
| UI | a "Report" tab on the workflow page, rendered Markdown |
| Python | `run.report`; `client.get_workflow_report(id)` |

The UI renders Markdown **safely**: no raw HTML from the report (task results
are untrusted - an LLM or a web page may produce `<script>`). A small
Markdown renderer plus escaping, vendored like htmx (no CDN).

## Validation

In the loader, like everything else (also `POST /workflows/validate`):

- the template parses; formatters and their arguments are known;
- `${run.x}`: `x` is a known run field;
- `${name...}` where `name` is no task: a warning (a typo?), as in params;
- `report_file`: only `${run...}` references, no `..`, absolute paths only in
  `reports.allowed_dirs`.

A report may refer to any task - no `depends_on` needed, it is rendered after
all of them.

## Implementation plan

1. `core/report.py`: parse and render a template against a run (live or a
   manifest); formatters; size limit. Unit tests without Redis.
2. Loader: `report` / `report_file` in the definition, validation.
3. `mark_finished()` ordering at the five call sites; `workflow:finished`
   stream; `ReportWorker` (registered in `serve`, Docker).
4. Storage in the state / blob store; archive manifest field.
5. API endpoint, CLI commands, Python (`run.report`, builder arguments).
6. UI tab with the safe Markdown renderer.
7. Docs (`docs/features/reports.md`), examples (the Claude and HTTP examples
   get a report), changelog.

Tests end to end: completed, failed (missing values marked), cancelled,
validation-rejected, resume (two versions), replay, archived run, file
written / path rejected.

## Open questions - with suggested answers

Not decided yet. Each has a suggestion to start from; to be confirmed or
changed before implementing.

1. **Resume: keep the earlier report, or replace it?**
   *Suggestion: keep it* (`report.1`, file `...-1.md`). The point of reports
   is auditing - what the run looked like when it failed is part of its
   history. Costs little: resumes are rare.

2. **Default directory of `report_file`: `~/.gleitzeit/reports`, or where
   the workflow was submitted from?**
   *Suggestion: `reports.dir`, default `~/.gleitzeit/reports`.* The server
   writes the file, and it may run on another machine than the client - the
   client's directory is not reachable there. To have reports next to your
   project, set `reports.dir` (or add the project to `reports.allowed_dirs`
   and use an absolute path). `gleitzeit report <id> > file.md` also works
   from anywhere.

3. **Per-task notes (`note:` template per task)?**
   *Suggestion: not now.* `${run.tasks}` and the report template cover it;
   notes can be added later without changing anything else. Revisit if
   reports get long with many similar tasks.

4. **Are the formatters enough?**
   *Suggestion: start with the six* (`json`, `first_line`, `table`,
   `truncate:N`, `date`, `default:...`) and add `bullets` (a list of strings
   as a Markdown list) - lists of strings are common results (file names,
   findings). More only when a real report needs them; each one is small.

5. **Report for runs rejected by validation?**
   *Suggestion: yes, a minimal one* - name, id, time, status "rejected" and
   the validation errors (`${run.errors}`), task references marked as
   missing. Rejected runs are part of the audit trail too (e.g. a workflow an
   agent generated). Only if the template itself is invalid: a fixed minimal
   report with the error, since the template cannot be rendered.
