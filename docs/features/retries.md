# Retries

A task that fails for a reason that can go away by itself - a network error, a
timeout, an HTTP 5xx, a lost worker - is run again automatically, with a delay
that grows from attempt to attempt. Errors in the task itself (an exception in
Python code, invalid parameters, an HTTP 404) fail it at once. This page says
how to configure retries, what is retried, and what happens when a task fails
for good.

```yaml
name: fetch-report
tasks:
  - name: fetch
    type: http
    method: http/get
    params:
      url: https://api.example.com/report
    retry:
      max_attempts: 5        # 1 run + up to 4 retries
      backoff: exponential
      delay: 1.0             # seconds
      max_delay: 60.0
```

Without `retry:` a task gets 3 attempts (2 retries), exponential backoff with
jitter, 1 s base delay, at most 30 s between attempts.

## Configuration

`retry:` on the task. Its keys and values are checked at submit - an unknown
key is an error with a suggestion (`max_atempts` -> `max_attempts`):

| Field | Default | |
|---|---|---|
| `max_attempts` | 3 | attempts in total, the first run included; `1` turns retries off |
| `max_retries` | 2 | the same, counted as retries (`max_attempts` - 1); use one of the two |
| `backoff` | `exponential` | `exponential`, `linear` or `fixed` |
| `delay` | 1.0 | base delay in seconds |
| `max_delay` | 30.0 | no delay is longer than this |
| `multiplier` | 2.0 | growth factor for `exponential` and `linear` |
| `jitter` | `true` | `exponential` only: `false` waits exactly the computed delay; `linear` and `fixed` never use jitter |

The delay before retry n (n = 0 for the first retry), capped at `max_delay`:

| `backoff` | delay | with the defaults |
|---|---|---|
| `exponential` | a random value between 0 and `delay` x `multiplier`^n (full jitter); with `jitter: false` exactly that | up to 1 s, 2 s, 4 s, ... |
| `linear` | `delay` x (n + 1) x `multiplier` | 2 s, 4 s, 6 s, ... |
| `fixed` | `delay` | 1 s, 1 s, 1 s, ... |

In Python, `retry=N` on a task or helper means N retries
(`@gz.task(retry=3)` is `max_attempts: 4`); a dict is used as `retry:` as is:

```python
import gleitzeit as gz

@gz.task(retry=3)
def fetch(url):
    ...

page = gz.http("https://api.example.com/report", retry={"max_attempts": 5, "backoff": "fixed", "delay": 10})
```

Retries are configured per task only. Settings under `workers:` in
gleitzeit.yaml are not read for retries, and no command or API changes them for
a running workflow.

## What is retried

When an attempt fails, the RetryWorker decides, in this order:

1. **The error type.** Errors that a retry cannot fix fail at once: errors in
   task code (`HandlerExecutionError` - a Python task that raised), the Python
   exception types `ValueError`, `TypeError`, `KeyError`, `IndexError`,
   `AttributeError`, `NameError`, `SyntaxError`, `ZeroDivisionError`,
   `AssertionError`, `NotImplementedError`, `ImportError`,
   `ModuleNotFoundError`, `RecursionError`, `UnicodeError`, and
   `ValidationError`, `AuthenticationError`, `AuthorizationError`,
   `NotFoundError`, `ConfigurationError` (e.g. no handler for the task type),
   `CircuitOpenError`, `SignalTimeoutError` (a signal wait timed out). (The
   built-in handlers report an open circuit as `[PROVIDER_NOT_AVAILABLE]` -
   retried, see below; only a custom handler's raw `CircuitOpenError` is not.)
2. **The error code** in front of the message (`[CODE] ...`). These are
   retried, every other code fails at once:
   `PROVIDER_NOT_AVAILABLE`, `PROVIDER_UNHEALTHY`, `PROVIDER_TIMEOUT`,
   `PROVIDER_OVERLOADED`, `TASK_TIMEOUT`, `RATE_LIMIT_EXCEEDED`,
   `RESOURCE_EXHAUSTED`, `NETWORK_UNREACHABLE`, `CONNECTION_REFUSED`,
   `CONNECTION_TIMEOUT`, `CONNECTION_LOST`, `PERSISTENCE_CONNECTION_FAILED`,
   `FILE_LOCKED`, `FILE_IO_ERROR`, `QUEUE_FULL`, `SYSTEM_SHUTDOWN`,
   `HEALTH_CHECK_FAILED`. (`PROVIDER_ERROR` and `INTERNAL_ERROR` go on to
   the status check.)
3. **An HTTP status** in the message (`HTTP 503 ...`, `(status 429 ...)`):
   4xx is permanent except 408 and 429; 5xx is retried.
4. **Anything else** - no type, code or status that decides it: network errors,
   timeouts, lost attempts - is retried.

Then, if it is to be retried: are attempts left (`max_attempts`)? If so, the
retry is scheduled.

For HTTP tasks: a response with status 500 or more is a failure (retried); a
4xx response is returned as the task's result, not a failure - unless the task
sets `expected_status` (see [handlers/http.md](../handlers/http.md)).

**Lost attempts.** A task still `running` whose attempt can no longer end is
reported as failed with `error_type: TaskLost` by the reconciliation worker:
once its worker is gone (its registry entry expired, 60 s after its last
heartbeat), or, while its worker is alive, when it is still running 60 s past
the longer of its time limit and one hour - a result that never arrived. It
is retried like any transient error. A result that still arrives later is
dropped. See [recovery.md](recovery.md).

## Waiting for a retry

A task waiting for its retry is `scheduled`. Its state has `retry_count`,
`last_error` and `wake_time`, and the run's events have `task:retry_scheduled`
(`attempt`, `delay`, `wake_time`, `error`). The delay is a timer like any
other ([timers.md](timers.md)); when it is due the task is put back on the
queue unchanged (its inputs were resolved before the first attempt). Every
attempt is recorded: `GET /tasks/{id}/attempts`
([replay.md](replay.md#recording)).

### Retry budget

When many tasks fail at the same moment - a service is down - their retries
could hammer it all at once. A token bucket limits retries per minute: per
service (the method's prefix, `http` for `http/get`; shared by all runs) 25
per minute, per run (tasks whose method has no prefix) 50 per minute. A retry
beyond the budget is **deferred**, not dropped: its delay becomes
max(delay, 60 s) x a random factor between 1 and 2. `max_attempts` still
bounds the number of attempts. The budget is not configurable.

## When a task fails for good

A task whose error is not retryable, or which has no attempts left, is
`failed`. Its state says why:

| Field | |
|---|---|
| `error` | the last error |
| `retry_decision` | `skip` (the error is not retryable) or `max_attempts` (no attempts left) |
| `retry_metadata` | details, e.g. `{"reason": "non_retryable_error"}` |

What happens to the run is decided by the [join rules](../patterns/join_rules.md)
of the tasks that depend on it:

- **By default** a dependent needs all its dependencies to succeed: it is
  `blocked`, and the run ends `failed`.
- With `optional: true` on the failed task, or a dependent whose `join`
  tolerates failures (`all_done`, `any_succeeded`, `min_succeeded`), the
  failure is absorbed: the run continues and ends `completed_with_failures`.
  In Python: `gz.all(..., tolerate=True)`.
- Inside a map item with a tolerant join the failure stays in that item (its
  result is `None`) - see [patterns/map.md](../patterns/map.md).

A failed run (or a single failed task) can be resumed in place once the cause
is fixed: `POST /workflows/{id}/retry` / `POST /tasks/{id}/retry`,
`client.retry_workflow(...)` / `client.retry_task(...)`, or "Retry" in the UI.
Failed tasks run again, the tasks they blocked follow. See
[replay.md](replay.md#retry-vs-replay).

## Troubleshooting

| Symptom | Check |
|---|---|
| A task is not retried | Its `retry_decision`: `skip` means the error is not retryable (see above); `max_attempts` means none were left. Is a retry worker running (`gleitzeit worker list`)? |
| Retries come much later than the delay | The retry budget deferred them (many failures at once); or no timer worker is running |
| A task retries an error that can't go away | The error has no code or status that marks it permanent - raise a Python exception of a type listed above, or set `retry: {max_attempts: 1}` |
| A task stays `running` | It is reported as lost once its worker is gone (60 s after its last heartbeat), or, under a live worker, 60 s past the longer of its time limit and one hour; then retried |

The retry worker logs every decision (`Retry decision for <task>: retry (attempt 1)`):
`gleitzeit logs worker_retry`.
