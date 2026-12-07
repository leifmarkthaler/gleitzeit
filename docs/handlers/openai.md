# OpenAI-compatible handler

`type: openai` sends a prompt (or a conversation) to any service that speaks
the OpenAI chat API: Gemini and Gemma 4 (Google AI Studio), OpenAI, vLLM, LM
Studio, Groq, Together, Ollama's `/v1`, ... The services are named endpoints
in `gleitzeit.yaml`; a task picks one by name.

```yaml
name: openai-example
tasks:
  - name: slogan
    type: openai
    timeout: 120
    params:
      endpoint: gemini
      model: gemma-4-31b-it
      system: You write short, plain slogans.
      prompt: "A slogan for a workflow engine that records every run."
      temperature: 0.7

  - name: shout
    type: python
    depends_on: [slogan]
    params:
      code: result = inputs["slogan"]["response"].upper()
```

## Endpoints and keys

```yaml partial
handlers:
  openai:
    config:
      timeout: 300                  # seconds; a task's own timeout wins
      default: gemini               # the endpoint of a task that names none
      endpoints:
        gemini:
          base_url: https://generativelanguage.googleapis.com/v1beta/openai
          api_key_env: GEMINI_API_KEY
          api_key_file: ~/.gleitzeit/gemini_api_key
        vllm:
          base_url: http://localhost:8001/v1
          max_concurrent: 4         # requests at once, across all workers (unset: no limit)
        openai:
          base_url: https://api.openai.com/v1
          api_key_env: OPENAI_API_KEY
```

- `base_url` includes the API version path; the handler adds `/chat/completions`
  or `/models`.
- `max_concurrent` (per endpoint): how many requests it gets at once, across
  all workers - the others wait in Gleitzeit (status `queued`), their timeout
  starts when they get a slot. For a local server (vLLM, LM Studio) that works
  through requests a few at a time.
- The key: `api_key_env` (the environment of `gleitzeit serve` - its workers
  inherit it), else `api_key_file` (a file only you can read: `umask 077;
  printf '%s' 'KEY' > ~/.gleitzeit/gemini_api_key`), else `api_key` in the
  file. A key is never a task parameter, so it does not end up in the run
  history or the archive.
- A single service can be configured flat: `base_url` and the key settings
  directly under `config` (the endpoint `default`).

## Methods and parameters

| Method | Parameters | Result |
|---|---|---|
| `openai/chat` (default) | `model`; `prompt` (with an optional `system`) or `messages`; optional `endpoint`, `temperature`, `max_tokens`, `top_p`, `stop`, `seed`, `tools`, `tool_choice`, `response_format`, `keep_thoughts`, `images` | `{response, message, model, finish_reason, usage, endpoint}` |
| `openai/models` | optional `endpoint` | the endpoint's model ids |

`openai/chat` also takes `extract: json` and `invalid_json`: the JSON in the
answer, checked on the server, as `json` in the result -
[JSON answers](../workflows.md#json-answers).

- `response` is the answer's text; `message` the whole message, with
  `tool_calls` when the model calls a tool - their `arguments` as a dict (the
  API sends JSON text). This is the shape [gz.agent](../patterns/agent.md)
  reads.
- Gemma writes its reasoning into the text as `<thought>...</thought>`; it is
  removed from `response` and `message.content` unless `keep_thoughts: true`.
- `tools`: tool definitions in the OpenAI format; in Python
  `gz.openai(prompt, model, tools=[...])` builds them from task functions.
- `images: ["scan/*.png"]`: images of the run the model looks at
  ([files](../features/files.md#images-for-models)) - sent with the last user
  message as `image_url` parts (data URLs).

## Errors and retries

An error answer is reported with its HTTP status, `Endpoint 'gemini' answered
with an error (status 503): ...`, and [retried](../features/retries.md) like
any HTTP status: 429 (rate limit) and 5xx (e.g. "the model is overloaded")
are retried, each attempt in the run's history; 400, 401, 403 and 404 fail
at once. An endpoint that cannot be reached or does not answer in time is
retried as well. A [circuit breaker](../features/circuit_breaker.md) per
endpoint stops calling one that keeps failing.

## In Python

```python
import gleitzeit as gz

@gz.workflow
def slogan():
    text = gz.openai("A slogan for a workflow engine.", "gemma-4-31b-it", endpoint="gemini")
    return text.response
```

The agentic patterns with Gemma 4: `python examples/agentic/local_models.py --model openai:gemma-4-31b-it`
([local_models.py](../../examples/agentic/local_models.py)).
