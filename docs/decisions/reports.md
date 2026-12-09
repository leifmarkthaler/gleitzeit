# Design: the run's result and its report

Status: **built** (0.3.3, on the branch): `result:`, the report object, its
Markdown, the API endpoint, the CLI command, `run.report`, the UI's Result and
Definition sections. Not yet: the optional template (part 2 of section 5).
User documentation: [features/reports.md](../features/reports.md).

## Why

A run is recorded in detail - every task, attempt and input, a hash-chained
history, an archive - but nothing *summarises* it:

- **The server does not know a run's result.** A definition has `name`,
  `description`, `version` and `tasks`; which task's output *is* the result
  is known only in a Python client (`run.result` - what the workflow
  function returned). The UI, the API and the archive cannot show it.
- **The definition is stored** (the history's first version) **but not
  shown** - the UI's workflow page has information, tasks, timeline, logs,
  history and replays, not what was submitted.
- **No single answer to "what happened in this run"** - for a person, an
  audit, or another program; today it means reading the state, the tasks,
  the history and the errors one by one.

The goal: every run - running, completed, failed, cancelled, rejected,
archived - has a **result** (where it has one) and a **report**: one
structured object that summarises it, and a Markdown text made from it.

## 1. The run's result: `result:`

The definition says what the run returns:

```yaml
name: answer
tasks:
  - name: search
    ...
  - name: answer
    ...
result: ${answer.response}
```

- A reference, as in task parameters: `${task}`, `${task.field}`,
  `${task.list.0}` - or a mapping of named references:
  `result: {answer: "${answer.response}", sources: "${search.passages}"}`.
- Only tasks of the definition (a map's or loop's name for its collected
  result - not a task inside a body). Checked at submit like parameters; no
  `depends_on` needed.
- **Without `result:`** the result is the output of the **leaves** - the
  tasks nothing depends on - as a mapping `{name: value}`, so every run has
  one; the report says where it came from (`"from": "leaves"`).
- **Python:** what the workflow function returns becomes `result:`
  (`return total(...)` -> `result: ${total}`, `return x["field"]` ->
  `${x.field}`). `run.result` then reads the server's result - the same
  value, now also visible to every other client.
- **Not available** - the task failed, was skipped, is not finished: the
  result says so (`{"available": false, "reason": "answer failed"}`); a
  mapping marks each missing part.

## 2. The report object

```json
{
  "report": 1,
  "describes": {"head": "sha256:4be1...", "version": 3},
  "run": {"id": "workflow-...", "name": "answer", "status": "completed",
          "submitted_at": "...", "started_at": "...", "finished_at": "...",
          "duration_s": 74.2, "replay_of": null},
  "definition": {"address": "sha256:91c0...", "as_submitted": {"name": "answer", "tasks": [...]}},
  "result": {"from": "result", "reference": "${answer.response}", "available": true,
             "value": "...", "size": 1840},
  "outcome": {"tasks": 14, "completed": 12, "skipped": 2, "failed": 0, "attempts": 15,
              "errors": []},
  "tasks": [
    {"name": "search", "type": "python", "status": "completed", "duration_s": 0.4,
     "attempts": 1, "scope": [], "added_by": "submitted"},
    {"name": "evidence[2]", "type": "ollama", "status": "completed", "duration_s": 6.1,
     "attempts": 2, "scope": [{"kind": "map", "task": "evidence", "item_index": 2}], "added_by": "map"}
  ],
  "history": {"versions": 2, "verified": true, "backup": "in_sync"},
  "lineage": {"replay_of": null, "replays": []}
}
```

- **`describes`** - the history head the report was made from. The report is
  a function of the run's data: completed results do not change, the history
  is hash-chained - two reports for the same head are identical (there is no
  "generated at" inside on purpose). After a resume the head moves on; a
  report says which state it describes.
- **`result.value`** in full up to the blob threshold (64 KB, like results);
  larger: a `preview` (the first 2,000 characters) and `"size"`, the value
  itself from the task's result (one click / one request away).
- **`outcome.errors`** - per failed task: name, the error (cut at 2,000
  characters), attempts, the retry decision.
- **`tasks`** - every task, also map and loop instances, without results (the
  report stays small; results are a request away). `added_by`: submitted, a
  map, a loop iteration, or added at run time (with the author).
- **`history.backup`** - `in_sync`, `behind` or `differs` (the archive's ref
  against the run's head), where there is an archive.

## 3. Computed, not stored

The report is **computed when asked for** - from the run in Redis, or from its
archived manifest:

- Everything it needs is already stored and immutable where it matters
  (results, attempts, the history). A stored copy could only go stale or
  disagree; computing it cannot.
- No new worker, no new stream, nothing on the path that finishes runs.
- A running run has a report too (`status: running`, the result "not
  finished") - the UI can show it while it runs.
- Cost: a few reads per request; the UI asks once per page. A cache keyed by
  the head can come later if needed.

Archived runs: the manifest holds everything (state, definition, tasks with
their state, the graph); the report is computed from it the same way.

## 4. Where it shows up

| Where | How |
|---|---|
| API | `GET /workflows/{id}/report` - JSON; `?format=markdown` the Markdown text |
| Client | `client.get_workflow_report(id, format="json")` |
| Python | `run.report` (the object), `run.result` (from the report) |
| CLI | `gleitzeit report <id>` (Markdown), `--json`; `gleitzeit submit --show-report` |
| UI | the workflow page: **Result** and **Definition** sections, the summary from `outcome` - its own change, after this |

## 5. Markdown

**A built-in Markdown text** made from the report object - the same for every
run, no template: title (name, status, duration), the result, the outcome and
errors, a task table (name, status, duration, attempts), the history line
(head, verified, backup) and the definition in a collapsed block. Readable
without Gleitzeit, diffable between two runs (a replay and its original).

**Later, optional: a template per workflow** (`report:` in the definition) -
the earlier draft: Markdown with `${...}` references to results and to the
report (`${run.status}`, `${result}`, `${outcome.errors}`), a few formatters
(`json`, `table`, `truncate:N`, `default:...`), missing values marked instead
of failing, and optionally a file (`report_file:`, only below configured
directories). Built on the report object; decided when a real report needs
more than the built-in one.

## 6. Cases

- **Failed:** the result is "not available", `outcome.errors` lists why.
- **Cancelled:** status `cancelled`; finished tasks with their results, the
  rest `cancelled`.
- **Rejected by validation:** the run never started - a report with status
  `rejected`, the validation errors in `outcome.errors`, the definition as
  submitted. (A rejected workflow - e.g. one an agent wrote - is part of the
  record too.)
- **Resumed (`retry`):** a new head; the report describes the new state; the
  earlier one can be recomputed from the history version.
- **Replay:** its own run and report, `lineage.replay_of` set; diffing two
  Markdown reports shows what changed.
- **Maps and loops:** a map's result is its list; instances appear in `tasks`
  with their `scope`.
- **A huge run** (thousands of tasks): `tasks` gets a limit (default 1,000,
  then `"tasks_omitted": N`) - the counts in `outcome` stay complete.

## 7. Implementation plan

1. `core/report.py`: `build_report(reader, workflow_id)` - from a live run or a
   manifest (the archive already has a reader for both); `markdown(report)`.
   Unit tests without Redis (a fake reader).
2. `result:` in the definition: loader validation, stored with the
   definition; the default from the leaves.
3. Python builder: the returned value becomes `result:`; `run.result` and
   `run.report` from the report endpoint (with a fallback for older servers).
4. API endpoint, client method, CLI command.
5. Docs (`docs/features/reports.md`), the examples' outputs, changelog.
6. Then the UI: Result and Definition sections, the summary.

Tests end to end: completed, failed, cancelled, rejected, resumed, replayed,
archived; a map and a loop as result; a large result (preview); `result:` as
a mapping; no `result:` (leaves).

## Open questions - with suggested answers

1. **The default without `result:` - the leaves, or no result?**
   *Suggestion: the leaves* - every run then has a result, and simple
   workflows need no extra line. A workflow whose leaves are not its result
   says so with `result:`.
2. **Store a copy of the report in the archive manifest?**
   *Suggestion: not now.* The manifest is immutable and holds everything the
   report is made from; a stored copy would be a second, redundant record.
   Revisit if computing reports of archived runs turns out slow.
3. **Errors in full?** *Suggestion: cut at 2,000 characters in the report*
   - the full error stays with the task.
4. **Report format versioning:** `"report": 1`, raised when a field changes
   meaning - other programs (and the UI) can rely on the shape.
