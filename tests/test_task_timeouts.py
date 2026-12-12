"""A task's timeout: its own, else its handler's configured default, else 300
- resolved by the WorkflowLoader so the handler and lost-task detection agree."""

import asyncio

from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
from conftest import TEST_REDIS_URL


def load(tasks, handler_configs=None):
    worker = WorkflowLoaderWorkerV2(WorkerConfig(
        worker_type="workflow_loader", worker_id="t", consumer_group="t", redis_url=TEST_REDIS_URL,
        batch_size=1, handler_configs=handler_configs or {}))
    workflow = asyncio.run(worker.transform_workflow({"name": "t", "tasks": tasks}, "wf-t"))
    return {t["key"]: t["timeout"] for t in workflow["tasks"]}, worker.validate_workflow(workflow)


def test_the_handler_default_applies_when_a_task_sets_none():
    timeouts, errors = load([
        {"name": "own", "type": "python", "timeout": 7, "params": {"code": "result = 1"}},
        {"name": "py", "type": "python", "params": {"code": "result = 1"}},
        {"name": "sh", "type": "shell", "params": {"command": "true"}},
        {"name": "web", "type": "http", "params": {"url": "http://x"}},
    ], {"python/v1": {"default_timeout": 1200}, "ollama/v1": {"timeout": 900}, "http/v1": {"timeout": 30}})
    assert not errors
    assert timeouts == {"own": 7, "py": 1200, "sh": 300, "web": 300}    # http's timeout is per request


def test_a_timeout_outside_1_to_3600_is_refused_at_submit():
    _, errors = load([{"name": "long", "type": "python", "timeout": 7200, "params": {"code": "result = 1"}}])
    assert any("timeout must be a number of seconds from 1 to 3600" in e for e in errors)
