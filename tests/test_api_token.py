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
