"""The `redacted` export profile (core/redaction.py, docs/features/export.md):
`full` under rules - nothing the rules hide leaves the installation, and
nothing redacted pretends to be the original."""

import asyncio
import hashlib
import hmac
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


@pytest.mark.api
def test_a_redacted_export_hides_what_the_rules_say_and_says_so(tmp_path):
    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow(_definition())).workflow_id
            await finish(c, wf)
            crate = await c.export_run(wf, format="ro-crate", profile="redacted", redaction=RULES,
                                       license="https://spdx.org/licenses/CC-BY-4.0")
            prov_n = await c.export_run(wf, format="prov-json", profile="redacted", redaction=RULES, key=KEY)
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
    plain = evidence.value_digest(record)
    recorded = "hmac-sha256:" + hmac.new(KEY, plain.encode(), hashlib.sha256).hexdigest()   # keyed: not guessable
    exported = [(i, a) for i, a in doc["entity"].items() if (a.get("gz:recordedDigest") == recorded)]
    assert len(exported) == 1
    eid, attrs = exported[0]
    assert attrs["gz:transformed"]["$"] == "true" and attrs["gz:exportedDigest"] != recorded
    assert json.loads(attrs["gz:valueJson"]) == {"mrn": "[REDACTED]", "summary": "Herr [NAME], geb. [DATE]", "k": 7}
    recorded_id = export._content_id("value", recorded)
    assert any(a["prov:generatedEntity"] == eid and a["prov:usedEntity"] == recorded_id
               for a in doc["wasDerivedFrom"].values())
    redaction = f"run:{export._Names('redacted', KEY).run(wf)}.redaction"   # the run id keyed (X6)
    assert wf not in text
    assert any(a["prov:entity"] == eid and a["prov:activity"] == redaction for a in doc["wasGeneratedBy"].values())
    # keyed (adversarial audit A08): the rules can name what they hide - no plain digest to test guesses against
    assert doc["activity"][redaction]["gz:rulesDigest"] == export._Names("redacted", KEY).evidence(
        "rules", Rules(RULES).digest)
    assert Rules(RULES).digest not in text
    assert any(a["prov:generalEntity"] == recorded_id for a in doc["specializationOf"].values())  # the truth
    assert "gz:valueJson" not in doc["entity"][recorded_id]
    untouched = export._content_id("value", evidence.value_digest(42))
    assert doc["entity"][untouched]["gz:valueJson"] == "42"  # untouched values as in full, plain digest

    # no plain digest of anything the export does not show in the clear: the value, the letter, the
    # definition (its commit addresses), the inputs - a record number from a small range could be guessed
    letter_sha = "sha256:" + hashlib.sha256(f"Dear {NAME}".encode()).hexdigest()
    for exported_doc in (doc, doc_api):
        text = export.dumps(exported_doc).decode()
        assert plain.split(":")[1] not in text and letter_sha.split(":")[1] not in text
        for attrs in list(exported_doc["entity"].values()) + list(exported_doc["activity"].values()):
            for name in ("gz:commit", "gz:inputFingerprint", "gz:graphHead"):
                assert name not in attrs or attrs[name].startswith("hmac-sha256:"), (name, attrs[name])

    # the crate: no secret in any file; the letter and the JSON redacted, the binary and the .secret withheld
    folder, result = _validate_crate(crate, tmp_path, "redacted")
    assert result["passed"], [i["message"] for i in result["issues"]]
    every = {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    for path, data in every.items():
        assert letter_sha.split(":")[1].encode() not in data, path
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

    if provvalidate.available() is None or os.environ.get("GLEITZEIT_REQUIRE_PROV_VALIDATOR") == "1":
        assert provvalidate.validate(export.dumps(doc), "prov-json")["outcome"] == "valid"


@pytest.mark.api
def test_the_crate_report_keeps_the_rules_promise(tmp_path):
    """Audit 0.5.6, X1-X3 - the crate's report.json / report.md, not only
    provenance.json: a path rule means a path in the value (X2), a result too
    large to show is redacted before its preview is cut (X3), and the
    definition's address is keyed - a plain SHA-256 next to the redacted
    definition gives a redacted field away to whoever tries candidates (X1)."""
    patient = "004711"
    rules = {"fields": ["patient_id", "report.findings"]}
    code = ("result = {'patient_id': inputs['patient_id'], "
            "'report': {'findings': 'lesion at L' + str(2 + 2), 'status': 'final'}, 'pad': 'x' * 70000}")
    # (the finding computed: written in the code it would be in the definition, where no field rule reaches)
    definition = {"name": "large-case", "tasks": [
        {"name": "case", "type": "python", "params": {"code": code, "inputs": {"patient_id": patient}}}]}

    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow(definition)).workflow_id
            assert (await finish(c, wf))[0] == "completed"
            redacted = await c.export_run(wf, format="ro-crate", profile="redacted", redaction=rules, key=KEY)
            full = await c.export_run(wf, format="ro-crate", profile="full")
        return redacted, full

    redacted, full = asyncio.run(go())

    def files(data):
        z = zipfile.ZipFile(io.BytesIO(data))
        return {n: z.read(n).decode() for n in z.namelist() if n.endswith((".json", ".md"))}
    plain_address = json.loads(files(full)["report.json"])["definition"]["address"]
    assert plain_address.startswith("sha256:")
    for name, text in files(redacted).items():
        assert patient not in text, (name, "the patient id")                        # X3: not in a preview
        assert "lesion at L4" not in text, (name, "report.findings")                  # X2: a path in the value
        assert plain_address.split(":")[1] not in text, (name, "the definition's plain address")   # X1
    report = json.loads(files(redacted)["report.json"])
    assert report["definition"]["address"].startswith("hmac-sha256:")
    assert "[REDACTED]" in report["result"]["preview"] and report["result"]["size"] > 64 * 1024
    assert report["definition"]["as_submitted"]["tasks"][0]["params"]["inputs"]["patient_id"] == "[REDACTED]"


def test_field_rules_are_hard_to_miss():
    """X4: field rules were case-sensitive, did not reach JSON written as text
    (a model's answer), JSON Lines or CSV files; numbers bypassed patterns."""
    from gleitzeit.core.redaction import Redactor
    red = Redactor(Rules({"fields": ["patient_id"], "remove_fields": ["notes"], "patterns": [r"\b\d{10}\b"]}))
    out, changed = red.value({"Patient_ID": 7, "PATIENT_ID": 8, "phone": 1234567890, "flag": True,
                              "response": '{"patient_id": "P-1", "Notes": "x", "ok": 1}', "plain": "{not json"})
    assert changed and out["Patient_ID"] == out["PATIENT_ID"] == "[REDACTED]"
    assert out["phone"] == "[REDACTED]" and out["flag"] is True and out["plain"] == "{not json"
    assert json.loads(out["response"]) == {"patient_id": "[REDACTED]", "ok": 1}
    jsonl, how = red.file("rows.jsonl", b'{"Patient_ID": 1, "a": 2}\n{"a": 3}\n', "sha256:1")
    assert how == "redacted" and [json.loads(l) for l in jsonl.decode().splitlines()] == [
        {"Patient_ID": "[REDACTED]", "a": 2}, {"a": 3}]
    csv_out, how = red.file("t.csv", b"patient_id,notes,score\nP-1,private,3\n", "sha256:2")
    assert how == "redacted" and csv_out.decode() == "patient_id,score\n[REDACTED],3\n"
    same, how = red.file("u.csv", b"a,b\n1,2\n", "sha256:3")
    assert how == "kept" and same == b"a,b\n1,2\n"


def test_a_run_id_inside_other_text_is_replaced_too():
    """A06 (adversarial audit): scrub() took `_` and `-` for parts of a word -
    an id embedded as `patient-4711-ct_scan.png` (a file a task named after
    ${workflow.id}) or `...-ct-v2` stayed in the clear. Whole ids between any
    non-alphanumeric characters are replaced; inside a word they are not."""
    from gleitzeit.core.export import _Names
    names = _Names("metadata", b"k" * 32)
    names.know_runs(["patient-4711-ct"])
    p = names.run("patient-4711-ct")
    out = names.scrub({"patient-4711-ct_scan.png": "see patient-4711-ct-v2, (patient-4711-ct).",
                       "x": ["id=patient-4711-ct;", "xpatient-4711-ctx", "patient-4711-ct"]})
    assert out == {f"{p}_scan.png": f"see {p}-v2, ({p}).",
                   "x": [f"id={p};", "xpatient-4711-ctx", p]}
    assert _Names("full", b"k" * 32).scrub({"a": "patient-4711-ct"}) == {"a": "patient-4711-ct"}
