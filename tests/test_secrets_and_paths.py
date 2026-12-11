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


async def test_reserved_parameters_are_the_workers_to_set():
    """S7: `_input_dir` / `_input_files` given by the task itself were trusted -
    container mode would mount the folder, HTTP upload the path."""
    from types import SimpleNamespace
    from gleitzeit.core import files as run_files
    from gleitzeit.core.models import Task
    from gleitzeit.workers.task_execution_worker import TaskExecutionWorker
    seen = {}

    class Handler:
        async def execute(self, task):
            seen.update(task.params)
            return SimpleNamespace(status="failed")
    W = TaskExecutionWorker
    worker = SimpleNamespace(CANCEL_POLL_SECONDS=1.0, _attempt_inputs={})
    for name in ("_execute_checked", "_execute_cancellable"):
        setattr(worker, name, getattr(W, name).__get__(worker))
    task = Task(id="t", name="t", workflow_id="w", protocol="json/v1", method="json/extract",
                params={"data": {}, "_input_dir": "/etc", "_input_files": [{"path": "/etc/passwd"}],
                        "_images": [], "_output_dir": "/tmp/x"})
    await W._execute_with_outputs(worker, Handler(), task, "t", "w", "e1")
    assert not set(run_files.RESERVED_PARAMS) & set(seen) and seen["data"] == {}


def test_credentials_in_a_url_are_masked_wherever_they_sit():
    """A07 (adversarial audit): only a password was masked - a token as the user
    (`https://TOKEN@host`) or in the query (`?api_key=...`, a signed URL's
    `X-Amz-Signature`) stayed in logs and in an HTTP task's error text."""
    assert "tok123" not in safe_url("https://tok123@api.example.org/v1")
    shown = safe_url("https://h.example/x?api_key=abc123&page=2&X-Amz-Signature=sig456&token=t789")
    assert not any(s in shown for s in ("abc123", "sig456", "t789")) and "page=2" in shown
    assert safe_url("https://h.example/x?q=plain") == "https://h.example/x?q=plain"
    assert safe_url("redis://localhost:6379/0") == "redis://localhost:6379/0"
