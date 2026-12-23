"""The public token lookup, `gleitzeit.client.find_token`: the read-only lookup of the API token.

It is the same function as the one the client uses (core/api_token.py) and returns `(token, source)`, the first of:
$GLEITZEIT_API_TOKEN, `auth.token` in the configuration, the token file. It creates nothing and logs nothing that
contains the token. Every test runs in a temporary home, with the token file, the configuration and the working
directory in a temporary folder, so no real token file or configuration is read. A missing public name fails with
the prefix "PUBLIC NAME:".
"""

import logging
from types import SimpleNamespace

import pytest

from gleitzeit.core import api_token as internal

SECRET = "tok-9f3a1c7e5b2d4f60-not-a-real-token"


def _public():
    import gleitzeit.client as client
    found = getattr(client, "find_token", None)
    assert found is not None, "PUBLIC NAME: gleitzeit.client.find_token does not exist"
    assert "find_token" in client.__all__, "PUBLIC NAME: find_token is not in gleitzeit.client.__all__"
    return found


@pytest.fixture
def place(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(internal.TOKEN_ENV, raising=False)
    token_file = tmp_path / "tokens" / "api_token"                # its folder does not exist yet
    monkeypatch.setenv(internal.TOKEN_FILE_ENV, str(token_file))
    config = tmp_path / "gleitzeit.yaml"
    config.write_text("auth: {}\n")
    monkeypatch.setenv("GLEITZEIT_CONFIG", str(config))
    monkeypatch.chdir(tmp_path)
    return SimpleNamespace(home=home, token_file=token_file, config=config, root=tmp_path)


def _files(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def test_the_public_name_is_the_internal_lookup():
    assert _public() is internal.find_token, "PUBLIC NAME: gleitzeit.client.find_token is another function"


@pytest.mark.parametrize("given", ["argument", "file"])
def test_each_source_in_order_of_precedence(place, monkeypatch, given):
    """environment > auth.token in the configuration > token file > none, the same through both names.
    `given`: the configuration as an argument, or read from $GLEITZEIT_CONFIG (config=None)."""
    find = _public()
    place.token_file.parent.mkdir()
    place.token_file.write_text("from-file\n")

    def both():
        if given == "argument":
            config = {"auth": {"token": "from-config"}} if configured else {}
            return find(config), internal.find_token(config)
        place.config.write_text("auth:\n  token: from-config\n" if configured else "auth: {}\n")
        return find(), internal.find_token()

    monkeypatch.setenv(internal.TOKEN_ENV, "from-env")
    configured = True
    assert both() == (("from-env", "$GLEITZEIT_API_TOKEN"),) * 2
    monkeypatch.delenv(internal.TOKEN_ENV)
    assert both() == (("from-config", "auth.token in gleitzeit.yaml"),) * 2
    configured = False
    assert both() == (("from-file", str(place.token_file)),) * 2
    place.token_file.unlink()
    assert both() == ((None, str(place.token_file)),) * 2


def test_nothing_configured_creates_no_file_and_no_folder(place):
    find = _public()
    before = _files(place.root)
    assert find() == (None, str(place.token_file))
    assert find({}) == (None, str(place.token_file))
    assert _files(place.root) == before, "the lookup created a file or a folder"
    assert not place.token_file.parent.exists()


@pytest.mark.parametrize("source", ["environment", "configuration", "file"])
def test_the_lookup_does_not_log_the_token(place, monkeypatch, caplog, source):
    find = _public()
    if source == "environment":
        monkeypatch.setenv(internal.TOKEN_ENV, SECRET)
    elif source == "configuration":
        place.config.write_text(f"auth:\n  token: {SECRET}\n")
    else:
        place.token_file.parent.mkdir()
        place.token_file.write_text(SECRET + "\n")
    with caplog.at_level(logging.DEBUG):
        token, _ = find()
    assert token == SECRET
    assert SECRET not in caplog.text, "the token appears in the log"
    assert all(SECRET not in str(r.args) for r in caplog.records)


def test_a_client_built_without_a_key_finds_the_same_token_without_logging_it(place, monkeypatch, caplog):
    from gleitzeit.client import GleitzeitClient
    monkeypatch.setenv(internal.TOKEN_ENV, SECRET)
    with caplog.at_level(logging.DEBUG):
        client = GleitzeitClient("http://127.0.0.1:9")                 # constructed only, never connected
    assert client.api_key == _public()()[0] == SECRET
    assert SECRET not in caplog.text


def test_only_the_lookup_is_public():
    import gleitzeit.client as client
    _public()
    for name in ("ensure_token", "token_matches", "token_from_headers", "load_token", "token_file",
                 "TOKEN_ENV", "TOKEN_FILE_ENV"):
        assert name not in client.__all__, name
        assert not hasattr(client, name), name
