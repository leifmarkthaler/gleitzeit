# JSON tools

`type: json` - working with JSON data deterministically, each a recorded
step. No model, no program: it runs in the worker.

| Method | Required | Optional | Result |
|---|---|---|---|
| `json/repair` (default) | `text` | | `{json, repaired, changes}` |
| `json/validate` | `data`, `schema` | `on_invalid` | `{valid, json, errors}` |
| `json/model_request` | `model`, `schema` | `options`, `constraints` | the decision's request: selector, settings and schema checked before any inference; refused (not retried) if it cannot be sent faithfully |
| `json/read` | `reader` | `text`, `completion`, `visible`, `contract` | the answer read whole by both readers (`strict-v1`, `compat-v0`), one of them governing |
| `json/decision` | `request`, `answer`, `read`, `validation`, `reader` | `prompt`, `contract` | the decision record: the accepted proposal, or the rejection with its stage and reason, with the evidence the offline check recomputes |

The last three are the steps [`gz.model_decision`](../patterns/model_decision.md)
adds around its model task; they are not meant to be written by hand.

Checking a model's answer takes two stages: is it JSON at all
([`extract: json`](../workflows.md#json-answers), with `json/repair` for
almost-valid answers) - and does the JSON have the fields and values it
should (`json/validate`).

## json/repair - almost-valid JSON

```yaml partial
- name: critique
  type: ollama
  params: {model: qwen3.5:4b, prompt: "Review ... Answer as JSON."}

- name: verdict
  type: json
  method: json/repair
  depends_on: [critique]
  params:
    text: "${critique.response}"
```

```python
verdict = gz.repair_json(critique.response)
fix(draft, verdict.json.fixes)
```

A model sometimes answers in almost-JSON. A repair changes data, so it is a
step of its own: the run shows the text it got, the JSON it made and what it
changed. (Extracting JSON from an answer - `extract: json` on a model task -
never repairs; see [JSON answers](../workflows.md#json-answers).)

Repaired - what was written in the wrong notation:

| In the text | Becomes | `changes` says |
|---|---|---|
| `["a", "b",]`, `{"a": 1,}` | `["a", "b"]`, `{"a": 1}` | `trailing comma removed (line 3)` |
| `{'a': 'x'}`, `'don\'t'` | `{"a": "x"}`, `"don't"` | `single quotes -> double quotes` |
| `// ...`, `# ...`, `/* ... */` | removed | `comment removed` |
| `True`, `False`, `None` | `true`, `false`, `null` | `True -> true` |
| `{approved: true}` | `{"approved": true}` | `quotes added around a key` |
| a line break inside a text | `\n` | `line break inside a text escaped` |
| `"Rename "draft" here"` | `"Rename \"draft\" here"` | `quote inside a text escaped` |

The JSON may stand alone, in a ```` ```json ```` fence or with text around
it. Valid JSON is passed on unchanged: `repaired: false`, `changes: []`. A
`text` that is data already (a reference to a JSON result) is passed on as
it is.

Refused - what a repair would have to make up. The task fails with
`[TASK_RESULT_INVALID] cannot repair: ...` and is not retried (the text
stays the same):

- a truncated answer - it ends inside a text, an object or a comment (a
  model that hit its token limit); completing it would invent content;
- prose without JSON, or an empty text;
- a word outside quotes that is not a key (`{"approved": yes}`), and a
  quote inside a text where it is unclear where the text ends
  (`"Er sagte "ja", dann"`);
- several JSON values, or a valid and a broken one (`Entwurf: {...}
  Final: {...}`) - which one is meant is unclear;
- brackets that do not match.

## json/validate - data checked against a JSON Schema

```yaml partial
- name: checked
  type: json
  method: json/validate
  depends_on: [critique]
  params:
    data: "${critique.json}"
    schema:
      type: object
      required: [approved]
      properties:
        approved: {type: boolean}
        fixes: {type: array, items: {type: string, minLength: 1}, maxItems: 5}
    on_invalid: fail             # (default) or keep
```

```python
checked = gz.validate_json(critique.json, Verdict)     # a JSON Schema (dict) or a pydantic class
```

- `schema`: a JSON Schema, draft 2020-12 - written in the definition, or
  generated: a pydantic class's `model_json_schema()` (with `$defs` /
  `$ref`); `gz.validate_json` takes the class itself. Only what a JSON Schema
  can express is checked - types, required fields, lengths, ranges, patterns,
  allowed values; a pydantic class's own validators are Python and not part
  of its schema. A schema that is not a valid JSON Schema is refused at
  submit (one given by reference, `${...}`, when the task runs).
- Valid: `{valid: true, json: <the data>, errors: []}`.
- Not valid, `on_invalid: fail` (default): the task fails with the
  problems and where they are - the first 5 in the message, `; and N more`,
  all of them in the task's metadata (`errors`): `[TASK_RESULT_INVALID] not
  valid: fixes: at most 5 items, has 7; summary: missing text`
  - and is not retried (the data stays the same).
- Not valid, `on_invalid: keep`: the task completes with `{valid: false,
  json, errors: [...]}`, for the workflow to decide - a branch on
  `${checked.valid}`, a model asked to correct its answer with
  `${checked.errors}`.

The messages say where (`steps.0`) and what, in words meant to be read -
by a person in the run's record, and by a model asked to correct its answer:

| Problem | Message |
|---|---|
| a required field missing | `summary: missing text` |
| a wrong type | `approved: should be true or false, is a text` |
| too few / too many items | `steps: at least 2 items, has 1` |
| a text too short / too long | `fixes.1: at least 1 character, has 0` |
| not one of the allowed values | `status: should be one of "ok", "fix"` |

