"""Recheck the original v0.5.9 manifests with the exact unmodified candidate reader."""
import hashlib
import json
import os
from pathlib import Path
import pytest

if not os.environ.get("TEST_STACK_ID") or not os.environ.get("REDIS_URL"):
    raise RuntimeError("Run via scripts/test_stack.sh")
from gleitzeit.core import evidence


@pytest.mark.parametrize("filename", ["old-id.json", "old-blob.json"])
@pytest.mark.redis
async def test_real_archived_manifest(filename):
    data = Path(__file__).with_name(filename).read_bytes()
    check = await evidence.verify(json.loads(data))
    print("read", filename, hashlib.sha256(data).hexdigest(), "chain", check["chain_verified"],
          "verified", check["verified"], "changed", check.get("changed"),
          "problems", check.get("problems"))
    assert check["chain_verified"]
    assert check["verified"], "unchanged v0.5.9 manifest no longer verifies"
