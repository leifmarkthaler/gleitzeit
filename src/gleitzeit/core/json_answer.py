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
    """What is wrong with a task's `extract` / `invalid_json` - or with a
    json/validate task's schema and on_invalid - for the loader."""
    if method == "json/validate":
        return validate_problems(params)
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
    found, broken = (fenced, 0) if fenced else _standing(stripped, count_broken=True)
    if len(found) == 1 and not broken:
        return found[0]
    if found and broken:
        raise Unclear("a valid and a broken JSON object in the answer - which one is meant is unclear")
    if found:
        raise Unclear(f"{len(found)} JSON values in the answer - which one is meant is unclear")
    raise ValueError(f"no valid JSON in the answer ({first_error})")


class Unclear(ValueError):
    """Several JSON values in one answer."""


def _standing(text: str, count_broken: bool = False):
    """The objects and arrays standing in a text - not ones *inside* a broken
    object: in `{approved: true, fixes: []}` the `[]` is a fragment, not the
    answer. Brackets of the text around (`[Höhe]`) are counted, not taken.
    With count_broken: (values, how many objects - `{` - did not parse)."""
    decoder, values, depth, i, broken = json.JSONDecoder(), [], 0, 0, 0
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
                    broken += char == "{"
            depth += 1
        elif char in "]}":
            depth = max(0, depth - 1)
        i += 1
    return (values, broken) if count_broken else values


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


# ---------------------------------------------------------------- repairing almost-valid JSON
#
# A step of its own (type: json, method: json/repair - handlers/json_handler.py),
# never done inside `extract`: a repair changes data, so the run shows its input,
# its output and what it changed. Syntactic only - what a model got wrong in the
# notation, never what it did not write: a truncated answer, prose or an empty
# result is refused, not completed.

class RepairError(ValueError):
    """The text cannot be repaired without making something up."""


_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PYTHON = {"True": "true", "False": "false", "None": "null"}
_CLOSES = {"{": "}", "[": "]"}


def repair(text: str):
    """(value, changes): the JSON in a text, repaired where its notation is
    wrong. `changes` says what was changed, with lines ([] if nothing was).
    RepairError if it cannot be repaired - truncated, prose, several values."""
    if not isinstance(text, str):
        raise RepairError(f"the answer is not a text but {type(text).__name__}")
    try:
        return extract(text), []
    except Unclear as e:
        raise RepairError(str(e))
    except ValueError:
        pass
    blocks = _FENCE.findall(text)
    if len(blocks) > 1:
        raise RepairError(f"{len(blocks)} fenced blocks in the answer - which one is meant is unclear")
    region = blocks[0] if blocks else text
    offset = text.index(region) if blocks else 0
    value, changes = _repair_region(region)
    line_of = lambda pos: text.count("\n", 0, offset + pos) + 1          # noqa: E731
    return value, _summary(changes, line_of)


_MAX_BRACKET_FIXES = 4


def _repair_region(region: str):
    """(value, changes) of the JSON in `region` (each { or [ tried as its start)."""
    errors = []
    for start in _starts(region):
        try:
            repaired, end, changes = _scan_fixing(region, start)
        except RepairError as e:
            errors.append(e)
            continue
        try:
            value = json.loads(repaired)
        except ValueError as e:
            errors.append(RepairError(f"still not valid JSON after repairing ({e})"))
            continue
        if _standing(region[end:]):
            raise RepairError("several JSON values in the answer - which one is meant is unclear")
        return value, changes
    if not errors:
        raise RepairError("no JSON in the answer - nothing to repair")
    truncated = [e for e in errors if "truncated" in str(e)]
    raise (truncated or errors)[0]


def _scan_fixing(region: str, start: int, fixes: int = 0):
    """_scan, and a closing bracket that does not match the one it should close
    ('}' where a '[' is open) read both ways - a wrong bracket ('}' -> ']') or a
    missing one (']' added before the '}'). A reading counts if the value from
    the same start then is valid JSON and uses the brackets after it (none left
    over); repaired only if exactly one reading counts, or all give the same
    value - never by guessing between two different values."""
    try:
        return _scan(region, start)
    except _Mismatch as e:
        if e.expected is None or fixes >= _MAX_BRACKET_FIXES:
            raise
        p, found = e.position, region[e.position]
        readings = []
        for variant, change, shift in ((region[:p] + e.expected + region[p + 1:], f"'{found}' -> '{e.expected}'", 0),
                                       (region[:p] + e.expected + region[p:], f"'{e.expected}' added before '{found}'", 1)):
            try:
                repaired, end, changes = _scan_fixing(variant, start, fixes + 1)
                value = json.loads(repaired)
            except (RepairError, ValueError):
                continue
            if any(ch in variant[end:] for ch in "{}[]"):          # stopped early: brackets left over
                continue
            readings.append((value, repaired, end - shift, [(change, p)] + changes))
        if len({json.dumps(r[0], sort_keys=True) for r in readings}) > 1:
            raise RepairError(f"a '{found}' where a '{e.expected}' is expected - two readings give "
                              "different values, which one is meant is unclear")
        if not readings:
            raise
        _, repaired, end, changes = readings[0]
        return repaired, end, changes


class _Mismatch(RepairError):
    """A closing bracket that does not close what is open (`expected`: the one that
    would; None when nothing is open)."""
    def __init__(self, message: str, position: int, expected: Optional[str]):
        super().__init__(message)
        self.position, self.expected = position, expected


def _starts(text: str):
    """Where a JSON object or array may start: each { or [ outside brackets of
    the text around it (so "[Höhe]" in a sentence before is tried, fails as a
    bare word, and the real object after it is tried next)."""
    return [i for i, char in enumerate(text) if char in "{["]


def _scan(s: str, i: int):
    """Rewrite the value starting at s[i] into valid JSON notation.
    Returns (json text, end index, [(change, position), ...])."""
    out, stack, changes = [], [], []
    n = len(s)
    while i < n:
        c = s[i]
        if c in " \t\r\n":
            out.append(c)
            i += 1
        elif c in "{[":
            stack.append(c)
            out.append(c)
            i += 1
        elif c in "}]":
            if not stack or _CLOSES[stack[-1]] != c:
                raise _Mismatch(f"a '{c}' that closes nothing it opened - not repaired", i,
                                _CLOSES[stack[-1]] if stack else None)
            last = len(out) - 1
            while last >= 0 and out[last].isspace():
                last -= 1
            if last >= 0 and out[last] == ",":
                del out[last]
                changes.append(("trailing comma removed", i))
            stack.pop()
            out.append(c)
            i += 1
            if not stack:
                return "".join(out), i, changes
        elif c in ",:":
            out.append(c)
            i += 1
        elif s.startswith("//", i) or c == "#":
            end = s.find("\n", i)
            i = n if end < 0 else end
            changes.append(("comment removed", i - 1))
        elif s.startswith("/*", i):
            end = s.find("*/", i + 2)
            if end < 0:
                raise RepairError("a comment that is never closed - truncated? not repaired")
            changes.append(("comment removed", i))
            i = end + 2
        elif c in "\"'":
            literal, i, notes = _string(s, i, stack)
            out.append(literal)
            changes += notes
        elif c == "-" or c.isdigit():
            match = _NUMBER.match(s, i)
            if not match:
                raise RepairError(f"'{s[i:i + 20]}' is not a number - not repaired")
            out.append(match.group())
            i = match.end()
        elif c.isalpha() or c == "_":
            word = _WORD.match(s, i).group()
            after = i + len(word)
            following = s[after:].lstrip(" \t")[:1]
            if word in ("true", "false", "null"):
                out.append(word)
            elif word in _PYTHON:
                out.append(_PYTHON[word])
                changes.append((f"{word} -> {_PYTHON[word]}", i))
            elif following == ":" and stack and stack[-1] == "{":
                out.append(json.dumps(word))
                changes.append(("quotes added around a key", i))
            else:
                raise RepairError(f"'{word}' is not JSON (a word outside quotes) - not repaired")
            i = after
        else:
            raise RepairError(f"'{c}' is not JSON here - not repaired")
    raise RepairError("the answer ends inside the JSON - truncated, not repaired")


def _string(s: str, i: int, stack):
    """A string starting at s[i] (" or ') as a JSON string literal.
    Returns (literal, index after it, [(change, position), ...])."""
    quote, j, buf, notes = s[i], i + 1, [], []
    if quote == "'":
        notes.append(("single quotes -> double quotes", i))
    n = len(s)
    while j < n:
        ch = s[j]
        if ch == "\\":
            if j + 1 >= n:
                break
            nxt = s[j + 1]
            buf.append("'" if nxt == "'" else ch + nxt)      # \' is no JSON escape
            j += 2
            continue
        if ch == quote:
            after = s[j + 1:].lstrip(" \t\r\n")[:1]
            closes = after in (",", "}", "]", "") or (after == ":" and stack and stack[-1] == "{")
            if closes:
                return '"' + "".join(buf) + '"', j + 1, notes
            buf.append('\\"' if quote == '"' else "'")
            notes.append(("quote inside a text escaped", j))
            j += 1
            continue
        if ch == '"':                                        # inside a single-quoted string
            buf.append('\\"')
        elif ch == "\n":
            buf.append("\\n")
            notes.append(("line break inside a text escaped", j))
        elif ch == "\t":
            buf.append("\\t")
        elif ord(ch) < 0x20:
            buf.append(f"\\u{ord(ch):04x}")
        else:
            buf.append(ch)
        j += 1
    raise RepairError("a text that is never closed - truncated, not repaired")


def _summary(changes, line_of) -> List[str]:
    """[(change, position), ...] -> ["trailing comma removed (lines 3, 7)", ...]"""
    lines: Dict[str, List[int]] = {}
    for change, pos in changes:
        line = line_of(pos)
        if line not in lines.setdefault(change, []):
            lines[change].append(line)
    return [f"{change} (line{'s' if len(at) > 1 else ''} {', '.join(map(str, at))})"
            for change, at in lines.items()]


# ---------------------------------------------------------------- checking JSON against a schema
#
# json/validate (handlers/json_handler.py): the second stage of checking a
# model's answer - not whether it is JSON, but whether it has the fields and
# values it should. A JSON Schema (draft 2020-12), written by hand, in YAML, or
# generated (pydantic's model_json_schema()).

ON_INVALID = ("fail", "keep")


def _has_reference(value) -> bool:
    return "${" in json.dumps(value) if not isinstance(value, str) else "${" in value


def validate_problems(params: Dict[str, Any]) -> List[str]:
    """A json/validate task's schema is a valid JSON Schema, on_invalid known
    (a reference is resolved at run time and not checked here)."""
    out = []
    schema, on_invalid = params.get("schema"), params.get("on_invalid")
    if schema is not None and not _has_reference(schema):
        if not isinstance(schema, dict):
            out.append(f"schema must be a JSON Schema (an object), not {type(schema).__name__}")
        else:
            from jsonschema import Draft202012Validator
            from jsonschema.exceptions import SchemaError
            try:
                Draft202012Validator.check_schema(schema)
            except SchemaError as e:
                where = "/".join(map(str, e.absolute_path)) or "the schema"
                out.append(f"schema is not a valid JSON Schema - {where}: {e.message}")
    if on_invalid is not None and on_invalid not in ON_INVALID and not _has_reference(on_invalid):
        out.append(f"on_invalid must be {' or '.join(ON_INVALID)}, not '{on_invalid}'")
    return out


_TYPE_NAMES = {dict: "an object", list: "a list", str: "a text", bool: "true or false",
               int: "a number", float: "a number", type(None): "null"}
_SCHEMA_TYPES = {"object": "an object", "array": "a list", "string": "a text", "boolean": "true or false",
                 "integer": "a whole number", "number": "a number", "null": "null"}


def validate(data: Any, schema: Dict[str, Any]) -> List[str]:
    """What is wrong with the data under the schema - [] if nothing. One
    message per problem, with where it is (`procedere.0`), sorted by where.
    The messages are meant to be read - by a person, and by a model asked to
    correct its answer."""
    from jsonschema import Draft202012Validator
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(data), key=lambda e: [str(p) for p in e.absolute_path])
    return [f"{'.'.join(map(str, e.absolute_path)) or 'the answer'}: {_message(e)}" for e in errors]


def _message(e) -> str:
    kind, expected, value = e.validator, e.validator_value, e.instance
    if kind == "type":
        wanted = " or ".join(_SCHEMA_TYPES.get(t, t) for t in (expected if isinstance(expected, list) else [expected]))
        return f"should be {wanted}, is {_TYPE_NAMES.get(type(value), type(value).__name__)}"
    if kind in ("minItems", "maxItems"):
        bound = "at least" if kind == "minItems" else "at most"
        return f"{bound} {expected} item{'s' if expected != 1 else ''}, has {len(value)}"
    if kind in ("minLength", "maxLength"):
        bound = "at least" if kind == "minLength" else "at most"
        return f"{bound} {expected} character{'s' if expected != 1 else ''}, has {len(value)}"
    if kind in ("minProperties", "maxProperties"):
        bound = "at least" if kind == "minProperties" else "at most"
        return f"{bound} {expected} field{'s' if expected != 1 else ''}, has {len(value)}"
    if kind == "required":
        missing = [k for k in expected if isinstance(value, dict) and k not in value]
        return f"missing {', '.join(missing)}" if missing else e.message
    if kind == "enum":
        return f"should be one of {', '.join(json.dumps(v, ensure_ascii=False) for v in expected)}"
    if kind == "const":
        return f"should be {json.dumps(expected, ensure_ascii=False)}"
    message = e.message
    return message if len(message) <= 300 else message[:297] + "..."

