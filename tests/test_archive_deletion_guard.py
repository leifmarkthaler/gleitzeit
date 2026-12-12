"""No archive content is ever deleted (0.5.9; amended criterion G1, owner
requirements S1, S13).

Parses src/ and finds every deletion from the archive store: `<x>.store.delete(...)`,
`<x>.delete(...)` inside an ObjectStore (the primitives), S3 `delete_object`,
`Path.unlink` / `shutil.rmtree` in the archive modules. Two classes:

- **Authoritative content** - manifests (`manifests/`, and `runs/<id>.json` of
  earlier versions), blobs, graph objects, seals and seal snapshots. Never
  deleted: no allow-list entry may target these prefixes, and a deletion that
  can reach them fails this test.
- **Metadata** - pointers, the task lookup, lineage markers, refs, retired
  markers, probes. Deleted only where an allow-list entry below says why.

A deletion whose target the test cannot determine (a variable) fails unless it
is allow-listed with a justification."""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "gleitzeit"

CONTENT = ("manifests/", "runs/", "blobs/", "objects/", "seals/")
HELPERS = {"manifest_object": "manifests/", "run_object": "runs/", "blob_object": "blobs/",
           "graph_object": "objects/", "seal_object": "seals/", "snapshot_object": "seals/",
           "pointer_object": "archived/", "ref_object": "refs/runs/", "marker_object": "retired/"}

# (file, enclosing function, target as the test sees it): why it cannot remove
# content a retained run needs. Metadata only.
ALLOWED = {
    ("core/archive.py", "delete", "<primitive>"):
        "FileSystemStore.delete: the primitive itself - every caller is checked here",
    ("core/archive.py", "delete", "<s3 delete_object>"):
        "S3Store.delete: the primitive itself - every caller is checked here",
    ("core/archive.py", "write", "<tmp unlink>"):
        "FileSystemStore.create: its own temporary file next to the target, never an archive object",
    ("core/archive.py", "verify_create_only", "<var key>"):
        "the probe object it created itself (probe/create-only-<uuid>) - never content",
    ("core/archive.py", "collect_garbage", "<var lookup>"):
        "retention: the task lookup tasks/<id> of the retired run's own tasks (only if it names that run)",
    ("core/archive.py", "collect_garbage", "<var marker>"):
        "retention: listed under lineage/<retired run>/ - the retired run's own lineage markers",
    ("core/archive.py", "collect_garbage", "archived/"):
        "retention: the retired run's pointer, after its retired marker was created and read back (R3, G3)",
    ("core/archive.py", "collect_garbage", "refs/runs/"):
        "retention: the retired run's history ref; its graph objects stay",
    ("core/retired_ids.py", "remove", "<var name>"):
        "an administrator's removal of a retired marker marker_object(...) (recorded in audit/retired-removed/)",
}


def _target(arg) -> str:
    """The deletion's target prefix, or '<var NAME>' when it is a variable."""
    if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name) and arg.func.id in HELPERS:
        return HELPERS[arg.func.id]
    if isinstance(arg, ast.JoinedStr) and arg.values and isinstance(arg.values[0], ast.Constant):
        return str(arg.values[0].value)
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    if isinstance(arg, ast.Name):
        return f"<var {arg.id}>"
    return "<undetermined>"


def deletions():
    for path in sorted(SRC.rglob("*.py")):
        rel = str(path.relative_to(SRC))
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]

        def enclosing(node):
            best = None
            for f in functions:
                if f.lineno <= node.lineno <= max(getattr(f, "end_lineno", f.lineno), f.lineno):
                    if best is None or f.lineno > best.lineno:
                        best = f
            return best.name if best else "<module>"

        archive_module = rel.startswith("core/archive")
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "delete_object":     # also passed, not called
                yield rel, enclosing(node), "<s3 delete_object>", node.lineno
                continue
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            attr, owner = node.func.attr, node.func.value
            text = ast.unparse(owner)
            if attr == "delete" and text.endswith("store") and node.args:
                yield rel, enclosing(node), _target(node.args[0]), node.lineno
            elif archive_module and attr == "unlink":
                yield rel, enclosing(node), "<tmp unlink>" if "tmp" in text else "<primitive>", node.lineno
            elif archive_module and attr == "rmtree":
                yield rel, enclosing(node), "<undetermined>", node.lineno


def test_no_archive_content_is_deleted_and_metadata_only_where_justified():
    problems = []
    for rel, func, target, line in deletions():
        if any(target.startswith(p) for p in CONTENT):
            problems.append(f"{rel}:{line} {func}() deletes content ({target}) - never allowed")
        elif (rel, func, target) not in ALLOWED:
            problems.append(f"{rel}:{line} {func}() deletes {target} - not in the allow-list")
    assert not problems, "\n".join(problems)


def test_the_allow_list_targets_no_content_and_is_used():
    for (_, _, target), why in ALLOWED.items():
        assert not any(target.startswith(p) for p in CONTENT), target
        assert why
    found = {(rel, func, target) for rel, func, target, _ in deletions()}
    assert set(ALLOWED) <= found, sorted(set(ALLOWED) - found)          # no stale entries


def test_the_guard_finds_the_deletions_it_must():
    """The guard itself, on code shaped like the 0.5.8 / RC1 garbage collection."""
    import textwrap
    tree = textwrap.dedent('''
        async def collect_garbage(archive, key, digest):
            await archive.store.delete(key)
            await archive.store.delete(manifest_object(digest))
            await archive.store.delete(f"blobs/sha256/{digest}")
            await archive.store.delete(run_object("x"))
    ''')
    p = SRC.parent / "_guard_probe.py"
    targets = []
    module = ast.parse(tree)
    for node in ast.walk(module):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "delete":
            targets.append(_target(node.args[0]))
    assert targets == ["<var key>", "manifests/", "blobs/sha256/", "runs/"]
    assert not p.exists()
