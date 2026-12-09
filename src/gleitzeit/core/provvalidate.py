"""
Formal PROV validation (PROV-CONSTRAINTS) through an external backend - the
validator of ProvToolbox in a local container (tools/prov-validator,
docs/design/export.md section 9). Gleitzeit itself never needs Java; this
runs only when asked.

Four outcomes, never mixed up: `valid`, `invalid` (with the validator's
findings), `unavailable` (no backend - with how to get one; never a weaker
check instead) and `error` (a crash, a timeout). Validation says a document
is consistent PROV - not that it is authentic, private or reproducible.
"""

import json
import os
import shutil
import subprocess
import tempfile
from typing import Any, Dict, Optional

IMAGE = os.environ.get("GLEITZEIT_PROV_VALIDATOR_IMAGE", "gleitzeit-prov-validator")
TIMEOUT_S = float(os.environ.get("GLEITZEIT_PROV_VALIDATOR_TIMEOUT", "300"))
HOW_TO_GET_IT = ("build the validator image once (Docker, no Java on this machine): "
                 "docker build -t gleitzeit-prov-validator tools/prov-validator  "
                 "- from a Gleitzeit source checkout")
NOTE = "PROV-CONSTRAINTS: the document is consistent PROV - not proof that it is authentic, private or reproducible"


def _provn(document: bytes, fmt: str) -> bytes:
    """The validator reads PROV-N; PROV-JSON is converted (with the prov package)."""
    if fmt == "prov-n":
        return document
    from prov.model import ProvDocument
    return ProvDocument.deserialize(content=document.decode("utf-8"), format="json").serialize(format="provn").encode()


def available() -> Optional[str]:
    """None if the backend can run, else why not."""
    if shutil.which("docker") is None:
        return "docker is not installed"
    probe = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, text=True, timeout=30)
    if probe.returncode != 0:
        return f"the image {IMAGE} is not on this machine"
    return None


def validate(document: bytes, fmt: str = "prov-json") -> Dict[str, Any]:
    """Validate a PROV document (`prov-json` or `prov-n`). Returns
    {"outcome": valid | invalid | unavailable | error, ...} - the validator's
    name and version, its findings, or why it could not run."""
    missing = available()
    if missing:
        return {"outcome": "unavailable", "reason": missing, "how": HOW_TO_GET_IT}
    try:
        provn = _provn(document, fmt)
    except ImportError:
        return {"outcome": "unavailable", "reason": "converting PROV-JSON needs the prov package",
                "how": "pip install 'gleitzeit[prov]'"}
    except Exception as e:
        return {"outcome": "error", "error": f"the document could not be read: {e}"}
    with tempfile.TemporaryDirectory(prefix="gleitzeit-prov-") as folder:
        path = os.path.join(folder, "document.provn")
        with open(path, "wb") as f:
            f.write(provn)
        os.chmod(folder, 0o755)
        os.chmod(path, 0o644)
        command = ["docker", "run", "--rm", "--network", "none", "--hostname", "localhost",
                   "--read-only", "-v", f"{folder}:/data:ro", IMAGE, "/data/document.provn"]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return {"outcome": "error", "error": f"the validator did not finish within {TIMEOUT_S:.0f} s"}
    lines = [l for l in done.stdout.splitlines() if l.strip().startswith("{")]
    try:
        result = json.loads(lines[-1]) if lines else None
    except ValueError:
        result = None
    if result is None or result.get("outcome") not in ("valid", "invalid", "error"):
        return {"outcome": "error", "error": f"the validator gave no verdict (exit {done.returncode})",
                "stderr": done.stderr[-2000:]}
    expected = {"valid": 0, "invalid": 1, "error": 2}[result["outcome"]]
    if done.returncode != expected:
        return {"outcome": "error", "error": f"verdict {result['outcome']} with exit {done.returncode}"}
    result["note"] = NOTE
    return result
