# The run's result and its report

Every run has a **result** - what it returns - and a **report**: one summary
of the run, as a structured object or as Markdown. Running, completed,
failed, cancelled, refused or archived runs alike.

## The result: `result:`

The definition says what the run returns:

```yaml
name: answer
tasks:
  - name: facts
    type: python
    params: {code: "result = ['Redis Streams', 'consumer groups']"}
  - name: answer
    type: ollama
    depends_on: [facts]
    params:
      model: qwen3.5:4b
      prompt: "Explain in one sentence: ${facts}"
result: ${answer.response}
```

- A reference as in task parameters - `${task}`, `${task.field}`,
  `${task.list.0}` - or a mapping of named references:
  `result: {answer: "${answer.response}", sources: "${search.passages}"}`.
- Tasks of the definition only (a map's or loop's name for its collected
  result). Checked when the run is loaded - a wrong reference refuses the
  run, and its report says why.
- **Without `result:`** the result is the output of the **leaves** - the tasks
  nothing depends on - as `{name: value}`.
- **In Python** what the workflow function returns becomes `result:`
  (`return stats(numbers())["total"]` -> `result: ${stats.total}`).
- A result that is not there - the task failed, was skipped, is not finished
  - is reported as such, with the reason.

## The report

```bash
gleitzeit report <run id>              # Markdown
gleitzeit report <run id> --json       # the object
curl -H "X-API-Key: $(gleitzeit token)" "http://localhost:8000/workflows/<run id>/report?format=markdown"
```

```python
run = hello.run()
run.result                 # the result
run.report                 # the report object
run.report_markdown()      # the same as Markdown
```

| Field | |
|---|---|
| `report` | the format's version (1) |
| `describes` | the history head the report was made from (`head`, `version`) |
| `run` | id, name, status, submitted / started / finished, `duration_s`, `replay_of`; `rejected: true` for a run refused by validation |
| `definition` | `as_submitted` (also for a refused run) and its content address |
| `result` | `from` (`result` or `leaves`), `reference`, `available`, `value` - or, above 64 KB, `preview` and `size` (the whole: `GET /workflows/{id}/result`); `reason` / `missing` when not available |
| `outcome` | the number of tasks per status, attempts, `errors` (task, error - cut at 2,000 characters - attempts, retry decision), `checks` (how many per severity) |
| `checks` | what stands out in the run - see below |
| `tasks` | every task, also map and loop instances: name, `task_id`, type, status, `started_at`, `finished_at`, `duration_s`, attempts, `scope`, `added_by` (definition, map, loop, added) - without results (at most 1,000, then `tasks_omitted`) |
| `history` | `versions`, `verified`, `problems`, `backup` (where there is an archive) |
| `files` | the files of the run: task, name, `sha256`, size, type (Markdown: *Files*) |
| `lineage` | `replay_of`, `replays` |

## Checks

What stands out in a run, found from its record - no model, nothing leaves
the machine, the same run always gives the same checks. Each is
`{kind, severity, task, evidence}`; `severity` is `problem` (something is
missing or wrong), `warning` (it went through, but not cleanly) or `info`:

| Kind | Severity | |
|---|---|---|
| `failed` | problem | a task failed for good |
| `gap` | problem | a map or loop completed with incomplete items - a tolerant join (`all_done`) put `None` in the result for them |
| `history` | problem | the history does not verify |
| `timeout`, `lost`, `unavailable` | warning | a task needed more than one attempt: an attempt timed out, was lost (its worker died), or the model endpoint was refused by the circuit breaker |
| `discarded` | warning | an attempt completed, but did not count: the task had completed by another attempt, or was cancelled, first - it ran twice |
| `invalid` | warning | a `json/validate` step found the data not valid (`on_invalid: keep`) |
| `invalid_json`, `interrupted`, `error` | info | an earlier attempt had no valid JSON, was interrupted by a restart, or failed otherwise - the task completed later |
| `queued` | info | tasks waited at least 30 s for a slot of a model endpoint (`max_concurrent`) |
| `skipped`, `blocked` | info | a validation skipped steps; steps did not run because something before them stopped |
| `reused` | info | a replay took the results of the run it replays |

Instances of one step with the same finding are combined - `extract[*]`,
with how many and which:

```json
{"kind": "gap", "severity": "problem", "task": "papers",
 "evidence": "2 of 10 items incomplete - the result has None for them (join: all_done); failed: categorize[2], categorize[8]"}
{"kind": "queued", "severity": "info", "task": "extract[*]", "count": 8,
 "evidence": "8 tasks waited for a slot, up to 542 s: extract[2], extract[3], ..."}
```

The workflow page shows them as a chip - "2 problems · 5 warnings" - that
opens the report; the Markdown report has a *Checks* section. The lists
(*Results*, *Workflows*) show a mark after a status that looks clean - red
for problems, orange for warnings, not after "failed" or "cancelled", which
say it already - linking to the report: the summary is computed once
when a run finishes and kept with it (`checks` in the run's state and in
`GET /workflows/list`), so a list does not build every run's report. Runs that
finished before checks existed get theirs when the archiver starts (the 500
newest that are not test runs).

**Computed, not stored.** The report is made from the run's data when it is
asked for - live from Redis, archived from the run's manifest, the same code
for both. Completed results do not change and the history is hash-chained,
so two reports of the same history head are identical; after a resume the
head moves on and the report says which state it describes.

A run refused by validation never started; its report has `rejected: true`,
the validation error in `outcome.errors` and the definition as submitted -
what was refused stays on record (a workflow an agent wrote, for instance).

**In the UI** the *Results* page lists the newest runs with a preview of their result; the workflow page shows the **Result** (a long one scrolling at a set height; icons to show JSON as text or as a tree, to expand it, to copy it and to open it formatted in its own tab - there also the raw value; a large one as a preview, with *Show all*) (with where it comes
from, the outcome in one line, a link to the Markdown report) and the
**Definition** as submitted - for a refused run opened, with the reason.

Design: [docs/decisions/reports.md](../decisions/reports.md).
