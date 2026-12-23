# Pausing a run

```bash
gleitzeit workflow pause workflow-6f0c... --reason "check the first results"
gleitzeit workflow resume workflow-6f0c...
```

(Client: `pause_workflow` / `resume_workflow`; API: `POST /workflows/{id}/pause`
and `/resume`.)

**No new task starts while its run is paused.** A task starts when Redis
marks it `running`. The worker checks for a pause on pickup and again in the
same Redis operation that would start the task. This covers a pause while
the worker loads the task's inputs.

**During an upgrade**, older execution workers can still start tasks after
a pause. Upgrade every execution worker before relying on the pause guarantee.

- **Tasks that started first may finish** and keep their results. This
  includes a task waiting for a handler slot after its start. The handler
  may therefore make a request during the pause.
- **The DependencyWorker holds newly ready tasks** until resume.
- **If pause wins before start**, the worker parks the original `task:ready`
  message in the run's `paused:parked` hash and acknowledges the delivery.
  Blob references stay references. Parking records no new attempt or start
  event and calls no handler.
- **Timers keep running and signals are received.** A pause stops starts, not
  time. A timer that ends during the pause ends; a signal that arrives wakes
  its waiting task. What follows them waits for the resume.
- **The run's status is `paused`.** The reconciliation does not take it for a
  stalled run. A task still running is watched as usual: if its worker dies,
  it is still recovered.

**Resume** sends the parked tasks again and clears the pause marker in one
Redis operation. The paused run returns to `running`. If resume wins before
the worker's final check, the worker can start the original delivery.
The DependencyWorker then sends tasks that became ready meanwhile.

**Who and why** - `paused_at`, `paused_by`, `paused_reason`, `resumed_at`,
`resumed_by` in the run state, and the events `workflow:paused` /
`workflow:resumed`. The names are what the caller gives; they are not checked
identities ([guarantees](../guarantees.md)). A pause is not a commit in the
run's [history](run_history.md), because the graph does not change.

**What can be paused:** a run that has started (`running`, `waiting`,
`scheduled`). Before that, the loader is still setting it up; a pause answers
409, so try again a moment later. A run's status is written before its first
task is sent, so a task that runs or waits always belongs to a run that can be
paused. A finished run cannot be paused. A paused run can be cancelled.

**Not built (yet):** stopping running tasks at the pause and starting them
again at the resume (`--now`), and a pause that also stops timers.

## Retries, cancellation and delivery

A [retry](retries.md) timer can still put a task back on `task:ready`.
That delivery goes through the same checks. Earlier attempts stay recorded.
If input preparation fails after the early check, the existing failure
rules still apply. A missing handler is a configuration failure and a
failed blob read follows the task failure path.

Both checks refuse to start or park a completed or cancelled task. A
delivery after completion can announce the stored result again. A task
cancelled while parked can be sent again on resume. The worker skips it.

Both checks also refuse a finished run, even after resume or with a stale
pause marker. Cancelling the whole run drops its parked messages, then
writes `cancelled`. A worker can still park between those two operations.
Such an entry can remain in the hash or be sent by a later resume. Once
the run is marked cancelled, workers cannot start or park its tasks.

[Delivery is at least once](recovery.md). Two copies parked under one task
ID during the same pause leave one entry for resume. If a worker parks a
message and loses the acknowledgement, the pending delivery and the one
sent by resume can both arrive. A duplicate parked while the first copy
is running can also start on resume if the first has yet to finish.
Use idempotent external operations.

### When the worker cannot confirm a decision

A missing run status gives the worker no permission to start or park a
task. The worker cannot tell whether the run was deliberately deleted, so
it treats the outcome as unknown. A failed state lookup at pickup or an
unknown decision at either check leaves the delivery pending for normal
[recovery](recovery.md). The worker reports no handler failure to the RetryWorker.
A lost reply can mean Redis already recorded the start or parked the task.
The worker needs a confirmed start before calling the handler.

When checking its own pending entries, the worker skips deliveries still
in flight. After **five deliveries in total, including the first**, it
tries to copy an exhausted entry it owns to `dead_letter:tasks`, then
acknowledges the original only if it still owns it. If the copy fails,
the worker logs the error and can still acknowledge the original.

## Redis request size

The worker serializes the ready message once and sends it with both checks.
The final check adds no round trip. The table shows the extra request bytes
compared with sending the payload only on pickup and checking only the task
at start.

| Inline text | Extra copy of the encoded ready message | Extra bytes across both requests |
|---|---:|---:|
| 1 byte | 323 | 1,512 |
| 32 KiB | 33,090 | 34,281 |

These are calculated sizes for the two `EVAL` requests on an ordinary start,
including the Lua text, keys, arguments and Redis protocol framing. They
exclude replies and network headers. The example uses a one-digit shard,
41-byte workflow ID, 37-byte task ID and 26-byte timestamp, all plain ASCII.
The ready fields are `workflow_id`, `task_id`, `task` and `timestamp`.
The task has `id`, `name` (`echo`), `protocol` (`test/v1`), `method`
(`test/echo`) and `params` with a single `text` field of repeated ASCII `x`,
using default JSON spacing.
Escaping can increase the size. For a blob, only the reference travels here.
