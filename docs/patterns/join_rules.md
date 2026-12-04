# Join rules

A task with dependencies says when it may run, based on how its dependencies
ended. Without `join` nothing changes: every dependency must complete.

```yaml
tasks:
  - id: tally                       # quorum: 3 of 5 agents are enough
    depends_on: [agent_0, agent_1, agent_2, agent_3, agent_4]
    join: {min_succeeded: 3}

  - id: invoice                     # merge after an exclusive choice (validation skip)
    depends_on: [ship_express, ship_standard]
    join: any_succeeded

  - id: report                      # runs whatever happened to a, b and c
    depends_on: [a, b, c]
    join: all_done

  - id: notify                      # best effort: its failure does not fail the run
    optional: true
```

| `join` | runs when | otherwise |
|---|---|---|
| `all_succeeded` (default) | every dependency completed | skipped if one was skipped, blocked if one failed |
| `all_done` | every dependency finished, however | - |
| `any_succeeded` | every dependency finished, at least one completed | none completed: blocked if one failed, else skipped |
| `{min_succeeded: N}` | N completed - it does **not** wait for the rest | N can no longer be reached: blocked if one failed, else skipped |

A skipped or blocked task passes the decision on: its dependents are decided
by *their* join rules, so a merge further down can still run.

## Inputs

`inputs` holds the results of the dependencies that **completed**. A task with
a `join` also gets `inputs["_join"]`: its dependencies by status (when it
started), by the names you gave them:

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

An absorbed failure does not stop anything. The run ends:

| status | when |
|---|---|
| `completed` | every task completed |
| `completed_with_skips` | some were skipped (validation), none failed |
| `completed_with_failures` | some failed, every failure was absorbed |
| `failed` | a failure was not absorbed, or a task was blocked |

`completed_with_failures` is not counted as success (`Run.ok` is false in the
Python API) - you decide in the task after the join what the failures mean.

## Resume

Resuming a run (retrying failed tasks) re-decides blocked tasks with their join
rules: a merge blocked because all its dependencies failed runs once one of
the retried dependencies completes.

## Not yet

- `first_succeeded` and `cancel_remaining` (stop the dependencies still
  running once a quorum is reached) come with cancelling single tasks. Today
  the rest finish; their results are simply not waited for.
- In the Python API (`@gleitzeit.task`) joins are not available yet.

Design: [docs/design/control-flow.md](../design/control-flow.md).
