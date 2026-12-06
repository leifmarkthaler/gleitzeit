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
| `outcome` | the number of tasks per status, attempts, `errors` (task, error - cut at 2,000 characters - attempts, retry decision) |
| `tasks` | every task, also map and loop instances: name, `task_id`, type, status, `started_at`, `finished_at`, `duration_s`, attempts, `scope`, `added_by` (definition, map, loop, added) - without results (at most 1,000, then `tasks_omitted`) |
| `history` | `versions`, `verified`, `problems`, `backup` (where there is an archive) |
| `lineage` | `replay_of`, `replays` |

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

Design: [docs/design/reports.md](../design/reports.md).
