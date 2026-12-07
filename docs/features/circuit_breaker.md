# Circuit breaker

When an LLM server is down, every task that calls it would wait for a
connection error. The Ollama, vLLM and OpenAI-compatible handlers therefore
wrap their calls in a circuit breaker (one per worker; for OpenAI-compatible
services one per endpoint name): after a few failures in a row the circuit
**opens** and further tasks fail at once, until a test call shows the server is
back.

```yaml
# gleitzeit.yaml
handlers:
  ollama:
    config:
      base_url: http://localhost:11434
      circuit_breaker:
        failure_threshold: 3     # open after 3 failures in a row
        success_threshold: 2     # close after 2 successful test calls
        reset_timeout: 60        # seconds open before testing again
        half_open_max_calls: 3   # test calls at a time
```

To see it: stop Ollama and submit a few `ollama` tasks - after three failures
the next ones fail at once (the circuit is open) instead of waiting for a
timeout; start Ollama again, and after `reset_timeout` test calls close it.

## States

```
CLOSED --(failure_threshold failures)--> OPEN --(reset_timeout passed)--> HALF_OPEN
   ^                                       ^                                  |
   |                                       +--------(a test call fails)-------+
   +-----------------(success_threshold test calls succeed)-------------------+
```

- **Closed**: calls go through; failures are counted.
- **Open**: tasks fail at once with `[PROVIDER_NOT_AVAILABLE] Ollama service
  at <url> is currently unavailable (circuit breaker open)` (vLLM: `vLLM
  service at <url> ...`, an endpoint: `endpoint '<name>' is unavailable`).
- **Half-open**: up to `half_open_max_calls` calls test the server.

## Configuration

Under `handlers.ollama.config.circuit_breaker`,
`handlers.vllm.config.circuit_breaker` and `handlers.openai.config.circuit_breaker`
in gleitzeit.yaml - not per workflow.

| Key | Default | |
|---|---|---|
| `failure_threshold` | 5 (3 in the shipped gleitzeit.yaml) | failures that open the circuit |
| `success_threshold` | 2 | successful test calls that close it again |
| `reset_timeout` | 60 | seconds open before half-open |
| `half_open_max_calls` | 3 | test calls at a time in half-open |

The breaker is always on (an `enabled` key is not read). Connection errors and
server errors count as failures - **timeouts do not**: a model that is busy
working through other requests answers slowly but is not down, and counting
its timeouts made a busy local model look failed (every task refused at once).
A timed-out task is retried; to keep tasks from waiting in a model's own queue
at all, limit them with `max_concurrent` ([ollama](../handlers/ollama.md)). There is one breaker per server URL in each
task execution worker process, kept in memory: each process opens and closes
its own circuit, and a restarted worker starts closed.

## With retries and join rules

An open circuit fails the task like any other transient error:

- It is **retried** according to the task's `retry:` (by default 2 retries,
  at most 30 s apart - see [retries.md](retries.md)). With the default
  `reset_timeout` of 60 s those retries usually fail fast as well; a
  `retry:` with longer delays gives the server time to come back.
- When it has failed for good, the [join rules](../patterns/join_rules.md)
  decide: by default the run fails; with `optional: true` or a tolerant join
  (`any_succeeded` over an Ollama task and a fallback task, for example) the
  run continues - see [patterns/branching.md](../patterns/branching.md) for
  choosing a fallback at run time.

The breaker makes an outage fail fast and protects the server from a flood of
calls; it does not hide the failure.

## Resetting

The circuit closes by itself after `reset_timeout` and successful test calls.
To reset it at once, restart the task execution workers:

```bash
gleitzeit worker list                                 # their ids
gleitzeit worker stop task_execution-0 --restart
```

## Troubleshooting

| Symptom | Check |
|---|---|
| The circuit stays open although the server is back | Wait `reset_timeout`; with `success_threshold` > 1 several test calls must succeed; intermittent failures reopen it. Or restart the workers. |
| It opens on normal hiccups | Raise `failure_threshold` |
| It keeps switching between half-open and open | The server is not really back; raise `reset_timeout` |

Every state change is logged by the worker (`Circuit breaker 'ollama_<url>' ...`).

## In your own handler

`gleitzeit.core.circuit_breaker` can be used directly:

```python
from gleitzeit.core.circuit_breaker import CircuitBreaker, CircuitBreakerConfig, CircuitOpenError

breaker = CircuitBreaker("my_service", CircuitBreakerConfig(failure_threshold=3, reset_timeout=30))

async def fetch(client, url):
    try:
        return await breaker.call(client.get, url)
    except CircuitOpenError:
        ...   # the service is down - fail fast
```

`breaker.get_status()` returns the state and counters, `breaker.reset()`
closes it. `CircuitBreakerConfig.for_external_service()` and
`.for_database()` are presets. `CircuitBreakerConfig` also takes
`failure_exceptions` and `exclude_exceptions` (exception types that count, or
do not count, as failures).
