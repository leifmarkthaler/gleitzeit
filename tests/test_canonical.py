"""RFC 8785 (JCS) and RFC 6962 (Merkle Tree Hash) - core/canonical.py against
the standards' own examples and test vectors, and an independent JCS
implementation where it is installed."""

import hashlib
import json
import random

import pytest

from gleitzeit.core import canonical as C


# ---------------------------------------------------------------- RFC 8785

def test_the_rfc_8785_example():
    """RFC 8785 section 3.2.2's input and its canonical form."""
    raw = ('{"numbers":[333333333.33333329,1E30,4.50,2e-3,0.000000000000000000000000001],'
           '"string":"\\u20ac$\\u000F\\u000aA\'\\u0042\\u0022\\u005c\\\\\\"\\/",'
           '"literals":[null,true,false]}')
    expected = ('{"literals":[null,true,false],"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],'
                '"string":"€$\\u000f\\nA\'B\\"\\\\\\\\\\"/"}')
    assert C.jcs(json.loads(raw)).decode() == expected


def test_keys_sorted_by_utf16_code_units():
    """RFC 8785 section 3.2.3: the emoji (a surrogate pair, D83D) sorts before U+FB33."""
    value = {"\u20ac": 1, "\r": 2, "\ufb33": 3, "1": 4, "\U0001F600": 5, "\u0080": 6, "\u00f6": 7}
    keys = list(json.loads(C.jcs(value)).keys())
    assert keys == ["\r", "1", "\u0080", "\u00f6", "\u20ac", "\U0001F600", "\ufb33"]


@pytest.mark.parametrize("number, text", [
    (0, "0"), (-0.0, "0"), (1, "1"), (-1, "-1"), (4.5, "4.5"), (0.002, "0.002"),
    (1e21, "1e+21"), (1e20, "100000000000000000000"), (123e18, "123000000000000000000"),
    (1e-6, "0.000001"), (1e-7, "1e-7"), (5e-324, "5e-324"), (1.7976931348623157e308, "1.7976931348623157e+308"),
    (9007199254740992, "9007199254740992"), (0.1 + 0.2, "0.30000000000000004"), (-1.5e-9, "-1.5e-9"),
])
def test_numbers_as_ecmascript_writes_them(number, text):
    assert C.jcs(number).decode() == text


def test_what_json_cannot_carry_is_refused():
    for bad in (float("nan"), float("inf"), {1: "x"}, object(), 2 ** 60 + 1):
        with pytest.raises(C.NotCanonical):
            C.jcs(bad)


def test_null_and_absent_differ():
    assert C.jcs({"a": None}) != C.jcs({})


def test_against_an_independent_implementation():
    """trailofbits' rfc8785 package, if installed - random nested values."""
    rfc8785 = pytest.importorskip("rfc8785")
    rnd = random.Random(7)

    def value(depth=0):
        kind = rnd.choice(["s", "i", "f", "b", "n"] + (["l", "d"] if depth < 3 else []))
        if kind == "s":
            return "".join(rnd.choice("aZ€\u0000\n\"\\é😀\u2028") for _ in range(rnd.randint(0, 6)))
        if kind == "i":
            return rnd.randint(-2 ** 52, 2 ** 52)
        if kind == "f":
            return rnd.choice([rnd.uniform(-1e6, 1e6), rnd.uniform(-1, 1) * 10 ** rnd.randint(-30, 30)])
        if kind == "b":
            return rnd.choice([True, False])
        if kind == "n":
            return None
        if kind == "l":
            return [value(depth + 1) for _ in range(rnd.randint(0, 4))]
        return {"".join(rnd.choice("ab€😀\r") for _ in range(rnd.randint(1, 3))): value(depth + 1)
                for _ in range(rnd.randint(0, 4))}
    for _ in range(500):
        v = value()
        assert C.jcs(v) == rfc8785.dumps(v), v


# ---------------------------------------------------------------- RFC 6962

# Certificate Transparency's test vectors (merkle_tree_test.cc): the leaves and
# the root of the tree of the first n of them
CT_LEAVES = [b"", b"\x00", b"\x10", b"\x20\x21", b"\x30\x31", b"\x40\x41\x42\x43",
             b"\x50\x51\x52\x53\x54\x55\x56\x57",
             b"\x60\x61\x62\x63\x64\x65\x66\x67\x68\x69\x6a\x6b\x6c\x6d\x6e\x6f"]
CT_ROOTS = ["6e340b9cffb37a989ca544e6bb780a2c78901d3fb33738768511a30617afa01d",
            "fac54203e7cc696cf0dfcb42c92a1d9dbaf70ad9e621f4bd8d98662f00e3c125",
            "aeb6bcfe274b70a14fb067a5e5578264db0fa9b51af5e0ba159158f329e06e77",
            "d37ee418976dd95753c1c73862b9398fa2a2cf9b4ff0fdfe8b30cd95209614b7",
            "4e3bbb1f7b478dcfe71fb631631519a3bca12c9aefca1612bfce4c13a86264d4",
            "76e67dadbcdf1e10e1b74ddc608abd2f98dfb16fbce75277b5232a127f2087ef",
            "ddb89be403809e325750d3d263cd78929c2942b7942a34b77e122c9594a74c8c",
            "5dc9da79a70659a9ad559cb701ded9a2ab9d823aad2f4960cfe370eff4604328"]


def test_the_empty_tree():
    assert C.merkle_root([]) == hashlib.sha256(b"").digest()


@pytest.mark.parametrize("n", range(1, 9))
def test_the_certificate_transparency_vectors(n):
    assert C.merkle_root(CT_LEAVES[:n]).hex() == CT_ROOTS[n - 1]


def test_no_duplicated_odd_leaf():
    """A naive tree duplicates an odd last leaf - then [a, b, c] and [a, b, c, c]
    have one root (a second preimage); RFC 6962 does not."""
    a, b, c = b"a", b"b", b"c"
    assert C.merkle_root([a, b, c]) != C.merkle_root([a, b, c, c])


@pytest.mark.parametrize("size", [1, 2, 3, 5, 7, 8, 13])
def test_every_leaf_proves_against_the_root(size):
    leaves = [bytes([i]) * (i + 1) for i in range(size)]
    root = C.merkle_root(leaves)
    for i in range(size):
        path = C.audit_path(leaves, i)
        assert C.verify_audit_path(leaves[i], i, size, path, root)
        assert not C.verify_audit_path(leaves[i] + b"x", i, size, path, root)
