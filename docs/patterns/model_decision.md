# Structured model decisions: `gz.model_decision`

One structured decision from a local or hosted model, as ordinary tasks of your
workflow, checked against your JSON Schema and verifiable offline afterwards.
The same call works standalone, in a map body (one decision per item) and in
a loop. It adds tasks to the graph you are building: no nested workflow, no
synchronous wait, no scheduler of its own.

```python
import gleitzeit as gz

CHOICE = {"type": "object", "required": ["choice"], "additionalProperties": False,
          "properties": {"choice": {"enum": ["open", "defer", "stop"]}}}

@gz.workflow
def moment(items):
    gz.map(lambda it: gz.model_decision("ollama:qwen3:4b", it.prompt, it.schema, options=it.options),
           items, name="decisions")
```

## The call

```text
gz.model_decision(model, prompt, schema, *, options=None, reader="strict-v1",
                  constraints="require", system=None, name=None, timeout=None,
                  retry=None, depends_on=None, join=None, optional=None)
```

| Argument | Meaning |
|---|---|
| `model` | `"ollama:<model>"` (the worker's Ollama) or `"openai:<endpoint>/<model>"` (an OpenAI-compatible endpoint configured on the worker, by its alias; split at the first slash, so the model keeps further slashes and tags). Known when the graph is built. No URL, no default endpoint, no substitution. |
| `prompt` | The text the model sees. A value or a reference (`item.prompt`). |
| `schema` | A JSON Schema object (root `type: object`), a pydantic model class or a reference to a task's result (each item's own). |
| `options` | Per-invocation settings, sent as given. Ollama: `temperature`, `seed`, `num_predict`, `top_p`, `top_k`, `num_ctx`, `repeat_penalty`, `min_p`, `stop`, and `think` (true or false; sent as Ollama's request-level `think`, not inside its options). Hosted: `temperature`, `seed`, `max_tokens`, `top_p`, `stop`. Each value must have the setting's JSON type (a number; an integer for `seed`, `num_predict`, `top_k`, `num_ctx`, `max_tokens`; a text or list of texts for `stop`; a boolean for `think` - `true` is never a number). The other provider's name for a setting is refused, not translated. A setting given as `None` is not sent; the request records it under `omitted`. |
| `reader` | The primary whole-message reader, `"strict-v1"` (default) or `"compat-v0"`. Both readings are recorded; only the primary decides. |
| `constraints` | `"require"` (default): the schema is sent as the provider's structured-output constraint (Ollama `format`; hosted `response_format` of type `json_schema`, named, `strict: true`). `"omit"`: an explicit, recorded choice to send none. The answer is validated against your original schema either way. |
| `timeout`, `retry` | The model task's limit and its infrastructure retry policy. |

Refused when the workflow is defined: a malformed selector or URL, an unknown,
conflicting or ill-typed option given literally, an unknown reader, a schema
that is not a valid JSON Schema (for example `required` that is not a list),
or one that cannot be sent faithfully (conditional keywords such as
`if`/`then`, `oneOf`, `not`, `patternProperties`, `$ref`, or an unsupported
keyword - at any depth, including under a schema-valued
`additionalProperties`; a root that is not an object). The same checks run on
the worker before inference for values given by reference, so a refused
per-item schema or setting makes no model call. A homogeneous string `enum`
without a `type` gets `type: string` added in the wire schema (lossless,
recorded).

Ollama's `think` setting is passed as given: `think: false` reproduces a
caller that already sends it on the plain Ollama path. Leaving it unset sends
nothing, and the model's default applies.

## The tasks

| Task | Type / method | What it does |
|---|---|---|
| `<name>_request` | `json` / `json/model_request` | Checks selector, options and the actual schema; prepares the provider constraint. Fails before inference when the request cannot be sent faithfully. |
| `<name>_model` | `ollama` / `ollama/generate` or `openai` / `openai/chat` | The existing model handlers. The endpoint alias is resolved on the worker; an unknown one fails before any request. |
| `<name>_read` | `json` / `json/read` | Reads the complete delivered text with both readers. |
| `<name>_check` | `json` / `json/validate` | The existing validator, against the original schema, `on_invalid: keep`. |
| `<name>` | `json` / `json/decision` | The decision (below). Its whole result is the call's result, as a map body requires. |

## The result

```text
.status            "accepted" | "rejected"
.proposal          the parsed object - only when accepted (None otherwise)
.rejection         None, or {stage: "completion" | "syntax" | "schema", reason}
.decision_id       "<run id>/<decision task id>"
.reader            the primary reader
.readings          {"strict-v1": {...}, "compat-v0": {...}}, .readers_agree
.validation        {reached, valid, errors} - reached false when the reading rejected
.model             {provider, endpoint, model, identity, reported_model, response_id}
.completion        the handler's completion evidence (below)
.request           {options (as sent), think, omitted, constraints, schema,
                   wire_schema, translations}
.hashes            SHA-256 of the exact UTF-8 prompt and answer, of the canonical
                   original and wire schema
.answer_chars      the length of the delivered answer
```

A rejected answer is a completed decision without a proposal: a refusal, a
malformed answer or a length stop never turns into an empty action or a stop.
An intentional `{"choice": "stop"}` is a valid proposal. Nothing is repaired,
no reader falls back to another, no second model call is made.

An execution failure (the provider fails, the call times out after its
retries) fails the model task as any task fails: the tasks after it do not
run, and the offline check reports the decision as missing. A retry of the
model task is an infrastructure retry, recorded as an attempt; it is not a
new decision.

## Readers

`strict-v1` accepts one complete JSON object with only JSON whitespace
around it. It rejects duplicate keys at any depth, `NaN` and infinities, a
float beyond the double range or an integer beyond signed 64 bits, a
top-level array or scalar, code fences, prose, a trailing value and
incomplete input. A refusal, a length stop, a content filter, a `done: false`
reported by the service or a stream that ended without its terminal frame
prevents acceptance even when the JSON is valid; that cause is the rejection
(stage `completion`), also when the text is empty or not JSON - a refusal
without content is rejected as a refusal. Unknown completion metadata does
not reject; it is reported (`completion_known: false`).

`compat-v0` is the historical reading, for comparison: from the first `{`
through the last `}`, decoded once (a duplicate key: the last wins). A span
that is no object keeps the original text. Non-finite numbers are kept as
`None` in the value, each listed in `nonfinite` as `{path, value}`: the path
is a list of keys and array indexes, so a key `"a.b"` (`["a.b"]`) and a key
`b` inside `a` (`["a", "b"]`) stay distinct.

## Completion evidence

The model handlers keep, beside their unchanged result fields, a
`completion` record:

- OpenAI-compatible chat: `requested_model`, `reported_model`,
  `response_id`, `finish_reason`, `refusal`, `transformations` of the
  delivered text (`removed <thought> blocks`, `stripped surrounding
  whitespace`), `endpoint`, `missing`.
- Ollama generate: `requested_model`, `reported_model`, `done` (`true`,
  `false`, or `None` when the service did not say), `done_reason`, `stream`,
  `terminal_frame`, `missing`.

An ordinary streamed `gz.ollama(..., stream=True)` whose stream ends before
its terminal frame fails its task (`[TASK_RESULT_INVALID]`, not retried, as
before): nothing downstream receives the partial text as an answer. The
failure's error text keeps the evidence - the characters that arrived and the
completion record. A complete stream is unchanged. `gz.model_decision` itself
never streams.

A field the service did not send stays `None` and is named in `missing`; it is
never filled in from the request. No hidden reasoning, key or endpoint URL is
part of the evidence.

## Offline check

```python
from gleitzeit import decisions

report = await decisions.check(manifest)           # an archived or exported run
report = await decisions.check_run(redis, run_id)  # a live run's records
```

For every decision it rebuilds from the run's primary records, with no model
call, and compares by JSON type (`true` is never `1`, `false` never `0`):

- the request, re-prepared from the request task's own input, whole;
- the model, endpoint, settings, `think` and constraint the model task was
  actually given;
- both readings of the model task's stored answer and completion, whole;
- the validation of the read object against the original schema, whole
  (an accepted proposal must satisfy that schema);
- the decision record assembled again from those parts - every published
  field: status, proposal, rejection stage and reason, readings and their
  agreement, validation, model identity and reported model, completion,
  request, hashes, answer length;
- the attempts of all five steps, bound to each task's own execution: numbered
  1..n without a gap, n equal to the task's attempt counter, each with its
  execution id, no execution recorded twice or for another task, exactly one
  completed attempt - the last, and the task's recorded execution - and
  earlier ones ended without a result (failed, interrupted, lost). The model
  task's completed attempt carries the fingerprint of its own input; two
  requests with identical inputs are told apart by their executions;
- the execution facts the model task's result records twice, against its
  completion record and the request: Ollama's recorded effective options and
  model; the hosted endpoint, finish reason, delivered message content and
  model (the reported model if the provider sent one, else the requested
  one). A fact the provider did not send stays unknown and is not compared;
  documented text transformations are part of the record. Every step's
  record must belong to this run.

Verdicts: `verified`, `inconsistent` (each problem named), `incomplete` (a
needed record is missing or malformed; never verified), `missing` (the
decision was never made; the failed step is named) or `reused` (below). The
decision's own status is reported apart, so a legitimate rejection verifies
like an acceptance. Each decision reports every step's attempts
(`observed`, `completed`). A malformed decision - a malformed attempt or
execution id included - gets its own diagnostic; the others are still checked.

The run verifies only when it has evidence - its graph and task records, each
graph task recorded once - and every decision verifies. A map over no items
has no decisions and verifies; a run id without records does not.

**Reuse.** A replay can reuse some or all of a decision's tasks from its
source run. The check classifies each step from its own record and reports:

- `reused_steps` - the reused steps, each with its source run and task;
- `model_execution` - `fresh` (the model call ran in this run; its attempts
  are counted and checked), `reused` (the answer is the source run's) or
  `missing` (it did not complete).

| Replayed from | Model calls | `model_execution` | Verdict |
|---|---:|---|---|
| the decision's request task | 1 | `fresh` | `verified` |
| its model task (the request reused) | 1 | `fresh` | `verified`, `request` named as reused |
| its read task (request and answer reused) | 0 | `reused` | `reused` |
| a downstream task (the whole decision reused) | 0 | `reused` | `reused` |

A reused step's attempts belong to the source run and are not looked for in
this one; everything recorded in this run is still recomputed, and a
contradiction makes the decision `inconsistent` whatever was reused. A reused
model answer is never verified as a fresh call: check the source run (keep its
records or archive). The check does not follow reuse across runs. A fully
reused decision keeps its source's `decision_id`.

The check establishes the internal consistency of the stored records. It
cannot establish what a provider billed, that a request reached the provider
exactly once (the attempt counts are what Gleitzeit observed, not what a
provider received), or that a wholly replaced, self-consistent set of records
is authentic - that is what seals and the archive are for.

## For a consumer

The caller supplies the visible prompt and the permitted schema, reads
`.status` and `.proposal`, and applies its own domain rules: legality of the
action for the actor and the state, resolving competition between actors for
one resource, applying the action, time, checkpoints and analysis. Gleitzeit
runs the workflow and the model operation; it decides nothing about the
domain. A schema-valid proposal can still be rejected by the caller.

## Compatibility

`gz.ollama`, `gz.openai`, `gz.validate_json`, `gz.repair_json`, `extract:
json` with its re-ask rounds and the tool-using `gz.agent` are unchanged. The
model handlers' old result fields are unchanged; `openai/chat` additionally
accepts its settings as one `options` mapping. Historical runs and seals are
not recomputed.

## Limitations

- The hosted path is exercised against synthetic services only: at handler
  and graph level, and through `serve` in the isolated test stack, which adds
  one loopback endpoint (`stack-hosted`) for its workers.
- Ollama chat (`ollama/chat`) results keep their existing fields; the
  decision uses generate.
- The slot-path corrections of the 0.5.9.1 maintenance line are not part of
  this line yet.
