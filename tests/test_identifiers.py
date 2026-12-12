"""Identifier validation at the places that enforce it (independent review
2026-12-12-identifier-validation.md, G1-G7). `$` with `.match()` let a trailing
newline through; `\\d` let any script's digits through; the archive took
control characters; signal tasks took any signal name the API refuses.

Tested through the code paths, not the compiled patterns: the routes check
before Redis is touched, so they run with redis=None."""

import asyncio

import pytest
from fastapi import HTTPException

from gleitzeit.api.routes import workflows as routes
from gleitzeit.core import archive
from gleitzeit.core.models import Task

ENDINGS = ["\n", "\r\n", "\r", "\x00", "\t"]
OTHER_DIGITS = ["١", "１"]                 # Arabic-Indic one, full-width one


def _submit(workflow_id=None, labels=None):
    request = routes.WorkflowSubmitRequest(workflow={"name": "x", "tasks": []}, workflow_id=workflow_id,
                                           labels=labels)
    return asyncio.run(routes.submit_workflow(request, redis=None))


def _refused(call, *args, **kwargs):
    with pytest.raises(HTTPException) as e:
        call(*args, **kwargs)
    return e.value.status_code


# --------------------------------------------------------------------- G1 run ids

@pytest.mark.parametrize("ending", ENDINGS)
def test_a_run_id_with_a_control_character_is_refused_at_submission(ending):
    assert _refused(_submit, workflow_id="patient-4711" + ending) == 422


@pytest.mark.parametrize("bad", ["", "x" * 129, "-x", "a b", "a/b", "{shard:0}x", "café"])
def test_other_bad_run_ids_are_refused_at_submission(bad):
    assert _refused(_submit, workflow_id=bad) == 422


@pytest.mark.parametrize("good", ["a", "x" * 128, "patient-4711-ct", "Run_7.v2", "0"])
def test_valid_run_ids_pass_the_check(good):
    # past the id check, the route needs Redis - it fails there, not with 422
    with pytest.raises(Exception) as e:
        _submit(workflow_id=good)
    assert not (isinstance(e.value, HTTPException) and e.value.status_code == 422)


# --------------------------------------------------------------------- G2 labels

@pytest.mark.parametrize("ending", ENDINGS)
def test_a_label_with_a_control_character_is_refused(ending):
    assert _refused(routes._labels, ["nightly" + ending]) == 400


def test_valid_labels_and_the_boundary_length():
    assert routes._labels(["nightly", "x" * 40, "a.b_c-1"]) == ["nightly", "x" * 40, "a.b_c-1"]
    assert _refused(routes._labels, ["x" * 41]) == 400


# --------------------------------------------------------------------- G3 signal names (API)

@pytest.mark.parametrize("ending", ENDINGS + [" now"])
def test_a_signal_name_with_a_control_character_is_refused_by_the_api(ending):
    assert _refused(lambda: asyncio.run(routes.send_signal("run-1", "approve" + ending, None, redis=None))) == 422


# --------------------------------------------------------------------- G4 method, G5 protocol

@pytest.mark.parametrize("ending", ENDINGS)
def test_a_method_with_a_control_character_is_refused(ending):
    with pytest.raises(Exception):
        Task(name="t", method="llm/chat" + ending, protocol="llm/v1")


@pytest.mark.parametrize("digit", OTHER_DIGITS)
def test_a_protocol_version_takes_ascii_digits_only(digit):
    with pytest.raises(Exception):
        Task(name="t", method="llm/chat", protocol="llm/v" + digit)


def test_valid_methods_and_protocols():
    assert Task(name="t", method="llm/chat", protocol="llm/v1").protocol == "llm/v1"
    assert Task(name="t", method="python/execute", protocol="python/v12").method == "python/execute"


# --------------------------------------------------------------------- G6 archive

@pytest.mark.parametrize("bad", ["abc" + e for e in ENDINGS] + ["a\x7fb", "a\x1fb"])
def test_the_archive_refuses_a_run_id_with_a_control_character(bad):
    with pytest.raises(ValueError):
        archive.run_object(bad)


def test_the_archive_takes_the_ids_it_took_before():
    for good in ("patient-4711-ct", "workflow-1", "x" * 128, "café-run"):
        assert archive.run_object(good) == f"runs/{good}.json"


# --------------------------------------------------------------------- G7 signal names (tasks)

def _validation_errors(task):
    from gleitzeit.workers.base import WorkerConfig
    from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
    worker = WorkflowLoaderWorkerV2(WorkerConfig(worker_type="workflow_loader", worker_id="t",
                                                 consumer_group="t", batch_size=1))
    workflow = asyncio.run(worker.transform_workflow({"name": "t", "tasks": [task]}, "wf-t"))
    return worker.validate_workflow(workflow)


@pytest.mark.parametrize("method,param", [("signal/wait", "signal_name"), ("signal/send", "signal_name")])
@pytest.mark.parametrize("bad", ["go\n", "go now", "go\x00", ""])
def test_a_signal_task_with_a_name_the_api_refuses_is_refused_at_validation(method, param, bad):
    task = {"name": "s", "type": "signal", "method": method, "params": {param: bad}}
    errors = _validation_errors(task)
    assert any("signal" in e.lower() for e in errors), errors


@pytest.mark.parametrize("bad", ["go\n", "go now"])
def test_a_wait_for_several_signals_checks_each_name(bad):
    task = {"name": "s", "type": "signal", "method": "signal/wait_any", "params": {"signal_names": ["ok", bad]}}
    assert any("signal" in e.lower() for e in _validation_errors(task))


@pytest.mark.parametrize("good", ["approve", "review.done", "stage:2", "a" * 200, "${upstream}"])
def test_signal_names_the_api_takes_and_references_pass(good):
    task = {"name": "s", "type": "signal", "method": "signal/wait", "params": {"signal_name": good}}
    if good.startswith("${"):
        task["depends_on"] = []
    errors = [e for e in _validation_errors(task) if "signal name" in e.lower()]
    assert errors == []


def test_the_handler_refuses_a_bad_name_at_run_time_too():
    """A name resolved from a reference at run time is checked by the handler."""
    from gleitzeit.handlers import HandlerRegistry, handler_loader
    handler_loader.get_all_capabilities()
    handler = HandlerRegistry.get_handler("signal/v1")(config={})
    for method in ("signal/wait", "signal/send"):
        with pytest.raises(Exception):
            asyncio.run(handler.validate(Task(name="s", method=method, protocol="signal/v1",
                                              workflow_id="wf", params={"signal_name": "go\n"})))


# --------------------------------------------------------------------- compatibility (I7)

def test_the_scan_reports_old_identifiers_and_changes_nothing(tmp_path, monkeypatch):
    """Runs from before 0.5.9 may have ids or definitions the new rules refuse:
    the scan lists them (live and archived) and leaves every byte as it was."""
    import json
    import redis.asyncio as aioredis
    from click.testing import CliRunner
    from conftest import TEST_REDIS_URL
    from gleitzeit.cli.main import cli
    from gleitzeit.core.identifier_scan import scan
    from gleitzeit.core.sharding import default_sharding as sh

    old_id, fine = "legacy-run\n", "fine-run"
    definition = {"name": "d", "tasks": [{"key": "w", "method": "signal/wait", "params": {"signal_name": "go now"}}]}
    store = archive.FileSystemStore(str(tmp_path / "archive"))
    (tmp_path / "archive" / "runs").mkdir(parents=True)
    (tmp_path / "archive" / "runs" / "old\tarchived.json").write_text("{}")   # written by an old version
    (tmp_path / "archive" / "runs" / "fine-archived.json").write_text("{}")

    async def go():
        r = aioredis.from_url(TEST_REDIS_URL)
        await r.flushdb()
        try:
            for wf in (old_id, fine):
                await r.hset(sh.get_workflow_key("state", wf), "status", "completed")
                await r.hset(sh.get_workflow_key("data", wf), "workflow",
                             json.dumps(definition if wf == fine else {"name": "d", "tasks": []}))
            before = {k: await r.dump(k) for k in await r.keys("*")}
            report = await scan(r, archive.Archive(store, archive.archive_settings({})))
            after = {k: await r.dump(k) for k in await r.keys("*")}
            return report, before, after
        finally:
            await r.flushdb()
            await r.aclose()
    report, before, after = asyncio.run(go())
    assert before == after                                                 # nothing changed
    live = {e["run"]: e["problems"] for e in report["live"]}
    assert set(live) == {old_id, fine}
    assert any("refused by the archive" in p for p in live[old_id])
    assert any("go now" in p for p in live[fine])                          # its definition's signal name
    assert [e["run"] for e in report["archived"]] == ["old\tarchived"]
    assert report["checked"] == {"live": 2, "archived": 2}
    assert sorted(p.name for p in (tmp_path / "archive" / "runs").iterdir()) == ["fine-archived.json",
                                                                             "old\tarchived.json"]

    monkeypatch.setenv("GLEITZEIT_ARCHIVE_PATH", str(tmp_path / "cli-archive"))       # its own, empty
    monkeypatch.setattr(archive, "_archive", None)
    result = CliRunner().invoke(cli, ["--redis-url", TEST_REDIS_URL, "check-ids"])
    assert result.exit_code == 0 and "all pass" in result.output           # the scan above emptied it
