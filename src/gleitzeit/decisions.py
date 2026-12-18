"""
Structured decisions (gz.model_decision): checks before a request, and the offline check after.

Before - nothing is submitted, nothing is resolved, no network:

    from gleitzeit import decisions
    decisions.parse_selector("openai:lab/some-model")
        # {"provider": "openai", "endpoint": "lab", "model": "some-model", "identity": "openai:lab/some-model"}
    decisions.preflight("ollama:qwen3:4b", schema, {"temperature": 0, "think": False})
        # the request a decision would send: the settings as sent (an unset one omitted, and
        # listed so), `think`, the schema as given and as sent with each translation, the
        # provider's structured-output constraint
    decisions.RequestRefused          # what both raise for anything that cannot be sent faithfully

preflight runs the same checks as the decision's own request step and returns what that step
records. It takes the selector string. An endpoint alias is only checked for its form: the worker
that runs the call resolves it from its configuration and refuses an unknown one before any
request (a worker refusal - see `failure` in the check's report). No model list is asked for.

After - no model is called:

    report = await decisions.check(manifest)          # a run's manifest (archive / export)
    report = await decisions.check_run(redis, run_id) # a live run's records

Each decision: verdict "verified" | "inconsistent" | "incomplete" | "missing" | "reused", its
status (accepted / rejected), its contract, the problems found and - for a decision that was not
made - why (`failure`). See core/decision_check.py for what is recomputed and what the check cannot
establish.
"""

from typing import Any, Dict, Optional

from .core.decision_check import check, check_run
from .core.model_request import RequestError as RequestRefused

__all__ = ["check", "check_run", "parse_selector", "preflight", "RequestRefused"]


def parse_selector(selector: str) -> Dict[str, Optional[str]]:
    """{provider, endpoint, model, identity} of "ollama:<model>" or "openai:<endpoint>/<model>";
    RequestRefused for anything else."""
    from .core import model_request
    return model_request.parse_selector(selector)


def preflight(selector: str, schema: Any, options: Optional[Dict[str, Any]] = None,
              constraints: str = "require") -> Dict[str, Any]:
    """The request a decision with these inputs would send, checked for its provider; RequestRefused
    for a selector, setting, constraint choice or schema that cannot be sent faithfully. `schema`: a
    JSON Schema object or a pydantic model class."""
    from .core import model_request
    if not isinstance(selector, str):
        raise RequestRefused(f"preflight takes a selector string such as 'ollama:<model>' or "
                             f"'openai:<endpoint>/<model>', not {type(selector).__name__}")
    if isinstance(schema, type) and hasattr(schema, "model_json_schema"):
        schema = schema.model_json_schema()
    return model_request.prepare(selector, schema, options, constraints)
