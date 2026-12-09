"""Content-addressed objects: a value's address is the sha256 of its canonical JSON.

Canonical JSON: sorted keys, no whitespace, UTF-8 (non-ASCII kept as is).
The same value always has the same address, on every machine - the run graph's
definitions, nodes and commits are stored and verified by it
(docs/decisions/control-flow.md, "Organisation"). Fixed once: changing it would
change every address.
"""

import hashlib
import json
from typing import Any

PREFIX = "sha256:"


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def address(value: Any) -> str:
    """'sha256:<hex>' of a JSON value."""
    return PREFIX + hashlib.sha256(canonical(value)).hexdigest()


def verify(addr: str, data: bytes) -> bool:
    """Whether stored canonical JSON `data` has the address `addr`."""
    return addr == PREFIX + hashlib.sha256(data).hexdigest()
