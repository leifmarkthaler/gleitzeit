"""The client never turns a protected replay into an ordinary one.

`replay_workflow(require_reuse=...)` checks the names itself, asks the server whether it supports
required reuse (GET /system/features), and sends the replay to POST /workflows/{id}/replay/protected
- an endpoint an older server does not have, so it creates nothing there, even when the feature
answer came from a newer process. It never falls back to the ordinary replay endpoint. A server
that answers without confirming the names is reported as an error naming the run; refused names
reach the caller with their reasons. A local stand-in server - no Gleitzeit, no services.
"""

import asyncio

import pytest
from aiohttp import web

from gleitzeit.client import GleitzeitClient
from gleitzeit.core import required_reuse


class StandIn:
    def __init__(self, features=None, echo=True, protected=True, refuse=None):
        self.features, self.echo, self.protected, self.refuse = features, echo, protected, refuse
        self.replays, self.ordinary = [], []

    async def start(self):
        app = web.Application()
        app.router.add_get("/system/features", self.features_)
        app.router.add_post("/workflows/{wf}/replay", self.ordinary_replay)
        if self.protected:                       # an older server has no such endpoint: 404
            app.router.add_post("/workflows/{wf}/replay/protected", self.replay)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def features_(self, request):
        if self.features is None:
            return web.json_response({"detail": "Not Found"}, status=404)
        return web.json_response({"features": self.features})

    async def ordinary_replay(self, request):
        body = await request.json()
        self.ordinary.append(body)
        return web.json_response({"workflow_id": "workflow-ordinary", "status": "submitted"})

    async def replay(self, request):
        body = await request.json()
        self.replays.append(body)
        if self.refuse:
            return web.json_response({"detail": {"message": "Required reuse cannot be held - nothing was "
                                                            "submitted", "refused": self.refuse}}, status=422)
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
    assert server.ordinary == [{}] and server.replays == [] and "require_reuse" not in answer


def test_a_protected_replay_never_goes_to_the_ordinary_endpoint():
    server = StandIn(features=[required_reuse.FEATURE])
    _call(server, require_reuse=["choice_model#1"])
    assert server.ordinary == [] and len(server.replays) == 1


def test_a_positive_feature_answer_from_a_newer_process_then_an_older_replay_endpoint_creates_nothing():
    """GET answered by a server that has the feature, POST by one that has not."""
    server = StandIn(features=[required_reuse.FEATURE], protected=False)
    with pytest.raises(required_reuse.Unsupported, match="nothing was submitted"):
        _call(server, require_reuse=["choice_model#1"])
    assert server.replays == [] and server.ordinary == []


def test_refused_names_reach_the_caller_with_their_reasons():
    import aiohttp
    server = StandIn(features=[required_reuse.FEATURE],
                     refuse={"pick_model[0]": "the original has no instance of that name"})
    with pytest.raises(aiohttp.ClientResponseError) as caught:
        _call(server, require_reuse=["pick_model[0]"])
    assert caught.value.status == 422
    assert "pick_model[0]: the original has no instance of that name" in caught.value.message


def test_the_list_sent_is_the_list_checked():
    class Shifting(list):
        def __iter__(self):
            return iter(["choice_model#1"])
    server = StandIn(features=[required_reuse.FEATURE])
    with pytest.raises(ValueError):
        _call(server, require_reuse=Shifting(["different"]))
    assert server.replays == []
