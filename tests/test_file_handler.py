"""File handler: all five methods work (list/exists/metadata were calling missing APIs)."""

import hashlib
import json

import pytest

from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers.file import FileHandler


async def run(method, **params):
    task = Task(id="t1", name="t1", workflow_id="w1", protocol="file/v1", method=method, params=params)
    return await FileHandler({}).execute(task)


@pytest.fixture
def files(tmp_path):
    (tmp_path / "data.json").write_text(json.dumps({"a": 1}))
    (tmp_path / "notes.txt").write_text("hello")
    (tmp_path / ".hidden").write_text("x")
    return tmp_path


@pytest.mark.asyncio
async def test_load_json(files):
    r = await run("file/load", path=str(files / "data.json"))
    assert r.status == TaskStatus.COMPLETED, r.error
    assert json.loads(r.result["content"]) == {"a": 1}
    assert r.result["metadata"]["category"] == "json"


@pytest.mark.asyncio
async def test_load_multiple(files):
    r = await run("file/load_multiple", paths=[str(files / "data.json"), str(files / "notes.txt")])
    assert r.status == TaskStatus.COMPLETED, r.error


@pytest.mark.asyncio
async def test_list(files):
    r = await run("file/list", directory=str(files))
    assert r.status == TaskStatus.COMPLETED, r.error
    assert [f["name"] for f in r.result["files"]] == ["data.json", "notes.txt"]   # hidden excluded


@pytest.mark.asyncio
async def test_exists(files):
    r = await run("file/exists", path=str(files / "notes.txt"))
    assert r.status == TaskStatus.COMPLETED, r.error
    assert r.result["exists"] is True and r.result["is_file"] is True
    r = await run("file/exists", path=str(files / "missing.txt"))
    assert r.result["exists"] is False


@pytest.mark.asyncio
async def test_metadata(files):
    r = await run("file/metadata", path=str(files / "notes.txt"))
    assert r.status == TaskStatus.COMPLETED, r.error
    assert r.result["size"] == 5
    assert r.result["sha256"] == hashlib.sha256(b"hello").hexdigest()


@pytest.mark.asyncio
async def test_path_traversal_rejected(files):
    r = await run("file/exists", path=str(files / ".." / "x"))
    assert r.status == TaskStatus.FAILED
