"""The API token: where it comes from, creation of the token file, header parsing."""

import os
import stat

import pytest

from gleitzeit.core import api_token as t


@pytest.fixture
def no_token(tmp_path, monkeypatch):
    """No env token, empty config, token file in a temp dir."""
    monkeypatch.delenv(t.TOKEN_ENV, raising=False)
    path = tmp_path / "sub" / "api_token"
    monkeypatch.setenv(t.TOKEN_FILE_ENV, str(path))
    return path


def test_no_token_anywhere(no_token):
    assert t.find_token({}) == (None, str(no_token))


def test_ensure_creates_private_file_once(no_token):
    token, source = t.ensure_token({})
    assert len(token) >= 40 and source.endswith("(new)")
    assert stat.S_IMODE(os.stat(no_token).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(no_token.parent).st_mode) == 0o700
    assert t.ensure_token({}) == (token, str(no_token))     # reused, not regenerated


def test_precedence_env_then_config_then_file(no_token, monkeypatch):
    no_token.parent.mkdir()
    no_token.write_text("from-file\n")
    assert t.find_token({})[0] == "from-file"
    assert t.find_token({"auth": {"token": "from-config"}})[0] == "from-config"
    monkeypatch.setenv(t.TOKEN_ENV, "from-env")
    assert t.find_token({"auth": {"token": "from-config"}})[0] == "from-env"


def test_empty_values_are_ignored(no_token, monkeypatch):
    monkeypatch.setenv(t.TOKEN_ENV, "  ")
    assert t.find_token({"auth": None})[0] is None
    assert t.find_token({"auth": {"token": ""}})[0] is None


@pytest.mark.parametrize("headers,expected", [
    ({"x-api-key": "abc"}, "abc"),
    ({"authorization": "Bearer abc"}, "abc"),
    ({"authorization": "bearer abc "}, "abc"),
    ({"authorization": "Basic abc"}, None),
    ({}, None),
])
def test_token_from_headers(headers, expected):
    assert t.token_from_headers(headers) == expected


def test_token_matches():
    assert t.token_matches("abc", "abc")
    assert not t.token_matches("abd", "abc")
    assert not t.token_matches("", "abc")
    assert not t.token_matches("abc", None)   # an API without a token accepts nothing


def _start_together(path, start, queue):
    os.environ[t.TOKEN_FILE_ENV] = path
    os.environ.pop(t.TOKEN_ENV, None)
    import time
    while time.time() < start:
        pass
    try:
        queue.put(t.ensure_token({})[0])
    except Exception as e:                              # noqa: BLE001 - reported below
        queue.put(f"ERROR {e}")


def test_processes_starting_together_get_one_token(tmp_path):
    """The token file appears with its token in one step. It used to be created
    empty and written after: a process starting at that moment failed with
    "exists but is empty" (seen in 3 of 10 rounds of 40 processes)."""
    import multiprocessing as mp
    import time
    ctx = mp.get_context("spawn")
    for round_ in range(3):
        path = tmp_path / f"r{round_}" / "api_token"
        queue, start = ctx.Queue(), time.time() + 1.5
        procs = [ctx.Process(target=_start_together, args=(str(path), start, queue)) for _ in range(24)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(30)
        got = [queue.get(timeout=5) for _ in procs]
        assert not [g for g in got if g.startswith("ERROR")], got
        assert len(set(got)) == 1 and path.read_text().strip() == got[0]
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert sorted(p.name for p in path.parent.iterdir()) == ["api_token"]     # no temporary files left
