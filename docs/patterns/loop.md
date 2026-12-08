# Loops with a limit

Repeat a few steps until a condition holds - revise until a reviewer approves,
retry a search with a refined query - at most N times. The other task fields
are in [workflows.md](../workflows.md).

```yaml
name: loop-example
tasks:
  - name: draft
    type: python
    params: {code: "result = write_draft()"}

  - name: improve
    depends_on: [draft]
    loop:
      start: ${draft}                     # ${previous} in iteration 1 (optional)
      tasks:                              # the body: one iteration
        - name: critique
          type: python
          params:
            inputs: {text: "${previous}"}
            code: "result = review(inputs['text'])      # {'approved': ..., 'notes': ...}"
        - name: revise
          depends_on: [critique]
          type: python
          params:
            inputs: {text: "${previous}", notes: "${critique.notes}"}
            code: "result = rewrite(inputs['text'], inputs['notes'])"
      until: critique.approved == True    # checked after each iteration (optional)
      max_iterations: 3                   # required (1-100, see Limits)
      on_limit: complete                  # or fail

  - name: publish
    depends_on: [improve]                 # gets the last iteration's result
    type: python
    params: {code: "result = inputs['improve']"}
```

## How it runs

1. When the loop's dependencies are done, iteration 1 is added to the run:
   `critique#1`, `revise#1` - a new version of the run's graph
   ([run history](../features/run_history.md), cause `loop`). The loop task
   has the status `looping` until it completes.
2. When an iteration has completed, `until` is evaluated over its results -
   the same expressions as validation tasks: `critique.approved == True`,
   `critique.score >= 8`, `len(revise) > 100`, `iteration >= 2`.
3. Not met and below `max_iterations`: the next iteration is added
   (`critique#2`, `revise#2`); its first tasks depend on the previous
   iteration's last task.
4. Met, or the limit reached: the loop task completes with the **last
   iteration's result** (the result of the body's final task). With
   `on_limit: fail`, reaching the limit without `until` having held fails the
   loop task (`until '...' not met after N iterations`). With `on_limit:
   complete` (the default) the loop completes with that last result, but the
   run ends **`completed_with_warnings`**, and the loop task records
   `until_met: false` and `ended: limit` - a result, but not the one the loop
   was waiting for (it used to end plain `completed`, indistinguishable).

Without `until` the loop runs exactly `max_iterations` times - use it with the
default `on_limit: complete` (with `on_limit: fail` such a loop always fails);
reaching the limit is then its normal end, no warning.

`until` may use `len`, `abs`, `min`, `max`, `round`, `str`, `int`, `float`
and `bool`.

In `until`, the fields of the iteration's result (the body's final task's
result, if it is a dict) can be used directly: with a final task `review`
returning `{"approved": ..., "notes": ...}`, `until: approved == True` is the
same as `until: review.approved == True` (a task name wins over a field of the
same name).

## In the body

| | means |
|---|---|
| `${critique}`, `${critique.notes}` | a body task's result - in the same iteration |
| `${previous}`, `${previous.text}` | the previous iteration's result; in iteration 1 the loop's `start` (a reference like `${draft}` or a literal value) |
| `${iteration}` | 1, 2, 3, ... |

- The body needs exactly **one final task** (one no other body task depends
  on) - its result is the iteration's result.
- Body tasks may depend on other body tasks and on tasks the loop depends on.
- Body task names are local to the loop, but must not repeat outside it;
  `previous` and `iteration` are reserved.

Every iteration is new tasks: `critique#1` and `critique#2` each run once and
keep their result - nothing is overwritten, and the run's history shows each
iteration and why it was added.

## Failures

A body task that fails (after its retries) fails the run as any task does
(join rules apply as usual inside the body). An `until` that cannot be
evaluated fails the loop task.

## Rules checked at submit

- `loop:` has `tasks` and `max_iterations` (a whole number from 1 to 100;
  the server's `GLEITZEIT_MAX_LOOP_ITERATIONS` raises the 100),
  optionally `until` (an expression, as text), `on_limit` (`complete` or
  `fail`) and `start`; any other key inside `loop:` is an error.
- `start: ${task}` needs that task in the loop's `depends_on`.
- The loop task itself has only `name`, `description`, `depends_on`,
  `optional` and `loop` - `join`, `map`, `cancel_remaining`, `timeout`,
  `retry` are errors there (put timeouts and retries on the body's tasks).
- Body tasks: exactly one final task, names not used outside the loop,
  `previous` and `iteration` reserved, `[` and `#` reserved in names.
- Iteration 1 is checked like ordinary tasks (parameters, references).

## Nesting

A loop body may contain a map or another loop, and a loop may sit inside a
map's body - up to 3 levels deep (see [map.md](map.md#nesting)). Iteration 2
of a map inside the loop is `fan#2[0]`, `fan#2[1]`, ...; a loop per map item
is `grow[0]#1`, `grow[0]#2`, ...

## In Python

```python
def improve(previous):
    notes = critique(previous)
    return revise(previous, notes)          # the iteration's result

final = gz.loop(improve, start=draft(), until="critique.approved == True", max_iterations=3)
```

See [PYTHON_API.md](../PYTHON_API.md).

## Not yet

- Join rules, `map` and `cancel_remaining` on the loop task.
