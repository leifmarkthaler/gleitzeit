# Agentic patterns

Small, runnable workflows for common multi-agent patterns. Gleitzeit
orchestrates *between* agents - who runs when, in parallel or in turn, what
happens when one fails or hangs - and records every run; what happens inside
an agent (its own tool calls) is the agent's business: here the Claude Code
CLI (shell handler) and a local model via Ollama.

| File | Pattern | Built from |
|---|---|---|
| [01_fan_out.yaml](01_fan_out.yaml) | one agent per item, results in order | `map`, `join: all_done` |
| [02_race.yaml](02_race.yaml) | ask several models, first answer wins, stop the rest | `map`, `first_succeeded`, `cancel_remaining` |
| [03_vote_local.yaml](03_vote_local.yaml) | independent judgements, majority (local model) | `map`, `{min_succeeded: 2}` |
| [04_reflection_loop.yaml](04_reflection_loop.yaml) | critique and revise until approved, at most 3 times | `loop`, `until` |
| [05_router.yaml](05_router.yaml) | classify, run only the matching branch, merge | validation `on_failure: skip`, `any_succeeded` |
| [06_human_approval.yaml](06_human_approval.yaml) | a person approves before it continues | `signal/wait`, `gleitzeit signal send` |
| [07_planner.yaml](07_planner.yaml) | an agent decides the steps; the run grows | `${workflow.id}`, `client.add_tasks` |

## Run them

Prerequisites: `gleitzeit serve` running; the Claude Code CLI installed and
logged in (`claude` works in your shell) - the examples use Haiku and
`--tools ""` (text only, no file access); for 03 Ollama with the model named
in the file.

```bash
gleitzeit submit --show-result examples/agentic/01_fan_out.yaml
gleitzeit submit --show-result --timeout 600 examples/agentic/04_reflection_loop.yaml

# 06: submit, then approve when it is waiting
gleitzeit submit examples/agentic/06_human_approval.yaml
gleitzeit signal send <run id> approve-post --payload '{"approved": true, "note": "ok"}'
```

Every run is in the UI (`gleitzeit serve` prints the address): tasks, results,
and for 04 and 07 the **History** section - each loop iteration and the tasks
the planner added, with author and time, verified.

## What we learned writing them

- **Agents hang.** In one test run a Claude call never returned; the task's
  `timeout` stopped it and the automatic retry succeeded. Give agent tasks a
  `timeout` (and `retry` where it makes sense).
- **Check exact answers, not substrings.** `"APPROVED" in critique.stdout`
  also matches "Not APPROVED". Ask for an exact answer and compare it:
  `critique.stdout.strip().upper() == "APPROVED"`.
- **Say what the input is.** "Combine into one paragraph:" followed by texts
  once got an answer about something else; naming the texts and the expected
  answer ("Text 1: ...", "Answer with the paragraph only") fixed it.
- **`inputs` holds the results of a task's dependencies** - a key you set
  yourself in `inputs` is kept (`inputs: {plan: "${plan.stdout}"}`).
- **Map or planner?** For the same step on every item, a map is simpler and
  fully declared. A planner (07) pays off when the steps differ or depend on
  what was found - and the history shows what it added.

See also: [map](../../docs/patterns/map.md), [loops](../../docs/patterns/loop.md),
[join rules](../../docs/patterns/join_rules.md),
[adding tasks and the run's history](../../docs/features/run_history.md).
