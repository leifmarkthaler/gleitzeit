# Pausing a run

```bash
gleitzeit workflow pause workflow-6f0c... --reason "check the first results"
gleitzeit workflow resume workflow-6f0c...
```

(Client: `pause_workflow` / `resume_workflow`; API: `POST /workflows/{id}/pause`
and `/resume`.)

While a run is paused **no new task of it starts**:

- **Tasks running at the pause finish**, and their results are kept. They are
  not stopped. To stop everything, cancel the run.
- **Tasks that become ready are not sent.** They stay pending until the
  resume.
- **A task already sent but not started yet is parked.** The worker that picks
  it up keeps it in the run's `paused:parked` hash instead of running it, and
  the resume sends it again.
- **Timers keep running and signals are received.** A pause stops starts, not
  time. A timer that ends during the pause ends; a signal that arrives wakes
  its waiting task. What follows them waits for the resume.
- **The run's status is `paused`.** The reconciliation does not take it for a
  stalled run. A task still running is watched as usual: if its worker dies,
  it is still recovered.

**Resume** sends the parked tasks again and sets the status back to
`running`. The DependencyWorker then sends every task that became ready
meanwhile.

**Who and why** - `paused_at`, `paused_by`, `paused_reason`, `resumed_at`,
`resumed_by` in the run state, and the events `workflow:paused` /
`workflow:resumed`. The names are what the caller gives; they are not checked
identities ([guarantees](../guarantees.md)). A pause is not a commit in the
run's [history](run_history.md), because the graph does not change.

**What can be paused:** a run that has started (`running`, `waiting`,
`scheduled`). Before that, the loader is still setting it up; a pause answers
409, so try again a moment later. A finished run cannot be paused. A paused
run can be cancelled (its parked tasks are dropped).

**Not built (yet):** stopping running tasks at the pause and starting them
again at the resume (`--now`), and a pause that also stops timers.
