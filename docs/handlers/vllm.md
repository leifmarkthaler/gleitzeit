# vLLM handler

Sends prompts to a model served by [vLLM](https://docs.vllm.ai) through its
OpenAI-compatible API (`type: vllm`). `type: llm` selects the
[Ollama handler](ollama.md), not this one. The
[OpenAI-compatible handler](openai.md) (`type: openai`) talks to vLLM as well -
and to other services, by named endpoints; prefer it for new workflows. The task fields are in
[workflows.md](../workflows.md).

```bash
pip install vllm
vllm serve Qwen/Qwen2.5-7B-Instruct --port 8001     # 8000 is the Gleitzeit API
```

```yaml
name: vllm-example
tasks:
  - name: answer
    type: vllm
    method: vllm/chat
    timeout: 120
    params:
      model: Qwen/Qwen2.5-7B-Instruct
      messages:
        - {role: system, content: You answer in one paragraph.}
        - {role: user, content: "What is a Redis consumer group?"}
      max_tokens: 300
      temperature: 0.3

  - name: tagline
    type: vllm
    depends_on: [answer]
    params:
      model: Qwen/Qwen2.5-7B-Instruct
      prompt: "A one-line tagline for this explanation: ${answer.message.content}\nTagline:"
      max_tokens: 30
      stop: ["\n"]
```

## Methods and parameters

| Method | Required | Optional | Result |
|---|---|---|---|
| `vllm/completions` (default) | `model`, `prompt` | `max_tokens`, `temperature`, `top_p`, `top_k`, `frequency_penalty`, `presence_penalty`, `stop`, `stream`, `logprobs`, `n`, `echo`, `best_of` | `{response, text, model, finish_reason, usage, id, created}` |
| `vllm/chat` | `model`, `messages` | the same, without `echo` and `best_of` | `{response, message: {role, content}, model, finish_reason, usage, id, created}` - `response` is the message's text |
| `vllm/models` | - | - | the served models (a list, as `/v1/models` returns them) |

- `model` must be the name vLLM serves (`vllm/models` lists it).
- `messages`: a list of `{role, content}`; anything else fails the task with
  `[INVALID_PARAMS]`.
- Without `max_tokens` / `temperature` the configured defaults are used (256,
  0.7).
- With `n` > 1 the result holds only the first choice.
- `stream: true` changes nothing for the workflow: the handler collects the
  chunks into one result (then with `chunks`, the number of chunks, instead of
  `id`/`created`).

Other tasks use the answer as `${tagline.text}` (completions) or
`${answer.message.content}` (chat).

## Timeout

The request is cancelled at the task's `timeout` - default
`handlers.vllm.config.timeout`, else 300 s (at most 3600).

## Configuration

```yaml
handlers:
  vllm:
    config:
      base_url: http://localhost:8001    # the vLLM server (default)
      timeout: 300                       # seconds, for tasks without timeout:
      default_max_tokens: 256
      default_temperature: 0.7
      api_key: null                      # sent as "Authorization: Bearer ..." if set
      circuit_breaker:
        failure_threshold: 5             # failed completions in a row before it opens
        success_threshold: 2
        reset_timeout: 60                # seconds before it tries again
        half_open_max_calls: 3
```

The keys may also sit directly under `handlers.vllm`. `model` is required on
every completions and chat task - there is no default model.

## Errors and retries

| Error | Retried |
|---|---|
| vLLM answers with an error, e.g. an unknown model (`[PROVIDER_ERROR] vLLM API error (status 404): ...`) | 4xx no, 5xx yes |
| vLLM not reachable (`[CONNECTION_REFUSED]`) | yes |
| The request timed out (`Task timed out after 120s`) | yes |
| Invalid `messages` (`[INVALID_PARAMS]`) | no |

After `failure_threshold` failed `completions` requests in a row the circuit
breaker opens: while it is open, every vLLM task on that worker fails at once
without calling the server ([circuit breaker](../features/circuit_breaker.md)).
Retry settings: [retries](../features/retries.md).
