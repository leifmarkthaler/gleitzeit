# JSON tools

`type: json` - working with JSON data deterministically, each a recorded
step. No model, no program: it runs in the worker.

| Method | Required | Result |
|---|---|---|
| `json/repair` (default) | `text` | `{json, repaired, changes}` |

Planned: `json/validate` - a JSON Schema check, the second stage of checking
a model's answer for YAML workflows (whether the JSON has the fields and
values it should).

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
| `"Satz "Fadenzug" prüfen"` | `"Satz \"Fadenzug\" prüfen"` | `quote inside a text escaped` |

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
