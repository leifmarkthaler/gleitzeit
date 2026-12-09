"""The documentation stays consistent with the code: links resolve, workflow
snippets and example workflows validate, Python snippets parse, no emojis.

User docs: README.md, docs/ (without docs/archive/), examples/**/README.md.
A ```yaml block with a top-level `tasks:` is a workflow and must validate;
mark a fragment ```yaml partial to skip it.
"""

import ast
import asyncio
import glob
import os
import re

import pytest
import yaml

from gleitzeit.api.routes.workflows import _check_workflow

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _user_docs():
    docs = [os.path.join(ROOT, "README.md")]
    for path in sorted(glob.glob(os.path.join(ROOT, "docs", "**", "*.md"), recursive=True)):
        if os.sep + "archive" + os.sep not in path:
            docs.append(path)
    docs += sorted(glob.glob(os.path.join(ROOT, "examples", "**", "README.md"), recursive=True))
    return docs


DOCS = _user_docs()
FENCE = re.compile(r"^```([^\n]*)\n(.*?)^```", re.M | re.S)
LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")
EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿⭐✅❌✨]")


def _rel(path):
    return os.path.relpath(path, ROOT)


def _blocks(lang, docs=None):
    for path in docs or DOCS:
        text = open(path, encoding="utf-8").read()
        for m in FENCE.finditer(text):
            info = m.group(1).strip().split()
            if info and info[0] == lang:
                line = text[:m.start()].count("\n") + 1
                yield pytest.param(path, info[1:], m.group(2), id=f"{_rel(path)}:{line}")


def _slug(heading):
    """GitHub's anchor for a heading."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading.strip().lower())   # link text only
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def _anchors(path):
    text = FENCE.sub("", open(path, encoding="utf-8").read())
    return {_slug(h) for h in re.findall(r"^#+\s+(.+?)\s*#*$", text, re.M)}


def test_there_are_user_docs():
    assert len(DOCS) > 20


@pytest.mark.parametrize("path", DOCS, ids=_rel)
def test_links_resolve(path):
    text = FENCE.sub("", open(path, encoding="utf-8").read())
    broken = []
    for target in LINK.findall(text):
        if re.match(r"[a-z]+:", target):            # http:, https:, mailto:
            continue
        file_part, _, anchor = target.partition("#")
        dest = os.path.normpath(os.path.join(os.path.dirname(path), file_part)) if file_part else path
        if not os.path.exists(dest):
            broken.append(target)
        elif anchor and dest.endswith(".md") and anchor not in _anchors(dest):
            broken.append(target + "  (no such heading)")
    assert not broken, broken


@pytest.mark.parametrize("path", DOCS, ids=_rel)
def test_no_emojis(path):
    found = sorted(set(EMOJI.findall(open(path, encoding="utf-8").read())))
    assert not found, found


# design records (docs/decisions/) and drafts (docs/design/, not in git) may
# show proposed (not built) fields
NOT_DESIGN = [p for p in DOCS if not any(os.sep + d + os.sep in p for d in ("design", "decisions"))]


@pytest.mark.parametrize("path,flags,code", list(_blocks("yaml", NOT_DESIGN)))
def test_workflow_snippets_validate(path, flags, code):
    if "partial" in flags:
        pytest.skip("marked partial")
    data = yaml.safe_load(code)
    if not (isinstance(data, dict) and "tasks" in (data.get("workflow") or data)):
        pytest.skip("not a workflow")
    _, errors, _ = asyncio.run(_check_workflow(data))
    assert not errors, errors


@pytest.mark.parametrize("path,flags,code", list(_blocks("python")))
def test_python_snippets_parse(path, flags, code):
    compile(code, path, "exec", flags=ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)


EXAMPLE_WORKFLOWS = sorted(glob.glob(os.path.join(ROOT, "examples", "**", "*.y*ml"), recursive=True))


@pytest.mark.parametrize("path", EXAMPLE_WORKFLOWS, ids=_rel)
def test_example_workflows_validate(path):
    _, errors, _ = asyncio.run(_check_workflow(yaml.safe_load(open(path, encoding="utf-8"))))
    assert not errors, errors


@pytest.mark.parametrize("path", sorted(glob.glob(os.path.join(ROOT, "examples", "**", "*.py"), recursive=True)),
                         ids=_rel)
def test_example_scripts_parse(path):
    compile(open(path, encoding="utf-8").read(), path, "exec", flags=ast.PyCF_ONLY_AST)
