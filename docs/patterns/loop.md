# Loops with a limit

Repeat a few steps until a condition holds - revise until a reviewer approves,
retry a search with a refined query - at most N times.

```yaml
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
      max_iterations: 3                   # required (1-100)
      on_limit: complete                  # or fail

  - name: publish
    depends_on: [improve]                 # gets the last iteration's result
    type: python
    params: {code: "result = inputs['improve']"}
```

## How it runs

1. When the loop's dependencies are done, iteration 1 is added to the run:
   `critique#1`, `revise#1` - a new version of the run's graph
   ([run history](../features/run_history.md), cause `loop`).
2. When an iteration has completed, `until` is evaluated over its results -
   the same expressions as validation tasks: `critique.approved == True`,
   `critique.score >= 8`, `len(revise) > 100`, `iteration >= 2`.
3. Not met and below `max_iterations`: the next iteration is added
   (`critique#2`, `revise#2`); its first tasks depend on the previous
   iteration's last task.
4. Met, or the limit reached: the loop task completes with the **last
   iteration's result** (the result of the body's final task). With
   `on_limit: fail` reaching the limit without `until` fails it.

Without `until` the loop runs exactly `max_iterations` times.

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

## Nesting

A loop body may contain a map or another loop, and a loop may sit inside a
map's body - up to 3 levels deep (see [map.md](map.md#nesting)). Iteration 2
of a map inside the loop is `fan#2[0]`, `fan#2[1]`, ...; a loop per map item
is `grow[0]#1`, `grow[0]#2`, ...

## Not yet

- Join rules on the loop task.
