"""
One model selector and the request a structured decision sends (gz.model_decision, 0.5.10).

Selectors:
- ``ollama:<model>``                - the worker's Ollama; <model> as Ollama names it (tags allowed)
- ``openai:<endpoint>/<model>``     - an OpenAI-compatible endpoint configured on the worker
  (handlers.openai.config.endpoints) by its alias; split at the first slash, so <model> keeps any
  further slashes and tags. The hosted identity includes the alias.

No URL, no implicit default endpoint, no provider substitution, no model-list call. The alias is
resolved on the worker by the handler, which fails an unknown one before any request.

prepare() is what the `json/model_request` task runs (at run time, so a schema given as a task's
result is the item's actual schema): it checks the options for the provider, translates the schema
for the provider's structured-output constraint, and returns the original and the wire schema and
the settings to send. Anything it cannot send faithfully fails here - before inference.
"""

import copy
import json
import re
from typing import Any, Dict, List, Optional, Tuple

PROVIDERS = ("ollama", "openai")
_ALIAS = re.compile(r"^[A-Za-z0-9_.\-]{1,100}$")

# per-invocation options each provider accepts (sent as given; never inferred to be honoured)
OPTIONS = {
    "ollama": ("temperature", "seed", "num_predict", "top_p", "top_k", "num_ctx", "repeat_penalty",
               "min_p", "stop"),
    # exactly what handlers/openai_compatible.py passes on - nothing accepted is dropped silently
    "openai": ("temperature", "seed", "max_tokens", "top_p", "stop"),
}
# the same setting under the other provider's name: a conflict, not a translation
_OTHER_NAME = {"num_predict": "max_tokens", "max_tokens": "num_predict"}

# provider constraints: sent (default) or, only by an explicit recorded choice, omitted
CONSTRAINTS = ("require", "omit")

# JSON Schema keywords a structured-output constraint can express faithfully
_SUPPORTED = {"type", "properties", "required", "additionalProperties", "enum", "const", "items",
              "description", "title", "minimum", "maximum", "minLength", "maxLength", "minItems",
              "maxItems", "pattern", "$schema", "default", "examples", "anyOf"}
# keywords that change validation conditionally - never silently dropped
_CONDITIONAL = {"if", "then", "else", "dependentSchemas", "dependentRequired", "dependencies", "not",
                "oneOf", "allOf", "patternProperties", "unevaluatedProperties", "propertyNames",
                "contains", "$ref", "$defs", "definitions"}


class RequestError(ValueError):
    """A decision request that cannot be sent faithfully - raised before any inference."""


# --------------------------------------------------------------------------- selector

def parse_selector(selector: Any) -> Dict[str, Optional[str]]:
    """{provider, endpoint, model, identity}; RequestError for anything else."""
    if not isinstance(selector, str) or not selector:
        raise RequestError("model: a selector 'ollama:<model>' or 'openai:<endpoint>/<model>' is needed")
    if selector != selector.strip() or any(c.isspace() for c in selector):
        raise RequestError(f"model {selector!r}: no spaces in a selector")
    if "://" in selector:
        raise RequestError(f"model {selector!r}: an endpoint is named by its configured alias, not a URL")
    provider, sep, rest = selector.partition(":")
    if not sep or provider not in PROVIDERS:
        raise RequestError(f"model {selector!r}: start with 'ollama:' or 'openai:' - the provider is never guessed")
    if provider == "ollama":
        if not rest:
            raise RequestError(f"model {selector!r}: the model name is missing")
        return {"provider": "ollama", "endpoint": None, "model": rest, "identity": selector}
    endpoint, slash, model = rest.partition("/")
    if not slash or not endpoint or not model:
        raise RequestError(f"model {selector!r}: 'openai:<endpoint>/<model>' - endpoint alias and model are both needed")
    if not _ALIAS.match(endpoint):
        raise RequestError(f"model {selector!r}: the endpoint alias {endpoint!r} is not a configured name")
    return {"provider": "openai", "endpoint": endpoint, "model": model, "identity": selector}


# --------------------------------------------------------------------------- options

def check_options(provider: str, options: Any) -> Dict[str, Any]:
    """The options to send, checked for the provider; RequestError on an unknown or conflicting one."""
    if options is None:
        return {}
    if not isinstance(options, dict):
        raise RequestError(f"options must be a mapping, not {type(options).__name__}")
    known = OPTIONS[provider]
    for key in options:
        if key in _OTHER_NAME and key not in known:
            raise RequestError(f"option {key!r} is not a {provider} setting (it is called "
                               f"{_OTHER_NAME[key]!r} there) - nothing is translated")
        if key not in known:
            raise RequestError(f"option {key!r} is not supported for {provider} (supported: {', '.join(known)})")
    return dict(options)


# --------------------------------------------------------------------------- schema

def _translate(node: Any, path: str, notes: List[str]) -> Any:
    if not isinstance(node, dict):
        return node
    bad = sorted(set(node) & _CONDITIONAL)
    if bad:
        raise RequestError(f"schema {path or '(root)'}: {', '.join(bad)} cannot be sent as a provider "
                           f"constraint faithfully")
    unknown = sorted(set(node) - _SUPPORTED)
    if unknown:
        raise RequestError(f"schema {path or '(root)'}: unsupported keyword(s) {', '.join(unknown)}")
    out = dict(node)
    if "enum" in out and "type" not in out:
        values = out["enum"]
        if isinstance(values, list) and values and all(isinstance(v, str) for v in values):
            out["type"] = "string"                  # implied by a homogeneous string enum - lossless
            notes.append(f"{path or '(root)'}: type string added (implied by its enum)")
    if isinstance(out.get("properties"), dict):
        out["properties"] = {k: _translate(v, f"{path}.{k}" if path else k, notes)
                             for k, v in out["properties"].items()}
    if isinstance(out.get("items"), dict):
        out["items"] = _translate(out["items"], f"{path}[]", notes)
    if isinstance(out.get("anyOf"), list):
        out["anyOf"] = [_translate(v, f"{path}|{i}", notes) for i, v in enumerate(out["anyOf"])]
    return out


def wire_schema(schema: Any) -> Tuple[Dict[str, Any], List[str]]:
    """(the schema to send, the lossless translations made); RequestError if it cannot be sent."""
    if not isinstance(schema, dict):
        raise RequestError(f"schema must be a JSON Schema object, not {type(schema).__name__}")
    if schema.get("type") != "object":
        raise RequestError("schema: a decision is one JSON object - the root needs type object")
    notes: List[str] = []
    return _translate(copy.deepcopy(schema), "", notes), notes


def schema_name(schema: Dict[str, Any]) -> str:
    """A stable name for the hosted json_schema constraint."""
    title = schema.get("title")
    if isinstance(title, str) and re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", title):
        return title
    return "decision"


# --------------------------------------------------------------------------- request

def prepare(selector: str, schema: Any, options: Any = None, constraints: str = "require") -> Dict[str, Any]:
    """The request a decision sends: provider settings and constraint, and the record of both."""
    target = parse_selector(selector)
    provider = target["provider"]
    sent_options = check_options(str(provider), options)
    if constraints not in CONSTRAINTS:
        raise RequestError(f"constraints must be one of {', '.join(CONSTRAINTS)}")
    wire, notes = wire_schema(schema)
    out: Dict[str, Any] = {"target": target, "options": sent_options, "constraints": constraints,
                           "schema": schema, "wire_schema": wire if constraints == "require" else None,
                           "translations": notes, "format": None, "response_format": None}
    if constraints == "require":
        if provider == "ollama":
            out["format"] = wire
        else:
            out["response_format"] = {"type": "json_schema",
                                      "json_schema": {"name": schema_name(schema), "schema": wire, "strict": True}}
    return out


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
