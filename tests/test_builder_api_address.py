"""
F12 (M9-1): the Python builder reaches the same server and uses the same
token as the client and the CLI - one order everywhere:

  address: the explicit api_url, else GLEITZEIT_API_URL, else http://localhost:8000
  token:   the explicit api_key, else GLEITZEIT_API_TOKEN, else auth.token in
           the YAML configuration (GLEITZEIT_CONFIG / ./gleitzeit.yaml), else the
           token file (GLEITZEIT_TOKEN_FILE / ~/.gleitzeit/api_token)

On v0.5.8 the builder passed `api_url or "http://localhost:8000"`, so
GLEITZEIT_API_URL never applied (.run(), .submit(), run_file, run.report).
These tests look at the client the builder builds; nothing is sent.
"""

import pytest

from gleitzeit import builder


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """No address or token from the machine: an empty config and token file."""
    for var in ("GLEITZEIT_API_URL", "GLEITZEIT_API_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    config = tmp_path / "gleitzeit.yaml"
    config.write_text("{}\n")
    monkeypatch.setenv("GLEITZEIT_CONFIG", str(config))
    monkeypatch.setenv("GLEITZEIT_TOKEN_FILE", str(tmp_path / "no_token_file"))
    return tmp_path


# ---------------------------------------------------------------- address

def test_the_variable_applies_when_no_address_is_given(clean_env, monkeypatch):
    monkeypatch.setenv("GLEITZEIT_API_URL", "http://gz.example:8090")
    assert builder._client(None, None).api_url == "http://gz.example:8090"


def test_an_explicit_address_wins_over_the_variable(clean_env, monkeypatch):
    monkeypatch.setenv("GLEITZEIT_API_URL", "http://gz.example:8090")
    assert builder._client("http://other:9000", None).api_url == "http://other:9000"


def test_without_either_the_default_applies(clean_env):
    assert builder._client(None, None).api_url == "http://localhost:8000"


# ---------------------------------------------------------------- token

def test_an_explicit_token_wins(clean_env, monkeypatch):
    monkeypatch.setenv("GLEITZEIT_API_TOKEN", "from-env")
    assert builder._client(None, "explicit").api_key == "explicit"


def test_the_token_variable_comes_next(clean_env, monkeypatch):
    monkeypatch.setenv("GLEITZEIT_API_TOKEN", "from-env")
    (clean_env / "gleitzeit.yaml").write_text("auth:\n  token: from-yaml\n")
    (clean_env / "no_token_file").write_text("from-file\n")
    assert builder._client(None, None).api_key == "from-env"


def test_then_the_yaml_configuration(clean_env):
    (clean_env / "gleitzeit.yaml").write_text("auth:\n  token: from-yaml\n")
    (clean_env / "no_token_file").write_text("from-file\n")
    assert builder._client(None, None).api_key == "from-yaml"


def test_then_the_token_file(clean_env):
    (clean_env / "no_token_file").write_text("from-file\n")
    assert builder._client(None, None).api_key == "from-file"


def test_no_token_at_all(clean_env):
    assert builder._client(None, None).api_key is None
