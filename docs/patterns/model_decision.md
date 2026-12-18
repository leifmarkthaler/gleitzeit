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
| `options` | Per-invocation settings, sent as given. Ollama: `temperature`, `seed`, `num_predict`, `top_p`, `top_k`, `num_ctx`, `repeat_penalty`, `min_p`, `stop`. Hosted: `temperature`, `seed`, `max_tokens`, `top_p`, `stop`. The other provider's name for a setting is refused, not translated. |
| `reader` | The primary whole-message reader, `"strict-v1"` (default) or `"compat-v0"`. Both readings are recorded; only the primary decides. |
| `constraints` | `"require"` (default): the schema is sent as the provider's structured-output constraint (Ollama `format`; hosted `response_format` of type `json_schema`, named, `strict: true`). `"omit"`: an explicit, recorded choice to send none. The answer is validated against your original schema either way. |
| `timeout`, `retry` | The model task's limit and its infrastructure retry policy. |

Refused when the workflow is defined: a malformed selector or URL, an unknown
or conflicting option given literally, an unknown reader, a literal schema
that cannot be sent faithfully (conditional keywords such as `if`/`then`,
`oneOf`, `not`, `patternProperties`, `$ref`; an unsupported keyword; a root
that is not an object). The same checks run again on the worker before
inference for values given by reference. A homogeneous string `enum` without
a `type` gets `type: string` added in the wire schema (lossless, recorded).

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
.request           {options, constraints, schema, wire_schema, translations}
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
incomplete input. A refusal, a length stop, a content filter or a stream that
ended without its terminal frame prevents acceptance even when the JSON is
valid. Unknown completion metadata does not reject; it is reported
(`completion_known: false`).

`compat-v0` is the historical reading, for comparison: from the first `{`
through the last `}`, decoded once (a duplicate key: the last wins). A span
that is no object keeps the original text. Non-finite numbers are kept as
`None` in the value, with their paths and spelling in `nonfinite`.

## Completion evidence

The model handlers keep, beside their unchanged result fields, a
`completion` record:

- OpenAI-compatible chat: `requested_model`, `reported_model`,
  `response_id`, `finish_reason`, `refusal`, `transformations` of the
  delivered text (`removed <thought> blocks`, `stripped surrounding
  whitespace`), `endpoint`, `missing`.
- Ollama generate: `requested_model`, `reported_model`, `done`,
  `done_reason`, `stream`, `terminal_frame`, `missing`. A stream that ends
  without its terminal frame returns what arrived, marked incomplete.

A field the service did not send stays `None` and is named in `missing`; it is
never filled in from the request. No hidden reasoning, key or endpoint URL is
part of the evidence.

## Offline check

```python
from gleitzeit import decisions

report = await decisions.check(manifest)           # an archived or exported run
report = await decisions.check_run(redis, run_id)  # a live run's records
```

For every decision it recomputes from the run's primary records, with no
model call: the request from its own inputs; the settings, constraint,
endpoint and model the model task was actually given; the hashes of prompt,
answer and schemas; both readings; the validation against the original
schema; the status and the proposal; the completion evidence; and the model
task's completed attempt (joined by its recorded input fingerprint).

Verdicts: `verified`, `inconsistent` (each problem named), `incomplete` (a
needed record is missing; never verified) or `missing` (the decision was never
made; the failed step is named). The decision's own status is reported apart,
so a legitimate rejection verifies like an acceptance. Each decision also
reports its model task's attempts (`observed`, `completed`).

The check establishes the internal consistency of the stored records. It
cannot establish what a provider billed, that a request reached the provider
exactly once, or that a wholly replaced set of records is authentic - that is
what seals and the archive are for.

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

- The hosted path is exercised against synthetic services at handler and
  graph level; the isolated test stack configures no OpenAI-compatible
  endpoint for its workers.
- Ollama chat (`ollama/chat`) results keep their existing fields; the
  decision uses generate.
- The slot-path corrections of the 0.5.9.1 maintenance line are not part of
  this line yet.
