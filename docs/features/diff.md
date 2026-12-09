# Comparing two runs

`gleitzeit diff` compares two runs task by task - any two runs, live or
archived, including the tasks that exist only at runtime (map items, loop
iterations, tasks added while running). Typically a replay against its
original: what came out differently, and where it started.

```bash
gleitzeit diff workflow-9f2a                  # a replay against the run it replays
gleitzeit diff workflow-41c0 workflow-9f2a    # any two runs
gleitzeit diff A B --task summarize           # the values of one task in both
gleitzeit diff A B --json
```

```
A workflow-41c0... (completed, archive)
B workflow-9f2a... (completed, redis)
scope outputs - complete - different
run: status same, result differs, checks same

Root divergences:
  summarize                definition changed (params.prompt)
  fetch[7]                 same recorded input, different output

Other differences:
  report                   upstream changed: summarize

44 tasks: 1 local_modification, 1 unexplained, 1 propagated, 41 same; 38 reused
```

## What is compared

Tasks are matched by name (`fetch[3]`, `critique#2`, `outer[1].inner[0]`).
Per task, each observed on its own:

- **definition** - protocol, method, parameters (a Python task's code, a map
  item's value), dependencies; for a map or loop its list, limits, join, body;
- **input** - the *input fingerprint*: a hash of the parameters as the task's
  handler received them (references and the dependencies' results filled in)
  and the files it read - a dependency's change in a field the task does not
  read leaves it unchanged (a Python task receives whole results in
  `inputs`); the same fingerprint a replay uses to decide reuse;
- **output** - by SHA-256 (large values by their blob digest, not read);
- **files read / written** - names and SHA-256;
- **status** - and the error.

Timings, attempts, ids and workers are never differences. Whether a task was
reused from the other run (`reused_from`) is shown; equality is still checked.

**Equal input fingerprints mean equal recorded inputs** - not necessarily
equal actual inputs. Not seen: package versions, environment variables, a
model's version at its provider, external sources, sampling.

## Why a task differs

| Classification | |
|---|---|
| `local_modification` | its definition changed (also below another change) |
| `propagated` | its recorded input changed because a task it depends on came out differently ("upstream changed" - not "caused by") |
| `external_input_change` | a file it read changed |
| `unexplained` | same recorded input, different output: a model answered differently, a source changed, code is not deterministic - the engine cannot tell which |
| `status_only` / `files_only` | same output, another status / other written files |
| `only_in_a` / `only_in_b` | the task exists in one run only |
| `not_expanded` | an item of a map or loop that the other run reused whole (same output) - not a difference |
| `incomplete` | not finished - unknown |

**Root divergences** are differing tasks none of whose dependencies came out
differently: where the runs started to differ.

## Scopes and exit codes

What counts for "the runs differ" (`--scope`):

| Scope | Counts |
|---|---|
| `result` | the run's `result:` and status |
| `checks` | the checks' outcome: problems and warnings (info notes such as "a replay" not) |
| `outputs` (default) | per task output, status, written files; tasks in one run only |
| `all` | also definition, input fingerprint, files read |

`--ignore PATTERN` (repeatable) leaves tasks out by name: `*` and `?` are
wildcards, brackets are literal - `fetch[*]` is every item of `fetch`.
Ignored differences are still listed. There is no "ignore nondeterministic":
to leave a model task out, name it.

Exit code: **0** no difference in the scope, **1** different, **2**
inconclusive (a run not finished, a run that kept changing while it was
read) or an error - usable as a CI gate:

```bash
gleitzeit diff $BEFORE $AFTER --scope result     # did the refactoring change the result?
```

A comparison never concludes "same" from incomplete evidence:
`comparison_complete` says whether every task could be compared.

## In the UI and the report

The run page has a **Compare** tab: a replay is compared with its original
at once, any other run with a run id given (A before, B after). Root
divergences first; a row opens that task's values in both runs. The History
tab's replays have a *compare* link.

A replay's report (`gleitzeit report`, the Report tab) has a short section
*Against the original*: the outcome, the root divergences and the counts
(`lineage.against_original` in the JSON report).

## API and Python

```
GET /workflows/{a}/diff/{b}?scope=outputs&ignore=fetch[*]&only=changed|all
GET /workflows/{a}/diff/{b}/tasks/{name}       one task's values: JSON as paths, text as a line diff
```

```python
d = await client.diff_runs(a, b, scope="outputs", ignore=["fetch[*]"])
d["outcome"], d["roots"], d["tasks"], d["summary"]["counts"]
v = await client.diff_task(a, b, "summarize")
```

On the server: `gleitzeit.core.diff.diff_runs(redis, a, b)`. Design and its
reviews: [decisions/diff.md](../decisions/diff.md).
