# Ollama handler

Sends prompts to a model served by [Ollama](https://github.com/ollama/ollama)
(`type: ollama`; also `llm`). Ollama must be running (`ollama serve`) with the
model pulled (`ollama pull qwen3.5:4b`). The task fields are in
[workflows.md](../workflows.md).

```yaml
name: ollama-example
tasks:
  - name: summary
    type: ollama
    timeout: 180
    params:
      model: qwen3.5:4b
      think: false
      prompt: "Summarise in two sentences: Redis Streams are append-only logs ..."
      system: You are a concise technical writer.
      options: {temperature: 0.2, num_predict: 200}

  - name: title
    type: ollama
    method: ollama/chat
    depends_on: [summary]
    params:
      model: qwen3.5:4b
      messages:
        - {role: system, content: Answer with a title only.}
        - {role: user, content: "A title for: ${summary.response}"}
      think: false
```

In Python: `gz.ollama(prompt, model, ...)` ([PYTHON_API.md](../PYTHON_API.md)).

## Methods and parameters

| Method | Required | Optional | Result |
|---|---|---|---|
| `ollama/generate` (default) | `model`, `prompt` | `system`, `options`, `template`, `context`, `raw`, `stream`, `think`, `format`, `images` | `{response, model, created_at, total_duration, load_duration, prompt_eval_count, eval_count, eval_duration}` plus provenance (below) |
| `ollama/chat` | `model`, `messages` | `options`, `template`, `stream`, `think`, `format`, `tools`, `images` | `{response, message: {role, content}, model, created_at, ...durations and counts}` plus provenance (below) - `response` is the message's text |
| `ollama/embeddings` | `model`, and `input` or `prompt` | `options`, `truncate`, `keep_alive` | `input` - a text or a list of texts, one call: `{embeddings: [[...], ...], model, model_digest, dimensions}` (one vector per text, in order, normalised; `model_digest`: the exact model version, from the same Ollama - `null` when it cannot be found out). `prompt` - one text: `{embedding: [...], model}` |
| `ollama/list_models` | - | - | the models Ollama has (a list, as Ollama's `/api/tags` returns them) |
| `ollama/pull_model` | `model` | `stream` | `{model, status}` (with `stream: true` also `updates`) |

**Provenance** - `ollama/generate` and `ollama/chat` results also say which
model exactly answered, with which settings: `model_digest` (the model's
version on that Ollama), `options` (what the request sent), `model_parameters`
(the model's own defaults from `/api/show` - they apply wherever the request
sets nothing, e.g. its temperature), `model_details` (family, size,
quantisation). Looked up once per model and kept for five minutes; `null`
where Ollama cannot tell - the call itself is fine either way.

`ollama/generate` and `ollama/chat` also take `extract: json` and
`invalid_json`: the JSON in the answer, checked on the server, as `json` in
the result - [JSON answers](../workflows.md#json-answers).

- `messages`: a list of `{role, content}` (`system`, `user`, `assistant`);
  anything else fails the task with `[INVALID_PARAMS]`.
- Embeddings need an embedding model (`ollama pull nomic-embed-text`). Embed
  many texts with `input` - one call for all of them (Ollama's `/api/embed`);
  `prompt` is the older one-text call, its vectors are not normalised. In
  Python: `gz.embed(texts, "nomic-embed-text")`.
- `options`: Ollama's model options - `temperature`, `num_predict`, `top_p`,
  `num_ctx`, ... Sampling settings go here: `temperature` directly under
  `params` is an unknown parameter (an error at submit).
- `think: false` makes reasoning models (qwen3, deepseek-r1, ...) answer
  directly, which is much faster; without it the model's default applies.
- `format: json` (or a JSON schema) makes the model answer valid JSON - e.g.
  the actions of an [agent loop](../patterns/agent.md).
- `tools` (chat): tool definitions (`{type: function, function: {name,
  description, parameters}}`) - a model trained for tool calling then answers
  with `message.tool_calls` instead of text; the result keeps them as Ollama
  returns them. Leave `stream` off with tools (a stream is collected as text).
  In Python `gz.ollama(prompt, model, tools=[...])` builds them from task
  functions - see [native tool calling](../patterns/agent.md#native-tool-calling-recommended-for-local-models).
- `images: ["scan/*.png"]`: images of the run the model looks at - files
  of tasks before it ([files](../features/files.md#images-for-models)), for a
  model with vision (`ollama show <model>`: *vision*). Chat: they go with the
  last user message.
- `stream: true` changes nothing for the workflow: the handler collects the
  chunks into one result.
- `context` is passed to Ollama, but the `generate` result does not include
  Ollama's context, so it cannot be chained; use `ollama/chat` with the
  earlier messages instead.

Other tasks use the answer as `${summary.response}` (generate) or
`${title.message.content}` (chat).

## Timeout

The request is cancelled at the task's `timeout` - default
`handlers.ollama.config.timeout`, else 300 s. Large models on a slow machine
need more: set `timeout:` on the task (at most 3600).

## Configuration

```yaml
handlers:
  ollama:
    config:
      base_url: http://localhost:11434   # the Ollama server
      timeout: 300                       # seconds, for tasks without timeout:
      max_concurrent: 2                  # requests at once - across all workers (unset: no limit)
      default_options:                   # used when a task gives no options
        temperature: 0.7
      circuit_breaker:
        failure_threshold: 5             # failed requests before it opens
        success_threshold: 2
        reset_timeout: 60                # seconds before it tries again
        half_open_max_calls: 3
```

`model` is required on every task that uses a model - there is no default
model. Each task execution worker talks to one `base_url`.

**`max_concurrent`** - how many requests this Ollama gets at once, across all
workers and machines (kept in Redis). Ollama works through requests one by
one (or a few, `OLLAMA_NUM_PARALLEL`); without a limit the others wait in its
queue - and that wait counts against their timeout, so with many tasks at once
some time out while Ollama is only busy. With `max_concurrent`, a task waits
in Gleitzeit instead, with status `queued`; once it gets a slot it is
`running`, and its timeout and duration start then. For a local model, set it
to Ollama's own parallelism (1 to 4). A task that can be cancelled is sent
only after Redis confirmed its slot: if a reply about the slot is lost and
cannot be read back, the attempt fails without sending the request - there
is no per-process fallback for it. The same holds for the `max_concurrent` of
an OpenAI-compatible endpoint. A task cancelled before or while it
waits is not sent, and its slot is given back on every exit.

## Errors and retries

| Error | Retried |
|---|---|
| Ollama answers with an error, e.g. an unknown model (`[PROVIDER_ERROR] Ollama API error (status 404): ...`) | 4xx no, 5xx yes |
| Ollama not reachable (`[CONNECTION_REFUSED]`) | yes |
| The request timed out (`Task timed out after 300s`) | yes - it does not count for the circuit breaker (a busy model is slow, not down) |
| Invalid `messages` (`[INVALID_PARAMS]`) | no |

After `failure_threshold` failed `ollama/generate` requests in a row - any
error but a timeout, also an unknown model (404); chat and embeddings do not
count - the circuit breaker opens: while it is open, every Ollama task on that worker fails at once
without calling the server, until `reset_timeout` has passed
([circuit breaker](../features/circuit_breaker.md)). Retry settings:
[retries](../features/retries.md).
