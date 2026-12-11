"""No credentials in logs or the handler registry (audit 0.5.6, S8); allowed
paths are directories, not text prefixes (S9)."""

from pathlib import Path

import pytest

from gleitzeit.core.errors import GleitzeitError
from gleitzeit.core.file_operations import FileOperationConfig, FileValidator
from gleitzeit.core.safe_url import safe_url
from gleitzeit.handlers.base import _without_secrets


def test_a_url_is_shown_without_its_password():
    assert safe_url("redis://:s3cret@redis:6379/0") == "redis://:***@redis:6379/0"
    assert safe_url("rediss://user:pw@host/1") == "rediss://user:***@host/1"
    assert safe_url("redis://localhost:6379") == "redis://localhost:6379"
    assert "s3cret" not in safe_url("https://a:s3cret@example.org/x?y=1")


def test_handler_config_in_the_registry_has_no_credentials():
    config = {"base_url": "https://api", "api_key": "sk-live", "api_key_env": "OPENAI_API_KEY",
              "endpoints": {"g": {"api_key": "k2", "base_url": "b"}}, "db_password": "p",
              "default_options": {"temperature": 0.2}}
    clean = _without_secrets(config)
    assert "sk-live" not in str(clean) and "k2" not in str(clean) and clean["db_password"] == "***"
    assert clean["api_key_env"] == "OPENAI_API_KEY" and clean["default_options"] == {"temperature": 0.2}


def test_an_allowed_path_is_a_directory_not_a_text_prefix(tmp_path):
    root = tmp_path / "data"
    (root / "sub").mkdir(parents=True)
    (tmp_path / "data-x").mkdir()
    config = FileOperationConfig()
    config.ALLOWED_PATH_PREFIXES = [str(root)]
    check = FileValidator(config).validate_path_security
    check(root / "sub" / "a.txt")
    check(root)
    with pytest.raises(GleitzeitError):
        check(tmp_path / "data-x" / "a.txt")
    with pytest.raises(GleitzeitError):
        check(Path(str(root) + "base") / "a.txt")
