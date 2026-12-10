"""
Canonical bytes and Merkle roots for the evidence seal (docs/decisions/evidence.md
once built; the design: docs/design/evidence.md).

- `jcs(value)`: RFC 8785, the JSON Canonicalization Scheme - object keys sorted
  by their UTF-16 code units, strings with the minimal JSON escapes and UTF-8
  otherwise (no Unicode normalisation), numbers as ECMAScript serialises an
  IEEE-754 double. The same value gives the same bytes in any language with a
  JCS implementation.
- `merkle_root(leaves)`: RFC 6962's Merkle Tree Hash (Certificate
  Transparency): leaf sha256(0x00 || data), node sha256(0x01 || left || right),
  split at the largest power of two below n, the empty tree sha256(b"").

No dependencies: a seal must verify with nothing but the standard library.
"""

import hashlib
import math
from decimal import Decimal
from typing import Any, List, Sequence

CANONICALIZATION = "jcs-rfc8785"
HASH = "sha256"
MERKLE = "rfc6962-mth"

_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


class NotCanonical(ValueError):
    """A value JSON (and so JCS) cannot carry: NaN, an infinity, a non-string key, an unknown type."""


def _string(s: str) -> str:
    out = ['"']
    for ch in s:
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif ord(ch) < 0x20:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _number(x) -> str:
    """ECMAScript Number.prototype.toString of the IEEE-754 double (RFC 8785 3.2.2.3)."""
    if isinstance(x, bool):
        raise NotCanonical("a boolean is not a number")
    try:
        f = float(x)
    except OverflowError:                              # an int beyond any double (audit 0.5.6, V6)
        raise NotCanonical(f"integer of {len(str(x))} digits has no IEEE-754 double - give it as a string")
    if isinstance(x, int) and float(int(f)) != x:
        raise NotCanonical(f"integer {x} has no exact IEEE-754 double - give it as a string")
    if math.isnan(f) or math.isinf(f):
        raise NotCanonical(f"{x} is not a JSON number")
    if f == 0:
        return "0"                                         # also -0
    sign = "-" if f < 0 else ""
    # the shortest digits that round-trip (Python's repr is the same shortest form)
    d = Decimal(repr(abs(f)))
    digits = "".join(str(t) for t in d.as_tuple().digits).rstrip("0") or "0"
    # n: the position of the decimal point relative to the digits (ES: s * 10^(n-k))
    k = len(digits)
    n = d.adjusted() + 1
    if k <= n <= 21:
        return sign + digits + "0" * (n - k)
    if 0 < n <= 21:
        return sign + digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return sign + "0." + "0" * (-n) + digits
    exp = n - 1
    mantissa = digits[0] + ("." + digits[1:] if k > 1 else "")
    return f"{sign}{mantissa}e{'+' if exp >= 0 else '-'}{abs(exp)}"


def _utf16_key(s: str):
    return s.encode("utf-16-be")


def _serialise(v: Any, out: List[str]) -> None:
    if v is None:
        out.append("null")
    elif v is True:
        out.append("true")
    elif v is False:
        out.append("false")
    elif isinstance(v, str):
        out.append(_string(v))
    elif isinstance(v, (int, float)):
        out.append(_number(v))
    elif isinstance(v, dict):
        if any(not isinstance(k, str) for k in v):
            raise NotCanonical("object keys must be strings")
        out.append("{")
        for i, key in enumerate(sorted(v, key=_utf16_key)):
            if i:
                out.append(",")
            out.append(_string(key))
            out.append(":")
            _serialise(v[key], out)
        out.append("}")
    elif isinstance(v, (list, tuple)):
        out.append("[")
        for i, item in enumerate(v):
            if i:
                out.append(",")
            _serialise(item, out)
        out.append("]")
    else:
        raise NotCanonical(f"{type(v).__name__} is not a JSON value")


def jcs(value: Any) -> bytes:
    """RFC 8785 canonical JSON, UTF-8."""
    out: List[str] = []
    _serialise(value, out)
    try:
        return "".join(out).encode("utf-8")
    except UnicodeEncodeError as e:                    # a lone surrogate: no UTF-8 for it (V6)
        raise NotCanonical(f"text that is not valid Unicode: {e.reason}")


def sha256_hex(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def leaf_hash(data: bytes) -> bytes:
    return hashlib.sha256(b"\x00" + data).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


def _mth(leaves: Sequence[bytes]) -> bytes:
    n = len(leaves)
    if n == 0:
        return hashlib.sha256(b"").digest()
    if n == 1:
        return leaf_hash(leaves[0])
    k = 1 << ((n - 1).bit_length() - 1)                   # the largest power of two below n
    return node_hash(_mth(leaves[:k]), _mth(leaves[k:]))


def merkle_root(leaves: Sequence[bytes]) -> bytes:
    """RFC 6962 Merkle Tree Hash of the leaf data, in order."""
    return _mth(list(leaves))


def audit_path(leaves: Sequence[bytes], index: int) -> List[bytes]:
    """RFC 6962 audit path of leaf `index` - proves one leaf against the root
    without the others (the export's per-task proofs)."""
    def path(m: int, d: Sequence[bytes]) -> List[bytes]:
        n = len(d)
        if n <= 1:
            return []
        k = 1 << ((n - 1).bit_length() - 1)
        if m < k:
            return path(m, d[:k]) + [_mth(d[k:])]
        return path(m - k, d[k:]) + [_mth(d[:k])]
    if not 0 <= index < len(leaves):
        raise IndexError(index)
    return path(index, list(leaves))


def verify_audit_path(leaf: bytes, index: int, size: int, path: Sequence[bytes], root: bytes) -> bool:
    """RFC 9162 2.1.3.2 - the leaf at `index` of a tree of `size` leaves is in `root`."""
    if not 0 <= index < size:
        return False
    fn, sn, r = index, size - 1, leaf_hash(leaf)
    for p in path:
        if sn == 0:
            return False
        if fn & 1 or fn == sn:
            r = node_hash(p, r)
            if not fn & 1:
                while fn and not fn & 1:
                    fn >>= 1
                    sn >>= 1
        else:
            r = node_hash(r, p)
        fn >>= 1
        sn >>= 1
    return sn == 0 and r == root
