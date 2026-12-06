"""The API's event WebSocket (api/routes/websocket.py): a client closing is
normal - it was logged as an ERROR every time a browser tab closed ("Error
processing WebSocket message: (1000, '')"); a message that is not JSON is
answered, the connection stays."""

import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gleitzeit.api.routes import websocket as ws


class _Broadcaster:
    def __init__(self):
        self.clients = []

    async def add_client(self, websocket, filters):
        self.clients.append(websocket)

    async def update_filters(self, websocket, filters):
        pass

    async def remove_client(self, websocket):
        self.clients.remove(websocket)


@pytest.fixture
def client(monkeypatch):
    broadcaster = _Broadcaster()
    monkeypatch.setattr(ws, "websocket_authorized", lambda websocket: True)
    monkeypatch.setattr(ws, "get_broadcaster", lambda: broadcaster)
    app = FastAPI()
    app.include_router(ws.router)
    with TestClient(app) as c:
        c.broadcaster = broadcaster
        yield c


def errors(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


def test_a_client_closing_is_not_an_error(client, caplog):
    caplog.set_level(logging.DEBUG, logger=ws.__name__)
    with client.websocket_connect("/ws/events") as conn:
        assert conn.receive_json()["type"] == "connected"
        conn.send_json({"action": "ping"})
        assert conn.receive_json() == {"type": "pong"}
    assert errors(caplog) == []
    assert client.broadcaster.clients == []                    # removed when it closed


def test_a_message_that_is_not_json_is_answered_and_the_connection_stays(client, caplog):
    with client.websocket_connect("/ws/events") as conn:
        conn.receive_json()
        conn.send_text("not json")
        assert conn.receive_json() == {"type": "error", "message": "messages must be JSON"}
        conn.send_json(["a", "list"])
        assert conn.receive_json()["type"] == "error"
        conn.send_json({"action": "ping"})
        assert conn.receive_json() == {"type": "pong"}         # still open
    assert errors(caplog) == []
