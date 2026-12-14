"""
M9-21: the RO-Crate validation helper of the export tests fails on a non-zero
validator exit and shows the validator's diagnostics (it used to ignore the
exit status and then fail reading a report that was never written); in the
test stack it validates offline, from the image's cache.
"""

import io
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from test_export_e2e import _validate_crate


def _crate():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("ro-crate-metadata.json", "{}")
    return buf.getvalue()


@pytest.fixture
def tool(monkeypatch):
    if not (Path(sys.executable).parent / "rocrate-validator").exists():
        pytest.fail("roc-validator is not installed (a test dependency)")
    calls = []

    def fake_run(command, **kw):
        calls.append(command)
        return subprocess.CompletedProcess(command, 2, stdout="",
                                           stderr="cannot resolve https://w3id.org/ro/terms/workflow-run/context")
    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_a_failing_validator_fails_the_test_with_its_diagnostics(tool, tmp_path):
    with pytest.raises(pytest.fail.Exception) as failed:
        _validate_crate(_crate(), tmp_path, "metadata")
    text = str(failed.value)
    assert "exited 2" in text
    assert "cannot resolve https://w3id.org/ro/terms/workflow-run/context" in text


def test_in_the_stack_it_validates_offline_from_the_cache(tool, tmp_path, monkeypatch):
    monkeypatch.setenv("GLEITZEIT_ROCRATE_CACHE", "/opt/rocrate-cache/http")
    with pytest.raises(pytest.fail.Exception):
        _validate_crate(_crate(), tmp_path, "metadata")
    command = tool[0]
    assert "--offline" in command
    assert command[command.index("--cache-path") + 1] == "/opt/rocrate-cache/http"


def test_the_stack_image_has_the_cache():
    import os
    cache = os.environ.get("GLEITZEIT_ROCRATE_CACHE")
    if not os.environ.get("TEST_STACK_ID"):
        pytest.skip("only in the test stack")
    assert cache and Path(cache + ".sqlite").is_file()
