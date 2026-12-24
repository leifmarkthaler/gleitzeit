# Join rules

A task with dependencies says when it may run, based on how its dependencies
ended. Without `join` nothing changes: every dependency must complete. The
other task fields are in [workflows.md](../workflows.md).

```yaml partial
tasks:
  - name: tally                       # quorum: 3 of 5 agents are enough
    depends_on: [agent_0, agent_1, agent_2, agent_3, agent_4]
    join: {min_succeeded: 3}

  - name: invoice                     # merge after an exclusive choice (validation skip)
    depends_on: [ship_express, ship_standard]
    join: any_succeeded

  - name: report                      # runs whatever happened to a, b and c
    depends_on: [a, b, c]
    join: all_done

  - name: notify                      # best effort: its failure does not fail the run
    optional: true
```

| `join` | runs when | otherwise |
|---|---|---|
| `all_succeeded` (default) | every dependency completed | blocked if one failed, else cancelled if one was cancelled, else skipped |
| `all_done` | every dependency finished, however | - |
| `any_succeeded` | every dependency finished, at least one completed | none completed: blocked if one failed, else skipped |
| `{min_succeeded: N}` | N completed - it does **not** wait for the rest | N can no longer be reached |
| `first_succeeded` | the first one completed (= `{min_succeeded: 1}`) | none can complete any more |

When a task can never run, it is **blocked** if a dependency failed (or was
blocked), else **cancelled** if one was cancelled, else **skipped**. It passes
the decision on: its dependents are decided by *their* join rules, so a merge
further down can still run.

### cancel_remaining

With `min_succeeded` or `first_succeeded`, `cancel_remaining: true` cancels
the dependencies still open once the join fires - the other agents stop
(running ones within a second):

```yaml
  - name: answer
    depends_on: [model_a, model_b, model_c]
    join: first_succeeded
    cancel_remaining: true
```

The cancelled dependencies are absorbed by the join (the run ends
`completed_with_skips`). If another task depends on one of them as well, it is
cancelled with it - validation warns about that.

## Quorum, consensus, voting

Three things that are easy to confuse - in scientific and clinical work the
difference matters:

| | Means | In Gleitzeit |
|---|---|---|
| **Quorum** | wait until N tasks have *succeeded* - whatever they answered | `join: {min_succeeded: N}` (`gz.quorum`) |
| **Consensus** | wait until N tasks have given the *same* answer | not a join rule: a join rule sees how tasks ended, not what they answered. Collect the answers (a map, `all_done`) and compare them in the next task |
| **Voting** | collect every answer and decide by a rule (majority, threshold, ...) | `join: all_done` on the answers, then a task that counts them |

A quorum is not a majority: with `{min_succeeded: 2}` over three judges, the
first two answers may disagree - there is then no decision. A vote waits for
all judges (`all_done`, a failed one counts as no answer) and decides by a
strict majority of all of them, or reports that there is none:
[examples/yaml/vote_local.yaml](../../examples/yaml/vote_local.yaml).

## Inputs

`inputs` holds the results of the dependencies that **completed**. A task with
a `join` also gets `inputs["_join"]`: its dependencies by status (when it
started), by the names you gave them. The keys are task statuses -
whatever status each dependency had:

```python
inputs["_join"]   # {"completed": ["agent_0", "agent_2", "agent_3"], "failed": ["agent_1"], "running": ["agent_4"]}
```

Use `inputs[...]`, not `${dep.field}`, for a dependency that may not have
completed - the reference fails the task if it has no result. Validation warns
about this.

## Failures and the run's status

A failed task (after its retries) ends the run at once - unless the failure is
**absorbed**:

- every task that depends on it has a join rule other than `all_succeeded`, or
- it has no dependents and is `optional: true`.

An absorbed failure does not stop anything.

## Cancelling a task

`POST /tasks/{id}/cancel` (`client.cancel_task`) cancels **the task only**: a
running task is stopped, its dependents are decided by their join rules
(cancelled too by default), the rest of the run continues. A cancel is
absorbed like a failure. `POST /workflows/{id}/cancel` stops the whole run.

The run ends:

| status | when |
|---|---|
| `completed` | every task completed |
| `completed_with_skips` | some were skipped (validation), or cancels were absorbed - nothing failed |
| `completed_with_warnings` | a loop ended at its limit without meeting its `until` - nothing failed ([loops](loop.md)) |
| `completed_with_failures` | some failed, every failure was absorbed |
| `cancelled` | a cancel was not absorbed (when the rest has finished) |
| `failed` | a failure was not absorbed, or a task was blocked |

`completed_with_failures` is not counted as success (`Run.ok` is false in the
Python API) - you decide in the task after the join what the failures mean.

## Resume

Resuming a run (retrying failed tasks) re-decides blocked tasks with their join
rules: a merge blocked because all its dependencies failed runs once one of
the retried dependencies completes.

## Joins after a validation

A task skipped by a validation task (or a gate) counts as `skipped` for its
dependents' join rules - `join: any_succeeded` merges two branches of which
only one ran ([branching.md](branching.md)). The validation itself decides
for the tasks that depend on it directly: those are skipped (or blocked,
failed) whatever their own join rule.

## Rules checked at submit

- A `join` needs `depends_on` ("a join rule needs dependencies").
- `join` is one of `all_succeeded`, `all_done`, `any_succeeded`,
  `first_succeeded`, `{min_succeeded: N}` - anything else is an error listing
  them.
- `{min_succeeded: N}`: a whole number from 1 to the number of dependencies
  (on a map: to its `max_items`).
- `cancel_remaining` and `optional` are `true` or `false`; `cancel_remaining:
  true` only with `min_succeeded` or `first_succeeded`.
- `join` and `cancel_remaining` are not supported on a loop task
  (`optional` is).
- Warnings: a tolerant join with `${dep...}` in its params; `cancel_remaining`
  that may cancel a dependency another task needs too.

## In Python

`join=`, `optional=` and `cancel_remaining=` work on every task;
`gz.first`, `gz.quorum` and `gz.all` are built on join rules. See
[PYTHON_API.md](../PYTHON_API.md).

Design: [docs/decisions/control-flow.md](../decisions/control-flow.md).
