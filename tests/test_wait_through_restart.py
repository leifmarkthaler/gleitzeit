"""Waiting for a run rides out a server that is away for a while (restarted):
the run goes on in the server, so the wait should too. A script waiting with
`.run()` died with "Cannot connect to host localhost:8000" while the server
restarted - the run completed without it."""

import asyncio
from types import SimpleNamespace

import aiohttp
import pytest

from gleitzeit.client import GleitzeitClient


def refused():
    key = SimpleNamespace(host="localhost", port=8000, is_ssl=False, ssl=None)
    return aiohttp.ClientConnectorError(key, OSError(61, "Connection refused"))


def http_error(status):
    return aiohttp.ClientResponseError(request_info=None, history=(), status=status, message="x")


def client_answering(*answers):
    """A client whose status calls give these answers in turn (an exception is raised)."""
    c = GleitzeitClient("http://localhost:1")
    queue = list(answers)

    async def status(workflow_id):
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, BaseException):
            raise answer
        return SimpleNamespace(status=answer)
    c.get_workflow_status = status
    return c


@pytest.mark.asyncio
async def test_the_wait_goes_on_while_the_server_restarts():
    c = client_answering("running", refused(), refused(), http_error(502), asyncio.TimeoutError(),
                         "running", "completed")
    status = await c.wait_for_workflow("wf", timeout=30, poll_interval=0)
    assert status.status == "completed"


@pytest.mark.asyncio
async def test_an_answer_about_the_run_still_ends_the_wait():
    c = client_answering("running", http_error(404))
    with pytest.raises(aiohttp.ClientResponseError):
        await c.wait_for_workflow("wf", timeout=30, poll_interval=0)


@pytest.mark.asyncio
async def test_it_gives_up_on_a_server_that_stays_away():
    c = client_answering(refused())
    with pytest.raises(ConnectionError, match="may still be going on"):
        await c.wait_for_workflow("wf", poll_interval=0.01, unreachable_timeout=0.05)
    # with a timeout, the timeout decides
    c = client_answering(refused())
    with pytest.raises(TimeoutError):
        await c.wait_for_workflow("wf", timeout=0.05, poll_interval=0.01)
