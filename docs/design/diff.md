# Design: comparing two runs (diff)

Status: **approved, frozen** (2026-12-09) after two design reviews (ChatGPT:
fingerprint semantics, observed changes kept apart from explanations,
completeness, scopes instead of "ignore nondeterministic"; then snapshot
consistency, determinism and symmetry as acceptance tests). Being built on 0.5.4.

## Why

A replay (docs/features/replay.md) creates a second run next to the first,
and the lineage says which tasks were *defined* differently - but not what
came out differently. Today answering "what changed between these two runs?"
means opening both and comparing task by task by hand: after every replay
with corrected code, after a new model or prompt, when the same workflow gave
two different answers - and, for an extension like satzbau, between two
drafts of a text.

Observability tools compare *experiments* (a dataset through two
configurations); here the unit is two executions of one workflow, including
tasks that exist only at runtime (map items, loop iterations, tasks added by
agents), live or archived.

The diff **observes and classifies**; it does not evaluate (no semantic
similarity, no judgement whether a difference matters) and it does not
cache (section 9).

## 1. What is compared

Two runs, A and B - typically an original and its replay, but any two. Both
are read as **manifests** (`core/archive.build_manifest` for a run in Redis,
the stored manifest for an archived one), so live and archived runs are
compared by the same code with the same semantics. Each manifest's identity
goes into the result: run id, status, the history head (commit address and
version), and when it was read.

Run level: status, result (`result:`), checks, task counts, the definition
(changed / added / removed tasks, as the lineage).

Per task - each an **independent observation** (section 3):

| Aspect | Observed by |
|---|---|
| definition | the signature replay uses (`core/replay._signature`: protocol, method, params, dependencies; for a map/loop its list, limits, join, body). Python code is in `params.code`, a map item's value is in the instance's params - both are part of it |
| input | the input fingerprint (section 2) |
| output | SHA-256 of the result (canonical JSON; a blob reference already carries its digest - large values are not loaded) |
| input files | the files the task read: names and SHA-256 |
| output files | the files it wrote: names and SHA-256 |
| status | completed / failed / skipped / ..., and the error text |

Provenance, shown, not an observation: `reused_from` (B took A's result).
Equality is still checked by digest, not assumed from reuse.

Never a change, shown for information: timings, attempts, task ids, worker,
execution ids.

## 2. The input fingerprint

**Superseded** by `gleitzeit-input-fingerprint/2` ([replay.md](replay.md),
section 1; `core/fingerprint.py`): the resolved parameters as the handler
receives them and the files read - shared by the diff, the replay's reuse
by check and map/loop instance reuse. The v1 text below is kept as the
record.

What a task received is its definition with its dependencies' results filled
in (`core/task_record.get_input` reconstructs it so). The diff does not
reconstruct inputs; it hashes a **canonical object** of what determines them:

```json
{"format": "gleitzeit-input-fingerprint/1",
 "definition": "<signature digest>",
 "dependencies": {"extract": "sha256:...", "fetch[3]": "sha256:..."},
 "input_files": {"notes/a.pdf": "sha256:..."}}
```

`input_fingerprint = sha256(canonical JSON of it)`. Dependencies by key with
their output digests; a missing result is `{"missing": true}` - never the
same as an explicit `null` result. The format is versioned.

What equal fingerprints mean - stated in the API docs and in the output:
**equal recorded inputs**, not necessarily equal actual inputs. Not seen:
package versions and anything imported, environment variables, the model's
version on the provider's side, external sources (web pages, APIs), sampling.
The other direction: a dependency's output may differ in a field the task
never reads - its fingerprint differs anyway.

Not a cache key (section 9).

## 3. Observations and their classification

Per task the observations are kept as flags; a primary classification is
derived for display; nothing is dropped:

```json
{"key": "summarize",
 "changes": {"definition": true, "input": true, "output": true,
             "input_files": false, "output_files": false, "status": false},
 "classification": "local_modification",
 "root": false,
 "changed_upstream": ["extract"],
 "reused_from": null}
```

Classifications (first that applies):

| Classification | Meaning |
|---|---|
| `only_in_a` / `only_in_b` | the task exists in one run only |
| `local_modification` | its definition changed - also when an ancestor changed too |
| `external_input_change` | a file it read changed (same definition, same upstream outputs) |
| `propagated` | its recorded input changed because a dependency's output changed |
| `unexplained` | same recorded input, different output (a model sampled differently, a source changed, code is not deterministic - the engine cannot tell which) |
| `status_only` / `files_only` | same output, different status / different written files |
| `same` | no observation differs |

A definition that changed with an **unchanged output** is reported as such
(`changes.definition` without `changes.output`) - the case a refactoring test
wants to see.

**Root divergences**: differing tasks none of whose dependencies differ - the
earliest observed differences along each dependency path. A `local_modification`
below another difference is not a root but is listed as such anyway.
Dependencies are observed, not causal: a propagated difference *may* follow
from its upstream change; the diff says "upstream changed", never "caused by".

## 4. Completeness

A live run may be pending, a result may be missing, the graph may still
grow. The result has `comparison_complete` and per task the state of each
value: `present`, `null`, `pending`, `absent` (no such task), `unavailable`
(e.g. a blob no longer readable). Equality is never concluded from
incomplete evidence: an aspect that cannot be read is `unknown`, and a
comparison whose scope (section 6) contains an unknown is **inconclusive**
(exit code 2).

## 5. Values of one task (on request)

The overview compares digests only. For one task, on request: JSON - a
structural diff (paths added / removed / changed, `$.items[3].title`); text -
a line diff; written and read files - names and digests, a text file as a
line diff. All bounded in size, with an explicit truncation marker.
Comparison by sentence or document structure stays out of the engine - it is
domain-specific (satzbau builds it on this API).

## 6. Scopes, exclusions, exit codes

What counts for "the runs differ" is chosen, not guessed:

| Scope | Differences that count |
|---|---|
| `result` | the run's `result:` value and the run status |
| `checks` | the run's checks: their outcome - problems and warnings (info notes such as "a replay" are shown, not compared) |
| `outputs` (default) | per task: output, status (with error), written files; tasks only in one run |
| `all` | also definition, input fingerprint, read files |

`--ignore KEY_PATTERN` (repeatable) excludes tasks by key: glob syntax on
the key, where `[` `]` are **literal** (map item keys contain them) and only
`*` and `?` are wildcards - `fetch[*]` means every item of `fetch`, not a
character class. Ignored differences are still counted and listed in the
result (`ignored`), never hidden.

There is no "ignore nondeterministic": the engine cannot prove that a
difference came from sampling. To leave a model task out, exclude it by name.

Exit code as `diff`: **0** no difference in the scope, **1** differences,
**2** error or inconclusive.

## 7. Interfaces

**API**

    GET /workflows/{a}/diff/{b}?scope=outputs&ignore=fetch[*]&only=changed|all
    GET /workflows/{a}/diff/{b}/tasks/{key}           the values of one task (section 5)

**Python**: `await client.diff_runs(a, b, scope="outputs", ignore=[...])`.

**CLI**

    gleitzeit diff <a> <b> [--scope outputs] [--ignore 'fetch[*]'] [--all] [--json]
    gleitzeit diff <b>                       # B against the run it replays (replay_of)
    gleitzeit diff <a> <b> --task summarize  # values of one task

**UI**: on a replay's page "Compare with original"; on any run "Compare
with..."; the differing tasks with their classification, root divergences
first, a click opens the value diff.

**Report**: a replay's report gets a short section against its original:
root divergences and the counts per classification.

## 8. Example

```
$ gleitzeit diff workflow-9f2a
workflow-9f2a (replay) vs workflow-41c0 - scope outputs - complete
status completed / completed, result differs

Root divergences:
  summarize        local_modification   (params.prompt)
  fetch[7]         unexplained          (same recorded input, different output)
Propagated:
  review           upstream: summarize
  report           upstream: summarize, review
Same: 41 tasks (38 reused)
exit 1
```

## 9. Not in this design

- **Reuse by fingerprint across runs (a cache)** - needs its own semantics
  and stronger guarantees (model tasks: a hit reuses one sampled answer).
- Semantic similarity of texts, judging differences - evaluation, a layer
  on top (a check, an eval tool, satzbau).
- More than two runs; versions of one run's history (the history lists them).

## 10. Build order and acceptance tests

Core (manifests -> observations -> classification -> scopes) -> API -> CLI ->
UI -> report section.

Tests, each against live and archived manifests (parity):

- identical runs; a replay that reused everything; a changed prompt with an
  identical output (`definition` without `output`);
- same recorded input, different output (`unexplained`, a root); independent
  changes at an ancestor and a descendant (both `local_modification`, one root);
- a changed input file (`external_input_change`) and a changed written file
  (`files_only`); status only;
- a map whose list changed (items added, removed, changed); runtime tasks
  added in one run; nested keys (`outer[1].inner[0]`, `critique#2`);
- explicit `null` vs missing result; a pending live run (inconclusive, exit 2);
- a large blob compared by digest without reading it;
- canonical hashing (key order, floats) and stable output order;
- value diffs truncated with a marker;
- CLI: exit codes per scope, `--ignore` with literal brackets, ignored
  differences still listed, counts per classification;
- **snapshot consistency**: a run that changes while its manifest is read is
  read again (its state, history head and last event the same before and
  after), else the comparison is marked inconsistent - never a mixed state;
- **determinism**: the same two immutable manifests give the same structured
  result, byte for byte (ordering included);
- **symmetry**: B against A gives the same classifications and counts as A
  against B, with `only_in_a` / `only_in_b` swapped.
