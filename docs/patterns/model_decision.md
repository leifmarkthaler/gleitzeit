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
    gz.map(lambda it: gz.model_decision("ollama:qwen3:4b", it.prompt, it.schema, options=it.options,
                                        name="choice"),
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

## Before a request: `decisions.preflight`

```python
from gleitzeit import decisions

decisions.parse_selector("openai:lab/some-model")
# {"provider": "openai", "endpoint": "lab", "model": "some-model",
#  "identity": "openai:lab/some-model"}
decisions.preflight("ollama:qwen3:4b", schema, {"temperature": 0, "think": False})
# the request a decision with these inputs would send
```

Both are thin: they run the same checks as the decision's request step and
`preflight` returns exactly what that step records - the settings as sent
(an unset one omitted, and listed), `think`, the schema as given and as sent
with each translation, and the provider's constraint. Nothing is submitted
and nothing is resolved: no network, no model list. `preflight` takes the
selector string. An endpoint alias is checked only for its form; the worker
that runs the call resolves it from its configuration and refuses an unknown
one before any request. Anything that cannot be sent faithfully raises
`decisions.RequestRefused` (a `ValueError`).

## The tasks

| Task | Type / method | What it does |
|---|---|---|
| `<name>_request` | `json` / `json/model_request` | Checks selector, options and the actual schema; prepares the provider constraint. Fails before inference when the request cannot be sent faithfully. |
| `<name>_model` | `ollama` / `ollama/generate` or `openai` / `openai/chat` | The existing model handlers, the call marked as a decision's (`answer_evidence: visible-v1`): it also keeps the visible content as delivered. The endpoint alias is resolved on the worker; an unknown one fails before any request. |
| `<name>_read` | `json` / `json/read` | Reads the original visible content with both readers, and applies the completion rule. |
| `<name>_check` | `json` / `json/validate` | The existing validator, against the original schema, `on_invalid: keep`. |
| `<name>` | `json` / `json/decision` | The decision (below). Its whole result is the call's result, as a map body requires. |

### Step names

With `name="choice"` the five tasks are `choice_request`, `choice_model`,
`choice_read`, `choice_check` and `choice` - the same in every run, in a
restored or replayed graph, and when another decision is added before it.
Without a name they are numbered in the order the graph is built
(`decision_request`, `decision_request_2`, ...): adding a decision earlier
renames the later ones. Give explicit names whenever anything reads step
names - a replay's `from_task`, a check's report, your own records. In a map
body the names carry the item's position (`choice[0]`, `choice_model[0]`), so
two maps in one workflow need different names: name each decision by its role
(`red_choice`, `blue_choice`), not only each map.

The read and decision tasks name the decision contract in their definition
(`contract: 2`); the record says `format: 2`. The definition decides which
rules apply - see [Contract](#contract).

## The result

```text
.status            "accepted" | "rejected"
.proposal          the parsed object - only when accepted (None otherwise)
.format            2 - the decision contract the record was made under
.rejection         None, or {stage: "completion" | "syntax" | "schema", reason}
.decision_id       "<run id>/<decision task id>"
.reader            the primary reader
.readings          {"strict-v1": {...}, "compat-v0": {...}}, .readers_agree
.validation        {reached, valid, errors} - reached false when the reading rejected
.model             {provider, endpoint, model, identity, reported_model, response_id}
.completion        the handler's completion evidence (below)
.completion_check  the completion rule's outcome: {failed, kind, reason, known}
.answer            {state, original_sha256, original_chars, derived_sha256,
                   transformations, transformed, withheld} (below)
.request           {options (as sent), think, omitted, constraints, schema,
                   wire_schema, translations}
.hashes            SHA-256 of the exact UTF-8 prompt, of the original answer
                   (answer_sha256) and of the display text (derived_sha256),
                   of the canonical original and wire schema
.answer_chars      the length of the original answer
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

## The answer a decision reads

Both readers read the visible content exactly as the provider delivered it:
the decoded content string, before any stripping or removal of inline blocks.
The model call records it as `visible`:

```text
state    present | empty | null | missing | not_text
text     the content string, unchanged (present and empty only)
sha256   SHA-256 of its exact UTF-8 bytes (present and empty only)
chars    its length (present and empty only)
kind     for not_text: what it was (array, object, number, ...)
```

Missing (no content field), `null`, empty and anything that is not a text are
kept apart; content parts are never joined. Separate reasoning fields the
provider sends (`reasoning`, `reasoning_content`, `thinking`, ...) are not part
of the answer: the decision's stored model result leaves them out and lists
only their names (`withheld`). The hosted handler's display text (`.response`,
with `.completion.transformations`) is a derived view; a decision whose display
text differs from its original says so (`.answer.transformed`). An ordinary
`gz.ollama` / `gz.openai` task's result is unchanged.

The same original content with equivalent completion facts reads the same
through Ollama and through an OpenAI-compatible endpoint. JSON whitespace
around the object is legal; other whitespace (U+00A0, U+2028, U+3000) and a
byte order mark (U+FEFF) are not, nor is an inline `<thought>` or `<think>`
block - even where the display text has them removed or stripped.

## Readers

`strict-v1` accepts one complete JSON object with only JSON whitespace
around it. It rejects duplicate keys at any depth, `NaN` and infinities, a
float beyond the double range or an integer beyond signed 64 bits, a
top-level array or scalar, code fences, prose, a trailing value and
incomplete input.

`compat-v0` is the historical reading, for comparison: from the first `{`
through the last `}`, decoded once (a duplicate key: the last wins). A span
that is no object keeps the original text. Non-finite numbers are kept as
`None` in the value, each listed in `nonfinite` as `{path, value}`: the path
is a list of keys and array indexes, so a key `"a.b"` (`["a.b"]`) and a key
`b` inside `a` (`["a", "b"]`) stay distinct.

Both readings are recorded for every decision; the primary one governs,
chosen before execution. Neither stands in for the other.

## The completion rule

Independent of the readers: an explicit completion failure the provider
reported - a non-empty refusal, a length stop, a content filter, an answer
reported not done (`done: false`), a stream that ended without its terminal
frame - prevents a proposal whichever reader governs. The decision is
rejected at stage `completion` with that cause, also when the text is empty or
not JSON; both readings stay recorded with their own syntax results. A
completion fact the provider did not send stays unknown
(`.completion_check.known: false`) and does not reject. Nothing is repaired,
and no second model call is made.

## Contract

A decision names its contract in its definition: the read and decision tasks
carry `contract: 2`, the model call `answer_evidence: visible-v1`, and the
record `format: 2`. A decision defined before the contract was versioned has
none of them; it read the display text (`text: ${<name>_model.response}`),
applied the completion rule only under `strict-v1`, and its record has no
`format`.

Such decisions are kept, not made again:

- their records - live, archived or exported - verify offline under those
  earlier rules, and are never rewritten;
- a replay from the reading step or later reuses the recorded model answer
  (no provider request) and the check names the run it came from;
- a new submission whose definition holds one (also in a map or loop body)
  is refused before anything runs, and a replay that would run such a
  decision again otherwise than by playback (below) is declined at the replay
  request, before dispatch - nothing runs. Both say how to migrate: build the workflow again with `gz.model_decision`, which
  defines a new decision under the current contract. Ordinary model tasks and
  other JSON tasks are not affected.

The same holds for any decision whose steps do not agree on the current
contract: before a fresh model request, the final step must name
`contract: 2` (not none, not `null`, not another value), the reading step
must read the visible content under contract 2, and the model step must carry
`answer_evidence: visible-v1`. An earlier definition with an explicit `null`
contract, a current definition with the earlier reading step, an earlier
definition whose model step carries the current marker, or an unsupported
contract is refused at submission, and declined at a replay request given
such a definition (the worker also refuses such a model step before it would
run); no proposal is made. The reading
and decision tasks themselves run only with one supported contract, so a
mixed partial replay that would reach them is refused there too. The offline
check treats a named contract other than 2 - `null` included, on the final
step or on the reading step - as neither current nor earlier evidence: never
verified. An earlier record names no contract at all.

A replay is checked before anything is dispatched. A decision defined before
the current contract that the replay would recompute is allowed only on the
playback path: all five of its steps - request, model, reading, validation,
final - are unchanged from the source as whole tasks (the work identity the
replay plan compares: method, protocol, parameters, dependencies and execution
settings such as `map`; compared as JSON, by type: an integer 1 is not `true`
and 0 is not `false`, at any depth) and belong to that decision, its reading
reads its own model step's answer, and that model step is reused from the
source run with a recorded result. So its answer is the source's, no provider
request is made for it, and it comes out as it was recorded (a changed
validation schema alone would reverse it). A map or loop holding such
decisions is reused whole or not replayed. Anything else - a changed step, a
task placed between the model step and the reading, another model method, a
replay from the decision's request or model step - declines the replay at the
request with the reason; nothing runs. A change confined to tasks after the
decision (its consumer, say) is allowed: the decision is reused.

For a run with such a decision, the four forms of a replay request:

| Replay | Outcome |
|---|---|
| no starting task, no definition | everything is scheduled again (a full rerun): declined at the request |
| no starting task, the unchanged definition given | the same: a full rerun, declined |
| from the reading step or later, no definition | played back: the recorded answer reused, no provider request |
| from the reading step or later, the unchanged definition given | the same: played back | The definition, not the record, decides which
rules apply: a record of contract 2 without its format, or a definition
without a contract whose parts are of contract 2, is a contradiction.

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
- the decision's contract, from its definition, and every part of the
  decision of that contract (`contract` in the report: 2, or 1 for the
  earlier form);
- the visible content within itself (state, text, the SHA-256 of its UTF-8
  bytes, length), the display text and its transformations derived again
  from it, and no separate reasoning field in the stored result;
- both readings of the model task's stored answer and completion, and the
  completion rule, whole;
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

What else it does not cover:

- **Upstream binding:** it checks each decision from its own five tasks. It
  does not bind a mapped item's decision to the upstream task that produced
  the item (its prompt, schema or options) - that binding is the caller's to
  verify.
- **Other reads of text:** text read anywhere other than `gz.model_decision` -
  `extract: json`, `gz.repair_json`, a task of your own - is not covered.
- **Source runs:** a reused answer's source run is a run of its own; verify it
  separately (the report names it per step).

Contradictions it names besides recomputed values: a hosted refusal that
differs between the message and the completion record; an attempt whose
status contradicts the failure record it carries (a completed attempt that
also failed, a worker refusal with an HTTP status, an HTTP failure without
one), on decided and on missing decisions; and a decision record whose field
set is not its contract's - a deleted `null` field counts.

### Why a decision was not made

A decision that was not made (`missing`) says why in `failure`, from the
run's records - the attempt records a decision's model call keeps, live or
archived, never the error text:

| `failure.kind` | What happened |
|---|---|
| `request_refused` | The request step refused before any model task: no provider request. (A refusal found when the workflow is defined raises there and makes no run.) |
| `worker_refused` | The worker refused before sending: an unknown endpoint alias, a missing configuration, an invalid parameter, an open circuit breaker, no free slot in time. No request. |
| `connection_failed` | The connection could not be made: the request was not delivered. |
| `delivery_uncertain` | Sent, but no complete reply (a timeout, a dropped connection): the provider may or may not have received or processed it. |
| `http_error` | The provider answered with an error status (`status`). |
| `reply_unusable` | The provider answered with success, but the reply could not be used. |
| `unclassified` | The call failed without such evidence (for example an attempt ended by its worker). |
| `step_failed` | The reading, the check or the decision task failed. |

`failure` also names the step, its attempts and each attempt's kind
(`kinds`). Retries are unchanged and as for any task, decided by the error
code and status: an unknown alias, an invalid parameter or a 4xx (except 408
and 429) is not retried; an open circuit breaker, a 5xx, a timeout or a
connection failure is, within the task's `retry`. A completed rejection (completion, syntax, schema) is a decision,
not a failure. An ordinary model task's attempts carry no such evidence.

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
accepts its settings as one `options` mapping. Only a decision's model call
(marked `answer_evidence: visible-v1`) adds `visible` and `withheld` to its
result. Historical runs and seals are not recomputed; decisions recorded
before the contract was versioned keep their rules (see [Contract](#contract)).
A decision recorded before replay compared literal `$blob` mappings in full,
whose model input contains one or a key such as `$$blob` (for example a
schema declaring a property named `$blob`), can be reported `inconsistent` although its seal verifies - see
[input rules and earlier records](../features/evidence.md#input-rules-and-earlier-records).

## Limitations

- The hosted path is exercised against synthetic services only: at handler
  and graph level, and through `serve` in the isolated test stack, which adds
  one loopback endpoint (`stack-hosted`) for its workers.
- Ollama chat (`ollama/chat`) results keep their existing fields; the
  decision uses generate.
