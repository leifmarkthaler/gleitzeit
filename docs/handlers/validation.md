# Validation handler

Checks conditions over values from other tasks and decides whether the tasks
that depend on it run (`type: validation`; also `condition`, `gate`,
`assert`). This is how a workflow branches - patterns in
[branching.md](../patterns/branching.md); the task fields are in
[workflows.md](../workflows.md).

```yaml
name: validation-example
tasks:
  - name: fetch_order
    type: python
    params:
      code: 'result = {"total": 250, "items": 3, "country": "DE"}'

  - name: check_order
    type: validation
    depends_on: [fetch_order]
    params:
      context: ${fetch_order}            # its fields become names
      conditions:
        - {name: big_enough, expression: "total >= 100"}
        - {name: shippable, expression: "country in ['DE', 'AT', 'CH']"}
      mode: all
      on_failure: skip

  - name: express_shipping              # runs only if check_order is valid
    type: python
    depends_on: [check_order, fetch_order]
    params:
      code: result = "express for " + str(inputs["fetch_order"]["total"])
```

## How it works

A validation task runs like any task and **completes**, with a result that
says `valid: true` or `valid: false`. When a task that depends on it directly
is about to start, the DependencyWorker reads that result: if it is
`valid: false`, the validation's `on_failure` decides what happens to the
task - it is skipped (default), blocked or failed instead of running. This
holds whatever join rule the dependent has. Tasks further down are then
decided by their [join rules](../patterns/join_rules.md).

There is no `condition:` or `when:` field on a task - such a field is an error
at submit. Put the condition into a validation task and depend on it.

## Methods

| Method | Parameters | |
|---|---|---|
| `validation/evaluate` (default) | `conditions`, `mode`, `context`, `on_failure`, `custom_logic` | Evaluates conditions; `valid: false` skips (blocks, fails) the dependents |
| `validation/assert` | `assertions`, `context` | Fails the task itself if an assertion is false |
| `validation/gate` | `rules`, `context` | Names dependents to run and to skip |

All parameters are optional. `type: gate` and `type: assert` still run
`validation/evaluate` - write the method: `type: validation` +
`method: validation/gate`.

## validation/evaluate

| Parameter | Default | |
|---|---|---|
| `conditions` | `[]` | Expressions: strings (`"total >= 100"`, named `condition_1`, ...) or `{name, expression}` |
| `mode` | `all` | `all` (and), `any` (or), `none` (none may hold), `custom` |
| `context` | `{}` | The values the expressions use (see below) |
| `on_failure` | `skip` | What dependents do when the result is `valid: false` - [see below](#on_failure-what-dependents-do) |
| `custom_logic` | - | With `mode: custom`: `{min_pass: N}` (at least N conditions hold) or `{required_indices: [0, 2]}` (these hold, by position); otherwise like `all` |

**Context.** A dict: its keys are the names in the expressions, and the whole
dict is also `value`. Usually it comes from other tasks: `context:
${fetch_order}` (the whole result - its fields by name), or
`context: {total: "${fetch_order.total}", limit: 100}`. A value that is not a
dict is available as `value` (`context: ${count}`, condition `value > 3`).

**Errors.** A condition that cannot be evaluated - an unknown name, a type
error, a syntax error - counts as false, with the error in its `details`
entry. No conditions: `valid: true`. An unknown `mode` fails the task.

Result:

```json
{
  "valid": false,
  "mode": "all",
  "on_failure": "skip",
  "summary": {"total": 2, "passed": 1, "failed": 1},
  "details": [
    {"name": "big_enough", "expression": "total >= 100", "result": true, "evaluated": true},
    {"name": "shippable", "expression": "country in ['DE', 'AT', 'CH']", "result": false, "evaluated": true}
  ],
  "evaluated_at": "2026-12-05T10:00:00.000000"
}
```

## on_failure: what dependents do

| `on_failure` | A direct dependent of a `valid: false` validation | The run |
|---|---|---|
| `skip` (default) | is `skipped`; with default join rules, so is everything after it | `completed_with_skips` (if nothing else fails) |
| `block` | is `blocked`; with default join rules, so is everything after it | `failed` - unless a join rule downstream absorbs it |
| `fail` | is `failed`, not retried | `failed` - unless absorbed, like any failure |
| `continue` | runs as if the validation were true (the result is still recorded) | as usual |

- `skip` is for branches and optional steps; `fail` for a precondition the
  run must not go on without; `block` when the tasks must not run and the run
  should end failed, but other branches may still finish.
- `on_failure` is set on the validation and applies to all tasks that depend
  on it directly. Another value is an error at submit, with a suggestion
  (`skp` -> did you mean `skip`?); a `${...}` reference is resolved when the
  validation runs.
- Resuming a run (retrying failed tasks) does not undo a block by a
  validation.

## validation/assert

```yaml
name: validation-example
tasks:
  - name: load
    type: python
    params:
      code: 'result = {"rows": 1200, "errors": 0}'

  - name: sane
    type: validation
    method: validation/assert
    depends_on: [load]
    retry: {max_attempts: 1}
    params:
      context: ${load}
      assertions:
        - {name: has_rows, expression: "rows > 0"}
        - "errors == 0"
```

The task completes (`{valid: true, assertions_passed: N, details: [...]}`) if
every assertion holds. The first false assertion - or one that cannot be
evaluated - **fails the task itself** (`Assertion failed: has_rows - rows >
0`); its dependents are then blocked like after any failure. `on_failure` does
not apply. The context is used as given (no `value` name).

A failed assertion carries no error code, so it is retried like a transient
error, re-evaluating the same values - set `retry: {max_attempts: 1}` as
above to fail at once.

## validation/gate

```yaml partial
  - name: gate
    type: validation
    method: validation/gate
    depends_on: [detect_env]
    params:
      context: {env: "${detect_env.env}"}
      rules:
        - name: prod
          condition: env == 'production'
          enable_tasks: [deploy_prod]
          disable_tasks: [deploy_dev]
```

For each rule, `condition` is evaluated over `context`. A matching rule skips
its `disable_tasks`; a rule that does not match skips its `enable_tasks`. A
task enabled by one rule and disabled by another runs. Tasks are named as
written in the workflow, and **only tasks that depend on the gate directly**
are skipped by it. A rule whose condition cannot be evaluated skips nothing.

The gate always completes with `valid: true`:

```json
{
  "valid": true,
  "gate_results": [{"name": "prod", "condition": "env == 'production'", "result": true,
                    "enabled": ["deploy_prod"], "disabled": ["deploy_dev"]}],
  "control": {"enable_tasks": ["deploy_prod"], "skip_tasks": ["deploy_dev"]},
  "evaluated_at": "..."
}
```

A complete example: [branching.md](../patterns/branching.md#the-gate-enable-and-disable-tasks-by-name).

## Expressions

Expressions are evaluated safely with
[simpleeval](https://github.com/danthedeckie/simpleeval) - no imports, only
the functions listed:

- comparisons `==`, `!=`, `<`, `<=`, `>`, `>=`, `is`, `is not`, `in`, `not in`
- `and`, `or`, `not`, arithmetic, indexing (`items[0]`, `user['role']`)
- functions `len`, `abs`, `min`, `max`, `round`, `str`, `int`, `float`, `bool`

```text
total >= 100 and country == 'DE'
role in ['admin', 'manager']
error is None
len(items) > 0 or override == True
```

The same expressions are used by a loop's `until` ([loop.md](../patterns/loop.md)).

## Where to see the decision

The validation's result (each condition and its outcome) and the dependents'
statuses (`skipped`, `blocked`) are part of the run: in the UI, through the
API and in the [run history](../features/run_history.md).
