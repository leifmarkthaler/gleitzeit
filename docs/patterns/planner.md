# Planner: an agent decides the subtasks

A planner (orchestrator - workers) lets an agent break a job into subtasks,
runs a worker agent per subtask and combines the results. In Gleitzeit it is
a plan task followed by a [map](map.md): the workflow stays fully declared
and validated at submit - only the number of subtasks, and their content,
come from the agent.

## Plan, then map

```yaml
name: planner
tasks:
  - name: plan                        # the agent: a list of subtasks
    type: python
    params:
      code: result = ["consumer groups", "pending entries", "trimming"]

  - name: research                    # one worker per subtask, in parallel
    depends_on: [plan]
    map: ${plan}
    join: all_done                    # a failed subtask gives None, the rest is kept
    type: python
    params:
      code: result = "notes on " + inputs["topic"]
      inputs: {topic: "${item}"}

  - name: summary                     # combine
    depends_on: [research]
    type: python
    params:
      code: result = [r for r in inputs["research"] if r]
```

In a real planner `plan` and `research` are LLM calls -
[examples/yaml/planner.yaml](../../examples/yaml/planner.yaml)
uses Claude: it asks for subtopics, parses them into a list, researches each
one and writes a summary. Each worker can also be a chain or a loop (a map
with a body - e.g. research, then critique and revise until approved:
[answer_and_review.yaml](../../examples/yaml/answer_and_review.yaml)).

In Python, in short - the full example with Claude Code and its prompts is
[planner.py](../../examples/planner.py):

```python
@gz.workflow
def planner(subject):
    topics = subtopics(ask(f"List 3 subtopics of {subject}, one per line."))
    answers = gz.map(research, topics, join="all_done")
    return summarise(topics, answers)
```

## Subtasks of different kinds

When the agent's subtasks need different handling, let it give each one a
kind, and route inside the map's body: per item, a validation per kind with
`on_failure: skip` - only the matching branch runs - and a final task that
takes whichever branch ran ([branching](branching.md)).

```yaml
name: plan-and-route
tasks:
  - name: plan
    type: python
    params:
      code: |
        result = [{"kind": "explain", "topic": "consumer groups"},
                  {"kind": "compare", "topic": "Redis Streams vs Kafka"}]
  - name: work
    depends_on: [plan]
    map: ${plan}
    join: all_done
    tasks:
      - name: is_explain
        type: validation
        params:
          conditions: [{name: kind, expression: "kind == 'explain'"}]
          context: ${item}
          on_failure: skip
      - name: is_compare
        type: validation
        params:
          conditions: [{name: kind, expression: "kind == 'compare'"}]
          context: ${item}
          on_failure: skip
      - name: explain
        depends_on: [is_explain]
        type: python
        params: {code: "result = 'explain: ' + inputs['t']", inputs: {t: "${item.topic}"}}
      - name: compare
        depends_on: [is_compare]
        type: python
        params: {code: "result = 'compare: ' + inputs['t']", inputs: {t: "${item.topic}"}}
      - name: done                    # the item's result: the branch that ran
        depends_on: [explain, compare]
        join: any_succeeded
        type: python
        params:
          code: result = inputs.get("explain") or inputs.get("compare")
```

In Python, `gz.when` inside the map's function:

```python
def work(item):
    subtask = one(item)                   # gz.when decides on a task's result
    return gz.when("kind == 'explain'", subtask, then=explain, otherwise=compare)

results = gz.map(work, plan(), join="all_done")
```

The branches not taken are `skipped`, so the run ends `completed_with_skips`.

## When the agent must change the graph itself

If the agent has to decide the *shape* of the work - steps of kinds you
cannot list in advance, or dependencies between them that it chooses - a task
can add tasks to its own run while it runs (`client.add_tasks` with
`${workflow.id}`): [examples/yaml/dynamic_planner.yaml](../../examples/yaml/dynamic_planner.yaml).
Each addition is a new version of the run's graph, recorded with its author
([run history](../features/run_history.md)). The added tasks are validated
only when they are added, and nothing declared in advance can depend on them -
prefer plan + map whenever the kinds of steps are known.

## Which one

| The agent decides | Use |
|---|---|
| how many subtasks, and what each is about | plan + map |
| also which kind of handling each subtask needs | plan + map with a routed body |
| the steps and their dependencies themselves | `add_tasks` (dynamic planner) |

Every run records what was decided: each `research[i]` with its item, the
branch each item took, or the tasks the dynamic planner added.
