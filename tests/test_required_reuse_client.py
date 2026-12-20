"""The client never turns a protected replay into an ordinary one.

`replay_workflow(require_reuse=...)` checks the names itself, then asks the server whether it
supports required reuse (GET /system/features) - before it sends the replay. A server without the
feature (an older one: 404, or a list without it) gets no replay request at all; a server that
answers the replay without confirming the requirement is reported as an error naming the run.
A local stand-in server - no Gleitzeit, no services.
"""

import asyncio

import pytest
from aiohttp import web

from gleitzeit.client import GleitzeitClient
from gleitzeit.core import required_reuse


class StandIn:
    def __init__(self, features=None, echo=True):
        self.features, self.echo = features, echo
        self.replays = []

    async def start(self):
        app = web.Application()
        app.router.add_get("/system/features", self.features_)
        app.router.add_post("/workflows/{wf}/replay", self.replay)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def features_(self, request):
        if self.features is None:
            return web.json_response({"detail": "Not Found"}, status=404)
        return web.json_response({"features": self.features})

    async def replay(self, request):
        body = await request.json()
        self.replays.append(body)
        answer = {"workflow_id": "workflow-new", "replay_of": request.match_info["wf"], "status": "submitted"}
        if self.echo and "require_reuse" in body:
            answer["require_reuse"] = body["require_reuse"]
        return web.json_response(answer)


def _call(server, **kwargs):
    async def go():
        url = await server.start()
        try:
            async with GleitzeitClient(url) as c:
                return await c.replay_workflow("workflow-old", **kwargs)
        finally:
            await server.runner.cleanup()
    return asyncio.run(go())


@pytest.mark.parametrize("features", [None, [], ["something.else"]])
def test_an_unsupporting_server_gets_no_replay_request(features):
    server = StandIn(features=features)
    with pytest.raises(required_reuse.Unsupported, match="nothing was submitted"):
        _call(server, require_reuse=["choice_model#1"])
    assert server.replays == []


@pytest.mark.parametrize("bad", ["choice_model#1", [], [1], ["a", "a"], [""]])
def test_malformed_names_are_refused_before_any_request(bad):
    server = StandIn(features=[required_reuse.FEATURE])
    with pytest.raises(ValueError):
        _call(server, require_reuse=bad)
    assert server.replays == []


def test_a_supporting_server_receives_the_names_as_given():
    server = StandIn(features=[required_reuse.FEATURE])
    answer = _call(server, require_reuse=["choice_model#1", "setup"])
    assert server.replays == [{"require_reuse": ["choice_model#1", "setup"]}]
    assert answer["require_reuse"] == ["choice_model#1", "setup"]


def test_an_answer_that_does_not_confirm_the_requirement_is_an_error_naming_the_run():
    server = StandIn(features=[required_reuse.FEATURE], echo=False)
    with pytest.raises(required_reuse.Unsupported, match="workflow-new"):
        _call(server, require_reuse=["choice_model#1"])


def test_an_ordinary_replay_does_not_ask_for_features():
    server = StandIn(features=None)                             # an older server: still fine without it
    answer = _call(server)
    assert server.replays == [{}] and "require_reuse" not in answer
