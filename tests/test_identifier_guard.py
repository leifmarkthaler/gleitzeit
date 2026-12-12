"""Guard against a defect class (identifier review G1-G4): in Python's `re`, `$`
also matches before a final newline, so `PATTERN.match("name\\n")` accepts a
trailing newline for a pattern written `^...$`. `fullmatch` does not.

Parses src/ with `ast`: fails on `.match(...)` applied to a name bound to
`re.compile("...$")` (module or class level, also `self.X` / `module.X` by
attribute name), and on `re.match("...$", ...)` with a literal pattern - except
on an argument that is a `.strip()` call (the newline is gone already)."""

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "gleitzeit"


def _dollar_pattern(node) -> bool:
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and node.value.endswith("$") and not node.value.endswith("\\$"))


def _is_re_call(node, name) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == name
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "re")


def _stripped(arg) -> bool:
    return (isinstance(arg, ast.Call) and isinstance(arg.func, ast.Attribute)
            and arg.func.attr in ("strip", "rstrip"))


def _compile_call(node) -> bool:
    """re.compile("...$") - also __import__("re").compile(...)."""
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "compile"
            and bool(node.args) and _dollar_pattern(node.args[0]))


def compiled_names(tree) -> set:
    """Names (and attribute names) bound to a `$`-anchored compiled pattern."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _compile_call(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
                elif isinstance(target, ast.Attribute):
                    names.add(target.attr)
    return names


def findings(source: str, filename: str = "<src>", known: frozenset = frozenset()):
    """Lines applying .match() to a `$`-anchored pattern. `known`: such names
    compiled in other modules (`signals.NAME.match(...)`)."""
    tree = ast.parse(source, filename)
    compiled = compiled_names(tree) | set(known)
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "match":
            continue
        target = node.func.value
        name = target.id if isinstance(target, ast.Name) else target.attr if isinstance(target, ast.Attribute) else None
        if name == "re":                                     # re.match(pattern, value)
            if node.args and _dollar_pattern(node.args[0]) and not (len(node.args) > 1 and _stripped(node.args[1])):
                out.append(node.lineno)
        elif name in compiled and not (node.args and _stripped(node.args[0])):
            out.append(node.lineno)
    return out


def test_no_dollar_anchored_pattern_is_applied_with_match():
    sources = {path: path.read_text(encoding="utf-8") for path in sorted(SRC.rglob("*.py"))}
    known = frozenset().union(*(compiled_names(ast.parse(text)) for text in sources.values()))
    problems = []
    for path, text in sources.items():
        for line in findings(text, str(path), known):
            problems.append(f"{path.relative_to(SRC.parent)}:{line}")
    assert not problems, "use fullmatch() - `$` matches before a final newline: " + ", ".join(problems)


def test_the_guard_finds_the_defect_class():
    """The guard itself: the defect shapes it must find, and the safe ones."""
    bad = '''
import re
NAME = re.compile(r"^[a-z]+$")
class C:
    ID = re.compile(r"^[0-9]+$")
    def f(self, v):
        return self.ID.match(v)
def g(v):
    return NAME.match(v) or re.match(r"^x$", v)
LABEL = __import__("re").compile(r"^[a-z]+$")
def h(v, signals):
    return LABEL.match(v) or signals.OTHER.match(v)
'''
    assert findings(bad, known=frozenset({"OTHER"})) == [7, 9, 9, 12, 12]
    good = '''
import re
NAME = re.compile(r"^[a-z]+$")
OPEN = re.compile(r"^[a-z]+")
def g(v):
    return NAME.fullmatch(v) or NAME.match(v.strip()) or OPEN.match(v) or re.match(r"^x$", v.strip())
'''
    assert findings(good) == []
    assert re.compile(r"^[a-z]+$").match("abc\n")             # why: the defect itself
