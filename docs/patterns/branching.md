# Branching: choosing between paths

Decide at run time which tasks run - express or standard shipping, file a bug
or answer a question. A workflow has no `if:` field; a validation task checks a
condition, and the tasks that depend on it run or are skipped. The task fields
are in [workflows.md](../workflows.md), the validation task's parameters in
[handlers/validation.md](../handlers/validation.md).

## If / else with two validations

```yaml
name: shipping
tasks:
  - name: order
    type: python
    params:
      code: 'result = {"total": 240, "country": "DE"}'

  - name: is_large                      # the "if"
    type: validation
    depends_on: [order]
    params:
      context: ${order}                 # the whole result: its fields by name
      conditions: ["total >= 100"]
      on_failure: skip

  - name: is_small                      # the "else": the opposite condition
    type: validation
    depends_on: [order]
    params:
      context: ${order}
      conditions: ["total < 100"]
      on_failure: skip

  - name: ship_express
    type: python
    depends_on: [is_large, order]
    params:
      code: 'result = {"method": "express", "total": inputs["order"]["total"]}'

  - name: ship_standard
    type: python
    depends_on: [is_small, order]
    params:
      code: 'result = {"method": "standard", "total": inputs["order"]["total"]}'

  - name: invoice                       # merges the two paths
    type: python
    depends_on: [ship_express, ship_standard]
    join: any_succeeded
    params:
      code: |
        shipped = inputs.get("ship_express") or inputs.get("ship_standard")
        result = f"invoice for {shipped['total']} ({shipped['method']})"
```

`is_large` and `is_small` both run and both **complete**; their result says
`valid: true` or `valid: false`. When `ship_express` is about to start, the
DependencyWorker reads its validation dependencies: `is_large` is false and
has `on_failure: skip`, so `ship_express` is **skipped** without running.
`ship_standard` runs. `invoice` merges the paths: `any_succeeded` waits for
both and runs because one completed. The run ends `completed_with_skips`.

- The conditions must exclude each other - with two validations both paths
  can run (or neither). For three or more paths, one validation per path
  (`country == 'DE'`, `country == 'FR'`, `country not in ['DE', 'FR']`).
- `context: ${order}` passes the whole result; a condition uses its fields
  by name (`total`) or the whole as `value`. Or pick fields:
  `context: {total: "${order.total}"}`.
- Pass data into the branch's code through `inputs` (here `order` is a
  dependency too), not by writing `${order.total}` into the code text.
- `on_failure` decides what happens to the dependents of a false validation:
  `skip` (the default), `block`, `fail`, or let them run - see
  [validation.md](../handlers/validation.md#on_failure-what-dependents-do).
  For branching use `skip`: `block` and `fail` make the run fail.

## The gate: enable and disable tasks by name

A `validation/gate` evaluates rules and names the tasks to run and to skip:

```yaml
name: deploy
tasks:
  - name: detect_env
    type: python
    params:
      code: 'result = {"env": "production"}'

  - name: gate
    type: validation
    method: validation/gate             # type: gate alone would run validation/evaluate
    depends_on: [detect_env]
    params:
      context: {env: "${detect_env.env}"}
      rules:
        - name: prod
          condition: env == 'production'
          enable_tasks: [deploy_prod]
          disable_tasks: [deploy_dev]

  - name: deploy_prod
    type: shell
    depends_on: [gate]
    params: {command: echo, args: [deploying to production]}

  - name: deploy_dev
    type: shell
    depends_on: [gate]
    params: {command: echo, args: [deploying to development]}
```

Here `deploy_prod` runs, `deploy_dev` is skipped, the run ends
`completed_with_skips`. With `env: staging` the rule does not match and works
the other way round: its `enable_tasks` are skipped, its `disable_tasks` run.

- Each rule's `condition` is evaluated over `context`. A matching rule skips
  its `disable_tasks`; a rule that does not match skips its `enable_tasks`.
  A task that one rule enables and another disables runs - enable wins. A rule
  whose condition cannot be evaluated (an unknown name, an error) skips
  nothing.
- Tasks are named as written in the workflow (`deploy_dev`).
- **Only tasks that depend on the gate directly can be skipped by it.** A task
  named in a rule that does not have the gate in its `depends_on` runs as
  usual - the decision is made when a task is about to start, from the results
  of its own dependencies.
- The gate always completes with `valid: true`; `on_failure` does not apply.
  Its result lists the decision: `control.enable_tasks`, `control.skip_tasks`
  and each rule's outcome in `gate_results`.

Use a gate to switch several tasks with one set of rules; use validations with
`on_failure: skip` for a plain if / else.

## In Python: gz.when

```python
import gleitzeit as gz

@gz.task
def classify(text):
    return {"category": "bug" if "error" in text else "question"}

@gz.task
def file_bug(ticket):
    return f"bug filed: {ticket['category']}"

@gz.task
def answer(ticket):
    return "answered"

@gz.workflow
def triage(text):
    ticket = classify(text)
    return gz.when("category == 'bug'", ticket, then=file_bug, otherwise=answer)
```

`gz.when(condition, value, then=, otherwise=)` builds the first pattern: a
validation `when_yes` (the condition) and `when_no` (`not (condition)`), both
with `on_failure: skip` and the value as `context`, the two branches, and a
task `when` with `join: any_succeeded` whose result is the branch that ran.
Without `otherwise` the result is skipped when the condition is false (and so
is what depends on it). `then` / `otherwise` are a `@gz.task` or a function
that adds tasks and returns its last result. `triage.to_yaml("...")` prints
the definition. See [PYTHON_API.md](../PYTHON_API.md).

## What a skip does downstream

- A skipped task does not run and has no result. Its dependents are decided by
  their [join rules](join_rules.md): with the default `all_succeeded` they are
  skipped too, and so on down the graph.
- `any_succeeded` merges branches: it runs when every dependency has finished
  and at least one completed. `all_done` runs in any case. `inputs` holds the
  results of the dependencies that completed; `inputs["_join"]` lists which
  were completed and which skipped.
- In a merge, read results from `inputs`, not with `${ship_express...}`: a
  reference to a skipped task fails the task (validation warns about this).
- The validation decides for the tasks that depend on it directly, whatever
  their own join rule: a task with `join: any_succeeded` that depends on a
  false validation (`on_failure: skip`) is skipped.
- A run with skipped tasks and no failures ends `completed_with_skips` -
  counted as success.
