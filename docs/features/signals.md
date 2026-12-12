# Signals

A signal task lets a run wait for something that happens outside it - a
person approving a step, another workflow finishing - or tell other runs that
something happened. A waiting run costs nothing while it waits: the task is
`waiting`, no worker is busy with it.

```yaml
name: publish-with-approval
tasks:
  - name: draft
    type: python
    params:
      code: |
        result = {"text": "Gleitzeit now runs loops."}

  - name: approval
    type: signal
    method: signal/wait
    depends_on: [draft]
    params:
      signal_name: approve-post
      timeout: 86400            # a day; then the task fails

  - name: publish
    type: python
    depends_on: [draft, approval]
    params:
      code: |
        decision = inputs["approval"]["payload"]
        result = inputs["draft"]["text"] if decision.get("approved") else None
```

```bash
gleitzeit submit publish.yaml                       # prints the run id
gleitzeit signal send <run id> approve-post --payload '{"approved": true}'
```

The run is `waiting` until the signal arrives; `approval` then completes with
the payload and `publish` runs. A runnable version that drafts with an LLM is
`examples/yaml/human_approval.yaml`.

## Signal tasks

All signal tasks are `type: signal` with a `method`:

| Method | Params | What it does |
|---|---|---|
| `signal/wait` | `signal_name`, `timeout` | waits for one signal |
| `signal/wait_any` | `signal_names`, `timeout` | waits for the first of several |
| `signal/wait_all` | `signal_names`, `timeout` | waits until all have arrived |
| `signal/send` | `signal_name`, `payload`, `target_workflows` | sends a signal to this run, or to the runs listed |
| `signal/broadcast` | `signal_name`, `payload` | sends a signal to every run waiting for it right now |

`payload` is a JSON object; `signal_names` a non-empty list without
duplicates. A signal name is 1-200 letters, digits and `. _ : -` - one rule
for the API and every signal task (since 0.5.9 a task with another name is
refused when the workflow is submitted; a name taken from a reference,
`${...}`, is checked when it is resolved). `gleitzeit check-ids` lists stored
definitions with names the rule refuses.

Results of the wait tasks:

| Method | Result |
|---|---|
| `signal/wait`, `signal/wait_any` | `{"signal_received": true, "signal_name": "...", "payload": {...}}` (for `wait_any`, the signal that arrived) |
| `signal/wait_all` | `{"signal_received": true, "signals": {"<name>": {...payload}, ...}}` |

## Sending

From another task in the same run, or to other runs by their run id:

```yaml
name: data-producer
tasks:
  - name: generate
    type: python
    params:
      code: |
        result = {"data_id": "12345"}

  - name: notify
    type: signal
    method: signal/send
    depends_on: [generate]
    params:
      signal_name: data-available
      target_workflows: [workflow-6f0c3b2e]   # run ids; without it: this run
      payload:
        data_id: "12345"
```

From outside, while the run is running:

| From | |
|---|---|
| CLI | `gleitzeit signal send RUN NAME --payload '{"approved": true}' [--sender NAME]` |
| Python | `await client.send_signal(workflow_id, "approve-post", {"approved": True}, sender="alice")` |
| HTTP | `POST /workflows/{id}/signals/{name}` with `{"payload": {...}, "sender": "alice"}` |

The answer says how many tasks were waiting (`waiting_tasks`) and either
"Delivered to N waiting task(s)" or "No task waits for it yet - kept until one
does". A finished or archived run answers 409, an unknown one 404, a bad name
422. The sender is recorded as `api:<sender>`.

In a Python workflow, `gz.approval` is the wait task; its result is the
payload:

```python
import gleitzeit as gz

@gz.task
def publish(text, decision):
    return text if decision.get("approved") else None

@gz.workflow
def publish_post():
    draft = gz.shell("claude", "-p", "Write a one-sentence release note.")
    decision = gz.approval("approve-post", after=draft, timeout=86400)
    return publish(draft.stdout, decision)
```

See [PYTHON_API.md](../PYTHON_API.md).

## Delivery

- **Send** (`signal/send`, the CLI, the client, the API) puts the signal into
  the target run's mailbox. A task that waits for it gets it at once; if none
  waits yet, it is kept until a task starts waiting - for an hour (signals
  sent by `signal/send` tasks: `handlers.signal.config.signal_registry_ttl`
  seconds, default 3600). Each
  signal wakes the tasks waiting for it once.
- **A `signal/send` task sends once** - also when it runs again: its signals
  go out before its status is written, and a task whose worker died in
  between runs again. The delivery is marked per sending task and target (the
  mark and the mailbox entry are one Lua script), so the second run sends
  nothing. Signals from outside (CLI, client, API) are not deduplicated: a
  person who sends twice sends twice.
- **Broadcast** reaches the runs that have a task waiting for the name at the
  moment it is sent, including the sending run. It is not kept for runs that
  start waiting later - use `signal/send` with `target_workflows` for those.

A SignalWorker (one leader among them) delivers signals to waiting tasks
every half second.

## Timeouts and cancelling

With `timeout` (seconds) a wait task fails with `Signal wait timed out` when
nothing arrived in time. This failure is not retried. What follows is decided
by the [join rules](../patterns/join_rules.md): by default the run fails;
with `optional: true` on the wait task, or a dependent whose join tolerates
failures, the run continues and ends `completed_with_failures`. Without
`timeout` a wait task waits until the run is cancelled.

The wait's `timeout` param is separate from the task field `timeout:` (1-3600 s,
the limit for handlers): waits can be as long as you like.

A waiting task can be cancelled on its own (`POST /tasks/{id}/cancel`,
`client.cancel_task`); its dependents follow their join rules. Cancelling the
run (`POST /workflows/{id}/cancel`) ends the wait too.

## In a replay

A replay reuses a wait task's recorded signal only when it would decide on
the same thing: the results of its dependencies are part of its input. A
replay with a corrected prompt that writes another `draft` waits for
`approve-post` again - the approval given for the old text is not carried
over to the new one. A replay whose `draft` comes out the same keeps the
approval ([replay](replay.md)).

## Signals or timers

| | Signal | Timer |
|---|---|---|
| waits for | an event, from a task, a person or another system | a duration or a point in time |
| ends | when the signal arrives (or the timeout passes) | when the time is reached |
| see | this page | [timers.md](timers.md) |

## Inspecting

- `GET /workflows/{id}/events` shows `task:waiting`, `signal:sent`,
  `signal:received` and `signal:timeout` - see [events.md](events.md).
- The task's status is `waiting`, the run's too when nothing else runs.
- Redis: the mailbox is the stream `{shard:N}:workflow:signals:<run id>`, the
  waiting tasks `{shard:N}:signal:waiters:<run id>:<name>`.
