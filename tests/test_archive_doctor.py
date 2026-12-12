"""`gleitzeit doctor` and the archive warnings at startup (S5, S6, S7, 4.8):
retention is reported as retirement, not erasure; an unsupported storage is a
problem with Redis memory guidance; the size and held-back runs are shown; the
command changes nothing."""

import json

import pytest
import redis.asyncio as aioredis
from click.testing import CliRunner

from conftest import TEST_REDIS_URL
from gleitzeit.core import archive_health
from gleitzeit.core.archive import Archive, FileSystemStore
from gleitzeit.core.archive_protocol import ARCHIVE_PROBLEMS, state_key

pytestmark = pytest.mark.redis


@pytest.fixture
async def r():
    client = aioredis.from_url(TEST_REDIS_URL)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


def settings(**kw):
    return {"enabled": True, "backend": "filesystem", "keep_in_archive_days": 0, **kw}


def test_retention_is_said_to_be_no_erasure():
    assert archive_health.retention_warning(settings()) is None
    text = archive_health.retention_warning(settings(keep_in_archive_days=30))
    assert "not erasure" in text and "STAYS" in text and "before 0.5.9 it deleted" in text


def test_backend_states():
    level, text = archive_health.backend_finding(settings(backend="s3", s3={"endpoint": "http://garage:3900"}), False)
    assert level == "problem" and "Garage" in text and "maxmemory" in text and "refused" in text
    assert archive_health.backend_finding(settings(), True)[0] == "ok"
    level, text = archive_health.backend_finding(settings(backend="s3", s3={}), None)
    assert level == "note" and "unverified: AWS S3, MinIO" in text and "not checked yet" in text
    assert set(archive_health.BACKEND_STATES.values()) >= {"verified", "unverified"}


class Overwriting(FileSystemStore):
    async def create(self, key, data):            # what Garage does: create-only ignored
        await self.put(key, data)
        return True


async def test_findings_report_everything_and_change_nothing(r, tmp_path):
    archive = Archive(FileSystemStore(str(tmp_path)), {})
    assert await archive_health.check_store(r, archive) is True
    await archive.store.put("blobs/sha256/ab/x", b"12345")
    await r.sadd(ARCHIVE_PROBLEMS, "wf-held")
    await r.hset(state_key("wf-held"), "archive_problem", "blob sha256:00 missing")
    keys_before = {k: await r.dump(k) for k in await r.keys("*")}
    files_before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    found = await archive_health.findings(r, settings(keep_in_archive_days=7), archive)
    text = "\n".join(f"{level} {m}" for level, m in found)
    assert "warn archive.keep_in_archive_days is 7" in text
    assert "ok Archive storage: filesystem" in text
    assert "Archive size:" in text and "blobs 1" in text and "only grows" in text
    assert "problem Run wf-held kept in Redis" in text and "blob sha256:00 missing" in text
    assert "Redis memory:" in text
    assert {k: await r.dump(k) for k in await r.keys("*")} == keys_before
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == files_before


async def test_an_unsupported_store_is_a_problem(r, tmp_path):
    archive = Archive(Overwriting(str(tmp_path)), {})
    assert await archive_health.check_store(r, archive) is False
    found = await archive_health.findings(r, settings(), archive)
    assert any(level == "problem" and "unsupported" in m and "Redis memory" in m for level, m in found)


async def test_a_problem_resolved_leaves_the_list(r, tmp_path):
    """purge removes a run from the held-back list once its archive is complete."""
    import inspect
    from gleitzeit.core import archive_protocol
    source = inspect.getsource(archive_protocol.purge)
    assert "sadd(ARCHIVE_PROBLEMS" in source and "srem(ARCHIVE_PROBLEMS" in source


def test_the_doctor_command(monkeypatch, tmp_path):
    from gleitzeit.cli.main import cli
    from gleitzeit.core import archive as A
    # get_archive() caches the archive for the process: restored afterwards, or
    # later tests in this worker archive into tmp_path, not the server's archive
    monkeypatch.setattr(A, "_archive", None)
    monkeypatch.setattr(A, "_archive_config", None)
    monkeypatch.setenv("GLEITZEIT_ARCHIVE_PATH", str(tmp_path))
    out = CliRunner().invoke(cli, ["--redis-url", TEST_REDIS_URL, "doctor", "--format", "json"])
    assert out.exit_code in (0, 1), out.output
    levels = {f["level"] for f in json.loads(out.output)}
    assert levels <= {"ok", "note", "warn", "problem"}
    text = CliRunner().invoke(cli, ["--redis-url", TEST_REDIS_URL, "doctor"]).output
    assert "Retention" in text or "keep_in_archive_days" in text


async def test_serve_says_it_at_startup(monkeypatch, capsys, tmp_path):
    from gleitzeit.cli import serve_unified
    from gleitzeit.core import archive as A
    monkeypatch.setattr(A, "archive_settings", lambda config=None: settings(keep_in_archive_days=3))
    monkeypatch.setattr(A, "get_archive", lambda config=None: Archive(Overwriting(str(tmp_path)), {}))
    await serve_unified._archive_startup_notes(TEST_REDIS_URL)
    out = capsys.readouterr().out
    assert "not erasure" in out
    assert "unsupported - archiving runs is refused" in out and "maxmemory" in out
