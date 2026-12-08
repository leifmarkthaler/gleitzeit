# Kev handler (`type: kev`)

[Kev](https://github.com/jaredpalmer/kev) is a decision model, not a text
model: it reads a text (`state`) and answers typed questions about it in one
pass - each answer with a calibrated probability per option. It runs on its
own server (`python -m kev.serve`; MLX on Apple Silicon, CUDA elsewhere), which
this handler calls. Kev tasks are agents: the run's Agents tab shows the text
and questions, the answers with their probabilities, the checkpoint that
answered and the tokens ([agents](../features/agents.md)).

```yaml
name: triage
tasks:
  - name: route
    type: kev                            # kev/decide is the default method
    params:
      state: "Shoes arrived two weeks late and in the wrong size. Also two charges on my card."
      questions:
        department:
          type: choice
          instructions: "Which team should handle this?"
          criteria:
            returns: "Exchanges, refunds, wrong or damaged items"
            shipping: "Delivery status, delays, lost packages"
            billing: "Charges, invoices, payment problems"
        escalate:
          type: noul
          instructions: "Does this need urgent human attention?"
        frustration:
          type: score
          instructions: "How frustrated is the customer?"
          criteria: ["Calm", "Frustrated", "Very angry"]
```

```python
import gleitzeit as gz

@gz.workflow
def triage(ticket):
    return gz.kev.decide(ticket, {
        "department": {"type": "choice", "instructions": "Which team should handle this?",
                       "criteria": {"returns": None, "shipping": None, "billing": None}},
    })
```

## Methods and parameters

| Method | Required | Optional | Result |
|---|---|---|---|
| `kev/decide` (default) | `state`, `questions` | `model` (`kev-latest`), `separate` (false: all questions in one pass; true: each in its own) | `{model, kev, answers, usage, latency_ms, response}` |
| `kev/permute` | `state`, `questions`, `question` (the id of a choice question) | `n_perm` (6, 1 to 64), `seed`, `model` | `{model, kev, question, runs, argmax_stable, spread, response}` |
| `kev/models` | - | - | `{model, kev, base_url}` |

All take `timeout` - seconds per request, default `handlers.kev.config.timeout`
(600). The task's own `timeout` is for the whole task.

- **Questions** - `{id: {type, instructions, criteria}}`; the id is yours, Kev
  never sees it. `choice`: `criteria` names 1 to 255 options, each with a
  description or `null`; the answer is `choice` (the most likely),
  `probabilities` per option and `confidence`. `noul`: a yes/no question,
  optional descriptions for `true` / `false`; the answer is `noul`, the
  probability of yes. `score`: `criteria` lists 1 to 255 levels from lowest to
  highest; the answer is `score` (the mean level, from 0) with `probabilities`
  per level. Questions do not see each other.
- **`state`** - a text, an object or a list (Kev turns the last two into
  labelled text), up to 65,536 tokens; a longer one is refused by the server
  (`[TASK_PARAMETER_ERROR]`, not retried). Each model card says how long a text
  can get before accuracy drops (8,192 tokens for Kev-0.8B, 4B and 9B).
- **`model`, `kev`** - every result names the checkpoint the server runs
  (`model`: e.g. `jaredpalmer/kev-0.8b@v1.0`, not just `kev-latest`) and its
  details (`kev`: base model, adapter, backend, dtype, calibration
  temperature) - the run records which Kev answered.
- **`response`** - the answers as one line (`department: returns (0.47);
  escalate: yes 0.93; frustration: 1.44 of 0-2`), for the Agents tab and a
  later prompt.
- **`kev/permute`** - the same choice question under `n_perm` option orders
  (the first as given): `runs` (per order: `order`, `probabilities`,
  `choice`), `argmax_stable` (the same choice every time), `spread` per option
  (largest minus smallest probability). Kev's answers can depend on the
  order of the options.

A request is checked before it is sent - an unknown question type, a choice
without options, a score whose levels are not a list fail at once
(`[TASK_PARAMETER_ERROR]`).

## Configuration

```yaml
handlers:
  kev:
    config:
      base_url: http://127.0.0.1:8009    # the default
      timeout: 600                       # per request
      max_concurrent: 1                  # requests the server gets at once, across all workers
      # api_key_file: ~/.gleitzeit/kev_api_key
```

- **`max_concurrent`** - unset: no limit. Kev batches what it gets; on a
  laptop a larger model with many requests at once can outgrow the memory
  (Kev-4B, 16 GB). With a limit, the other tasks wait in Gleitzeit with status
  `queued` and their timeout starts when Kev takes them
  ([concurrency](../../src/gleitzeit/core/concurrency.py)).
- **The key** - a server started with `KEV_API_KEY` wants a bearer key:
  `KEV_API_KEY` in the worker's environment, else `api_key_file`, else
  `api_key`. Never a task parameter, so it is not in the run's record; an
  error that repeats it shows `***`.

## Errors

| Error | Retried |
|---|---|
| `[NETWORK_UNREACHABLE]` - no server at `base_url` (the message says to start `kev.serve`) | yes |
| `[PROVIDER_TIMEOUT]` - no answer within `timeout` | yes |
| `[PROVIDER_ERROR] ... (status 5xx)`, an answer that is not JSON | yes |
| `[PROVIDER_ERROR] ... (status 4xx)` | no |
| `[TASK_PARAMETER_ERROR]` - a request refused by the server (422: e.g. a text over 65,536 tokens) or by the checks before it | no |
| `[AUTHENTICATION_FAILED]` - 401 / 403: no key or the wrong one | no |
