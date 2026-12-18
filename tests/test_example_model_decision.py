"""
0.5.10 (G10-08): examples/model_decision.py runs in the isolated stack against a synthetic Ollama -
two actors, the caller's allocation, and the offline check of the recorded decisions.
"""

import importlib.util
import json
from pathlib import Path

import pytest

from conftest import API_URL
from model_fakes import generate_reply
from test_model_decision_e2e import ollama  # noqa: F401 - the synthetic Ollama on localhost:11434

pytestmark = pytest.mark.api


def _example():
    path = Path(__file__).resolve().parents[1] / "examples" / "model_decision.py"
    spec = importlib.util.spec_from_file_location("example_model_decision", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_example_runs_allocates_and_verifies(ollama, capsys):
    example = _example()
    ollama.routes = {example.ACTORS[0]["prompt"]: (0, generate_reply(json.dumps({"choice": "open", "resource": "bay-1"}))),
                     example.ACTORS[1]["prompt"]: (0, generate_reply(json.dumps({"choice": "open", "resource": "bay-1"})))}
    run, results, report = example.main("ollama:qwen-synthetic:1b", api_url=API_URL, timeout=90)
    a, b = results
    assert a["status"] == "accepted" and a["proposal"] == {"choice": "open", "resource": "bay-1"}
    assert b["status"] == "rejected" and b["rejection"]["stage"] == "schema"     # B may not open
    assert example.allocate(results)[0] == "granted bay-1"
    assert report["verified"] and [d["verdict"] for d in report["decisions"]] == ["verified", "verified"]
    out = capsys.readouterr().out
    assert "offline check: verified" in out
