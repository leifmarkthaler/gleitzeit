"""The `redacted` export profile (core/redaction.py, docs/features/export.md):
`full` under rules - nothing the rules hide leaves the installation, and
nothing redacted pretends to be the original."""

import asyncio
import io
import json
import os
import zipfile

import pytest
import redis.asyncio as aioredis

from conftest import API_URL, REDIS_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core import evidence, export, provvalidate
from gleitzeit.core.redaction import Redactor, Rules
from test_e2e import finish, py
from test_export_e2e import KEY, _validate_crate

NAME, BIRTH, MRN = "Mueller", "01.02.1960", "MRN-4471"
RULES = {"fields": ["mrn", "*.address"], "remove_fields": ["notes"],
         "patterns": [{"pattern": NAME, "replace": "[NAME]"},
                      {"pattern": r"\b\d{2}\.\d{2}\.\d{4}\b", "replace": "[DATE]"},
                      {"pattern": r"MRN-\d+"}],      # also in the task's code - a field rule cannot reach that
         "withhold_files": ["*.secret"]}


# --------------------------------------------------------------------------- the rules

def test_rules_are_checked():
    for bad in ({}, {"fieldz": ["a"]}, {"fields": "a"}, {"patterns": [{"pattern": "("}]},
                {"patterns": [{"pattern": "a", "with": "b"}]}, [1]):
        with pytest.raises(ValueError):
            Rules(bad)
    assert Rules(RULES).digest == Rules(json.loads(json.dumps(RULES))).digest      # by content
    assert Rules.load("patterns: ['x']").patterns


def test_fields_by_name_and_path_patterns_and_removal():
    red = Redactor(Rules(RULES))
    value = {"mrn": MRN, "patient": {"address": "Weg 1", "name": f"Herr {NAME}"},
             "notes": "x", "items": [{"born": BIRTH}], "n": 3}
    out, changed = red.value(value)
    assert changed and out == {"mrn": "[REDACTED]", "patient": {"address": "[REDACTED]", "name": "Herr [NAME]"},
                               "items": [{"born": "[DATE]"}], "n": 3}
    assert red.value({"n": 3}) == ({"n": 3}, False)


def test_files_text_json_binary_withheld():
    red = Redactor(Rules(RULES))
    assert red.file("a.txt", f"{NAME} {BIRTH}".encode(), "s1") == (b"[NAME] [DATE]", "redacted")
    assert red.file("b.txt", b"nothing", "s2") == (b"nothing", "kept")
    out, how = red.file("c.json", json.dumps({"mrn": MRN, "k": 1}).encode(), "s3")
    assert how == "redacted" and json.loads(out) == {"mrn": "[REDACTED]", "k": 1}
    assert red.file("d.secret", b"text", "s4") == (None, "withheld")
    assert red.file("e.png", b"\x89PNG\x00\x01", "s5") == (None, "withheld")     # unreadable: not shipped
    keep = Redactor(Rules(dict(RULES, keep_binary_files=["*.png"])))
    assert keep.file("e.png", b"\x89PNG\x00\x01", "s5") == (b"\x89PNG\x00\x01", "kept")


# --------------------------------------------------------------------------- against a run

def _definition():
    return {"name": f"case-{NAME}", "tasks": [
        py("record", f"result = {{'mrn': {MRN!r}, 'summary': 'Herr {NAME}, geb. {BIRTH}', 'notes': 'n', 'k': 7}}"),
        py("plain", "result = 42"),
        py("files", "import os\n"
                    f"open(os.path.join(output_dir, 'letter.txt'), 'w').write('Dear {NAME}')\n"
                    f"open(os.path.join(output_dir, 'data.json'), 'w').write('{{\"mrn\": \"{MRN}\"}}')\n"
                    "open(os.path.join(output_dir, 'scan.bin'), 'wb').write(bytes(range(256)))\n"
                    "open(os.path.join(output_dir, 'raw.secret'), 'w').write('s')\nresult = 1"),
        py("broken", f"raise ValueError('no consent from {NAME}')", deps=["plain"]),
    ]}


def test_a_redacted_export_hides_what_the_rules_say_and_says_so(tmp_path):
    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow(_definition())).workflow_id
            await finish(c, wf)
            crate = await c.export_run(wf, format="ro-crate", profile="redacted", redaction=RULES,
                                       license="https://spdx.org/licenses/CC-BY-4.0")
            prov_n = await c.export_run(wf, format="prov-json", profile="redacted", redaction=RULES)
            refused = []
            for body in ({"profile": "redacted"}, {"profile": "redacted", "redaction": {"bogus": 1}},
                         {"profile": "full", "redaction": RULES}):
                try:
                    await c._request_bytes("POST", f"/workflows/{wf}/export", json_data=body)
                except Exception as e:
                    refused.append(e)
        r = aioredis.from_url(REDIS_URL)
        try:
            doc = await export.export_run(r, wf, "redacted", KEY, Rules(RULES))
        finally:
            await r.aclose()
        return wf, crate, json.loads(prov_n), doc, refused

    wf, crate, doc_api, doc, refused = asyncio.run(go())
    assert len(refused) == 3
    assert doc_api == doc                                     # deterministic: the same rules, the same document
    text = export.dumps(doc).decode()
    for secret in (NAME, BIRTH, MRN, '"notes"'):
        assert secret not in text, secret
    assert RULES["patterns"][1]["pattern"] not in text       # the rules by their digest only

    # the changed value: recorded and exported digest, derived from the recorded content, made by the redaction
    record = {"mrn": MRN, "summary": f"Herr {NAME}, geb. {BIRTH}", "notes": "n", "k": 7}
    recorded = evidence.value_digest(record)
    exported = [(i, a) for i, a in doc["entity"].items() if (a.get("gz:recordedDigest") == recorded)]
    assert len(exported) == 1
    eid, attrs = exported[0]
    assert attrs["gz:transformed"]["$"] == "true" and attrs["gz:exportedDigest"] != recorded
    assert json.loads(attrs["gz:valueJson"]) == {"mrn": "[REDACTED]", "summary": "Herr [NAME], geb. [DATE]", "k": 7}
    recorded_id = export._content_id("value", recorded)
    assert any(a["prov:generatedEntity"] == eid and a["prov:usedEntity"] == recorded_id
               for a in doc["wasDerivedFrom"].values())
    redaction = f"run:{wf}.redaction"
    assert any(a["prov:entity"] == eid and a["prov:activity"] == redaction for a in doc["wasGeneratedBy"].values())
    assert doc["activity"][redaction]["gz:rulesDigest"] == Rules(RULES).digest
    assert any(a["prov:generalEntity"] == recorded_id for a in doc["specializationOf"].values())  # the truth
    assert "gz:valueJson" not in doc["entity"][recorded_id]
    plain = export._content_id("value", evidence.value_digest(42))
    assert doc["entity"][plain]["gz:valueJson"] == "42"      # untouched values as in full

    # the crate: no secret in any file; the letter and the JSON redacted, the binary and the .secret withheld
    folder, result = _validate_crate(crate, tmp_path, "redacted")
    assert result["passed"], [i["message"] for i in result["issues"]]
    every = {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    for path, data in every.items():
        for secret in (NAME, BIRTH, MRN):
            assert secret.encode() not in data, (secret, path)
    names = sorted(os.path.basename(p) for p in every if p.startswith("files/"))
    assert names == ["data.json", "letter.txt"]
    assert any(data == b"Dear [NAME]" for data in every.values())
    meta = json.loads(every["ro-crate-metadata.json"])
    letter = next(e for e in meta["@graph"] if e.get("name") == "letter.txt")
    assert "Redacted for export" in letter["description"]
    doc_crate = json.loads(every["provenance.json"])
    assert sum(1 for a in doc_crate["entity"].values() if a.get("gz:withheld")) == 2

    if provvalidate.available() is None and __import__("importlib").util.find_spec("prov"):
        assert provvalidate.validate(export.dumps(doc), "prov-json")["outcome"] == "valid"
