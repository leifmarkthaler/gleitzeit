"""The client's check whether a run or task has ended (used by its waits when
no event reaches them). No server needed."""

import pytest

from gleitzeit.client.mixins.websocket_mixin import WebSocketMixin


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled", "skipped", "blocked"])
@pytest.mark.asyncio
async def test_a_task_that_already_ended_is_reported(status):
    """wait_for_task_ws' check of a task's state: every final status ends the
    wait (cancelled, skipped and blocked did not)."""

    class Client(WebSocketMixin):
        async def get_workflow_tasks(self, workflow_id):
            return [{"task_id": "other", "status": "running"},
                    {"task_id": "t1", "status": status, "error": "why", "result": 1}]

    event = await Client()._task_final_event("t1", "wf")
    assert event["event_type"] == f"task:{status}" and event["data"]["already_completed"]
    assert await Client()._task_final_event("other", "wf") is None


@pytest.mark.parametrize("status,event_type", [
    ("completed_with_failures", "workflow:completed"), ("cancelled", "workflow:cancelled"),
    ("failed", "workflow:failed"), ("running", None)])
@pytest.mark.asyncio
async def test_a_run_that_ended_is_reported(status, event_type):
    from types import SimpleNamespace

    class Client(WebSocketMixin):
        async def get_workflow_status(self, workflow_id):
            return SimpleNamespace(status=status, completed_at=None, error="why")

    event = await Client()._workflow_final_event("wf")
    assert (event and event["event_type"]) == event_type
