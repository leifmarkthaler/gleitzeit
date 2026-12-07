"""
JSON answers from models - checked on the server.

A model or program task can ask for its answer as JSON:

    - name: write
      type: ollama
      params:
        model: qwen3.5:4b
        prompt: "..."
        extract: json
        invalid_json: {retry: 2}      # or: fail (the default)

The worker reads the task's text answer (`response` for model tasks, `stdout`
for shell tasks), finds the JSON in it - tolerant of ```fences``` and text
around it - and adds it to the result as `json` (`${write.json.field}`).

An answer with no valid JSON in it either fails the task at once
(`invalid_json: fail`) or is asked for again (`invalid_json: {retry: n}`, up
to n more times; a `prompt` or `messages` gets a note that the last answer
was not valid JSON). Every attempt is recorded with its raw answer; after the
last one the task fails with TASK_RESULT_INVALID - not retried again by the
task's own `retry`, which is for failures of the infrastructure (a timeout,
a provider that is down), not for what a model answered.

Whether the JSON says what it must (fields, values) is a second step - this
module only checks that there is JSON.
"""

import json
import re
from typing import Any, Dict, List, Optional

# Methods whose answer is text, and where the text is in their result
TEXT_FIELD = {
    "ollama/generate": "response",
    "ollama/chat": "response",
    "openai/chat": "response",
    "vllm/completions": "response",
    "vllm/chat": "response",
    "shell/exec": "stdout",
}
PARAMS = ("extract", "invalid_json")
MAX_RETRIES = 10
ANSWER_KEPT = 4000          # characters of an invalid answer kept in the attempt record

_FENCE = re.compile(r"```(?:json|JSON)?\s*\n?(.*?)```", re.S)


def problems(method: str, params: Dict[str, Any]) -> List[str]:
    """What is wrong with a task's `extract` / `invalid_json` - for the loader."""
    out = []
    extract, invalid = params.get("extract"), params.get("invalid_json")
    if extract is None and invalid is None:
        return out
    if method not in TEXT_FIELD:
        return [f"extract / invalid_json are for tasks that answer with text "
                f"({', '.join(sorted(TEXT_FIELD))}), not {method}"]
    if extract is None:
        out.append("invalid_json needs extract: json")
    elif extract != "json":
        out.append(f"extract must be json, not '{extract}'")
    if invalid is not None and _retries(invalid) is None:
        out.append(f"invalid_json must be fail or {{retry: n}} with n from 1 to {MAX_RETRIES}, "
                   f"not {json.dumps(invalid)}")
    return out


def _retries(value) -> Optional[int]:
    """How often to ask again: fail -> 0, {retry: n} -> n; None if invalid."""
    if value in (None, "fail"):
        return 0
    if isinstance(value, dict) and set(value) == {"retry"}:
        n = value["retry"]
        if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= MAX_RETRIES:
            return n
    return None


def retries(params: Dict[str, Any]) -> Optional[int]:
    """None if the task does not ask for JSON; else how often an invalid answer
    is asked for again (0: the task fails at once)."""
    if params.get("extract") != "json":
        return None
    return _retries(params.get("invalid_json")) or 0


def without_options(params: Dict[str, Any]) -> Dict[str, Any]:
    """The parameters the handler gets - without extract / invalid_json."""
    return {k: v for k, v in params.items() if k not in PARAMS}


def text_of(method: str, result: Any) -> str:
    """The text answer in a handler's result."""
    field = TEXT_FIELD.get(method)
    value = result.get(field) if isinstance(result, dict) and field else result
    if not isinstance(value, str):
        raise ValueError(f"the answer has no text ({field or 'result'} is "
                         f"{type(value).__name__})")
    return value


def extract(text: str) -> Any:
    """The JSON in a text: the whole text, a ```fenced``` block, or the one
    object / array standing in it. ValueError (with the reason) if there is
    none - or several, since which one is meant is unclear then."""
    stripped = text.strip()
    if not stripped:
        raise ValueError("the answer is empty")
    try:
        return json.loads(stripped)
    except ValueError as e:
        first_error = e
    fenced = []
    for block in _FENCE.findall(stripped):
        try:
            fenced.append(json.loads(block.strip()))
        except ValueError:
            pass
    found = fenced or _standing(stripped)
    if len(found) == 1:
        return found[0]
    if found:
        raise ValueError(f"{len(found)} JSON values in the answer - which one is meant is unclear")
    raise ValueError(f"no valid JSON in the answer ({first_error})")


def _standing(text: str) -> List[Any]:
    """The objects and arrays standing in a text - not ones *inside* a broken
    object: in `{approved: true, fixes: []}` the `[]` is a fragment, not the
    answer. Brackets of the text around (`[Höhe]`) are counted, not taken."""
    decoder, values, depth, i = json.JSONDecoder(), [], 0, 0
    while i < len(text):
        char = text[i]
        if char in "[{":
            if depth == 0:
                try:
                    value, end = decoder.raw_decode(text, i)
                    values.append(value)
                    i = end
                    continue
                except ValueError:
                    pass
            depth += 1
        elif char in "]}":
            depth = max(0, depth - 1)
        i += 1
    return values


NOTE = ("Your previous answer was not valid JSON ({error}). "
        "Answer again, with valid JSON only - no text around it.")


def retry_params(params: Dict[str, Any], error: str) -> Dict[str, Any]:
    """The parameters for asking again: a note on the prompt (or as a last
    message). Other tasks (a shell program) run again as they are."""
    note = NOTE.format(error=error)
    if isinstance(params.get("prompt"), str):
        return {**params, "prompt": f"{params['prompt']}\n\n{note}"}
    if isinstance(params.get("messages"), list):
        return {**params, "messages": [*params["messages"], {"role": "user", "content": note}]}
    return params
