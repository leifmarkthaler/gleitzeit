"""Formal PROV validation (core/provvalidate.py, docs/features/export.md):
Gleitzeit's exports checked against PROV-CONSTRAINTS by ProvToolbox's
validator in the local container (tools/prov-validator). The e2e tests skip
when the image is not built:

    docker build -t gleitzeit-prov-validator tools/prov-validator

In CI (and the release check) GLEITZEIT_REQUIRE_PROV_VALIDATOR=1 makes a
missing validator a failure, not a skip - the formal check must have run.
"""

import os

import asyncio

import pytest

from conftest import API_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core import export, provvalidate
from test_e2e import finish, py
from test_export_e2e import _export, _run, definition

VALID = b"""document
  prefix ex <http://example.org/>
  entity(ex:input)
  activity(ex:run, 2026-12-09T10:00:00, 2026-12-09T10:05:00)
  used(ex:run, ex:input, -)
  entity(ex:output)
  wasGeneratedBy(ex:output, ex:run, -)
endDocument
"""
# an entity that is also an activity - an impossibility constraint
INVALID = b"""document
  prefix ex <http://example.org/>
  entity(ex:thing)
  activity(ex:thing)
endDocument
"""

REQUIRED = os.environ.get("GLEITZEIT_REQUIRE_PROV_VALIDATOR") == "1"
needs_validator = pytest.mark.skipif(provvalidate.available() is not None and not REQUIRED,
                                     reason="the prov validator image is not built")


def test_the_validator_is_there_when_required():
    if not REQUIRED:
        pytest.skip("GLEITZEIT_REQUIRE_PROV_VALIDATOR is not set")
    assert provvalidate.available() is None, provvalidate.available()


def test_without_the_image_it_says_unavailable_never_valid(monkeypatch):
    monkeypatch.setattr(provvalidate, "IMAGE", "gleitzeit-no-such-image-0")
    result = provvalidate.validate(VALID, "prov-n")
    assert result["outcome"] == "unavailable" and "docker build" in result["how"]


@needs_validator
def test_the_validator_tells_valid_from_invalid():
    assert provvalidate.validate(VALID, "prov-n")["outcome"] == "valid"
    bad = provvalidate.validate(INVALID, "prov-n")
    assert bad["outcome"] == "invalid" and bad["type_overlaps"] == 1 and bad["problems"]
    assert provvalidate.validate(b"document\n  entity(\nendDocument\n", "prov-n")["outcome"] == "error"


@needs_validator
@pytest.mark.api
def test_runs_replays_retries_and_maps_export_as_valid_prov():
    pytest.importorskip("prov")

    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = await _run(c)
            changed = definition()
            changed["tasks"][1]["params"]["code"] = "result = 'changed'"
            replay = (await c.replay_workflow(wf, workflow=changed))["workflow_id"]
            assert (await finish(c, replay))[0] == "completed"
            shaped = {"name": "shapes", "tasks": [
                py("items", "result = [1, 2, 3]"),
                {"name": "sq", "type": "python", "depends_on": ["items"], "map": "${items}", "max_items": 5,
                 "params": {"code": "result = inputs['x'] ** 2", "inputs": {"x": "${item}"}}},
                py("flaky", "import os, pathlib\np = pathlib.Path(output_dir).parent / '.tries'\n"
                            "n = int(p.read_text()) if p.exists() else 0\np.write_text(str(n + 1))\n"
                            "assert n >= 1\nresult = n", retry={"max_attempts": 3, "backoff_seconds": 0})]}
            other = (await c.submit_workflow(shaped)).workflow_id
            await finish(c, other)
        return [await _export(w, p) for w in (wf, replay, other) for p in ("metadata", "full")]

    for doc in asyncio.run(go()):
        result = provvalidate.validate(export.dumps(doc), "prov-json")
        assert result["outcome"] == "valid", result
