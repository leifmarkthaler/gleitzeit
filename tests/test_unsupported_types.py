"""Unsupported task types / protocols / methods are rejected when a workflow is submitted."""

import pytest

from gleitzeit.core.errors import WorkflowValidationError
from gleitzeit.workers.base import WorkerConfig
from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2


@pytest.fixture
def loader():
    return WorkflowLoaderWorkerV2(WorkerConfig(worker_type="workflow_loader", worker_id="t", consumer_group="g"))


def workflow(task):
    """As written by an author (transform_workflow's input)."""
    return {"name": "w", "tasks": [{"name": "t1", **task}]}


def loaded(task):
    """As the loader stores it (validate_workflow's input): internal id, the name as key."""
    return {"name": "w", "tasks": [{"id": "t1", "key": "t1", **task}]}


@pytest.mark.parametrize("task,expected", [
    ({"type": "teleport", "params": {"to": "mars"}}, "unsupported type 'teleport'"),
    ({"type": "workflow", "params": {"workflow_ref": "x.yaml"}}, "unsupported type 'workflow'"),  # not in 0.0.8
    ({"protocol": "nosuch/v1", "params": {}}, "unsupported protocol 'nosuch/v1'"),
    ({"type": "python", "method": "ollama/generate", "params": {"code": "x"}}, "is not supported by python/v1"),
    ({"type": "python", "params": {}}, "missing required parameter 'code'"),
])
def test_validation_rejects(loader, task, expected):
    errors = loader.validate_workflow(loaded(task))
    assert any(expected in e for e in errors), errors


def test_supported_types_include_the_documented_ones(loader):
    assert {"python", "http", "timer", "signal", "validation", "ollama", "vllm", "file"} <= set(loader.type_to_protocol)


@pytest.mark.asyncio
async def test_transform_raises_for_unknown_type(loader):
    with pytest.raises(WorkflowValidationError, match="unsupported task type 'teleport'"):
        await loader.transform_workflow(workflow({"type": "teleport"}), "wf-1")
