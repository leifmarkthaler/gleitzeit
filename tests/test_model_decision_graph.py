"""
0.5.10, stage D (G10-01, G10-08): gz.model_decision composes ordinary tasks in the caller's graph.

No services: the generated definition is inspected, and the decision task's assembly is run
through the JSON handler directly. One call = request, model, read, check, decision - no nested
workflow, no synchronous wait; in a map body the decision task's whole result is the body's
result, and names stay distinct across maps.
"""

import asyncio

import pytest

import gleitzeit as gz
from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers.json_handler import JsonHandler

CHOICE = {"type": "object", "required": ["choice"], "additionalProperties": False,
          "properties": {"choice": {"enum": ["open", "defer", "stop"]}}}


def tasks_of(wf, *args):
    return {t["name"]: t for t in wf.to_dict(*args)["tasks"]}


def test_one_call_is_five_ordinary_tasks_in_the_callers_graph():
    @gz.workflow
    def standalone():
        gz.model_decision("ollama:qwen3:4b", "Choose one.", CHOICE, options={"temperature": 0, "seed": 1})

    t = tasks_of(standalone)
    assert list(t) == ["decision_request", "decision_model", "decision_read", "decision_check", "decision"]
    assert t["decision_model"]["type"] == "ollama" and t["decision_model"]["method"] == "ollama/generate"
    assert t["decision_model"]["params"]["format"] == "${decision_request.format}"
    assert t["decision_check"]["method"] == "json/validate" and t["decision_check"]["params"]["on_invalid"] == "keep"
    assert t["decision"]["method"] == "json/decision"
    assert set(t["decision"]["depends_on"]) == {"decision_request", "decision_model", "decision_read", "decision_check"}
    assert not any(x["type"] in ("workflow", "subworkflow") for x in t.values())     # no nested workflow


def test_hosted_selector_names_the_endpoint_alias_and_the_model_with_slashes():
    @gz.workflow
    def hosted():
        gz.model_decision("openai:lab/vendor/model-x:2", "Choose.", CHOICE, options={"max_tokens": 128})

    model = tasks_of(hosted)["decision_model"]
    assert model["type"] == "openai" and model["method"] == "openai/chat"
    assert model["params"]["endpoint"] == "lab" and model["params"]["model"] == "vendor/model-x:2"
    assert model["params"]["response_format"] == "${decision_request.response_format}"


@pytest.mark.parametrize("bad", [dict(model="qwen3"), dict(model="openai:https://x/v1/m"),
                                 dict(model="ollama:q", options={"max_tokens": 1}),
                                 dict(model="ollama:q", reader="lenient"),
                                 dict(model="ollama:q", schema={"type": "array"}),
                                 dict(model="ollama:q", schema="not a schema")])
def test_invalid_calls_fail_at_definition_before_anything_runs(bad):
    args = {"model": "ollama:q", "schema": CHOICE, **bad}

    @gz.workflow
    def wf():
        gz.model_decision(args["model"], "x", args["schema"], options=args.get("options"),
                          reader=args.get("reader", "strict-v1"))

    with pytest.raises(gz.DefinitionError):
        wf.to_dict()


def test_in_a_map_the_decision_is_the_body_result_and_names_stay_distinct_across_maps():
    @gz.workflow
    def moment(items):
        first = gz.map(lambda it: gz.model_decision("ollama:qwen3:4b", it.prompt, it.schema,
                                                     options=it.options), items, name="round_one")
        second = gz.map(lambda it: gz.model_decision("openai:lab/vendor/m", it.prompt, it.schema), items,
                        name="round_two")
        gz.python("result = len(inputs)", name="consumer", depends_on=[first, second])

    definition = moment.to_dict([{"prompt": "a", "schema": CHOICE, "options": {"temperature": 0}}])
    names = [t["name"] for t in definition["tasks"]]
    assert len(names) == len(set(names))
    assert "round_one" in names and "round_two" in names and "consumer" in names


def test_an_existing_tool_agent_is_unchanged():
    @gz.task
    def lookup(name: str) -> str:
        return name

    @gz.workflow
    def agent_wf():
        gz.agent(lambda q: gz.ollama(q, "qwen3:4b", tools=[lookup]), [lookup], question="hi", max_rounds=2)

    assert "model_decision" not in str(agent_wf.to_dict())


# --------------------------------------------------------------------------- the decision task itself

def _decide(read, validation, answer=None, reader="strict-v1"):
    request = {"target": {"provider": "ollama", "endpoint": None, "model": "q", "identity": "ollama:q"},
               "options": {"temperature": 0}, "constraints": "require", "schema": CHOICE,
               "wire_schema": CHOICE, "translations": []}
    answer = answer or {"response": '{"choice": "stop"}', "completion": {"finish_reason": "stop"}}
    task = Task(id="decision", workflow_id="wf-1", name="decision", protocol="json/v1", method="json/decision",
                params={"request": request, "answer": answer, "read": read, "validation": validation,
                        "prompt": "Choose.", "reader": reader})
    return asyncio.run(JsonHandler().execute(task))


def _reading(accepted, value=None, reason=None, syntax_ok=None):
    primary = {"accepted": accepted, "value": value, "reason": reason}
    if syntax_ok:
        primary["syntax_ok"] = True
    return {"primary": "strict-v1", "accepted": accepted, "value": value, "reason": reason,
            "readings": {"strict-v1": primary, "compat-v0": {"accepted": True, "value": {"choice": "stop"}}},
            "agree": accepted}


def test_an_accepted_decision_carries_the_proposal_and_its_evidence():
    r = _decide(_reading(True, {"choice": "stop"}), {"valid": True, "errors": []})
    out = r.result
    assert r.status == TaskStatus.COMPLETED and out["status"] == "accepted"
    assert out["proposal"] == {"choice": "stop"} and out["rejection"] is None
    assert out["decision_id"] == "wf-1/decision" and out["validation"] == {"reached": True, "valid": True, "errors": []}
    assert len(out["hashes"]["answer_sha256"]) == 64 and len(out["hashes"]["prompt_sha256"]) == 64


@pytest.mark.parametrize("read,validation,stage", [
    (_reading(False, reason="not JSON: x"), {"valid": False, "errors": ["not an object"]}, "syntax"),
    (_reading(False, reason="length stop", syntax_ok=True), {"valid": False, "errors": []}, "completion"),
    (_reading(True, {"choice": "jump"}), {"valid": False, "errors": ["choice: not one of"]}, "schema"),
])
def test_a_rejected_decision_has_no_proposal_and_says_where_it_was_rejected(read, validation, stage):
    out = _decide(read, validation).result
    assert out["status"] == "rejected" and out["proposal"] is None
    assert out["rejection"]["stage"] == stage
    if stage != "schema":
        assert out["validation"]["reached"] is False and out["validation"]["valid"] is None
    assert out["readings"]["compat-v0"]["accepted"] is True          # recorded, did not rescue
