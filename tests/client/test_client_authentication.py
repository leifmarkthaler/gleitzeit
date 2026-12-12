"""
Authentication against a running Gleitzeit: the API token (API) and the login
cookie (UI). Regression: the API accepted any X-API-Key (and logged everyone else
in automatically); the UI had no login and no CSRF protection.
"""

import aiohttp
import pytest
import websockets

from conftest import API_URL, UI_URL
from gleitzeit.client import AuthenticationError, GleitzeitClient
from gleitzeit.core.api_token import load_token

pytestmark = pytest.mark.api

PROTECTED = "/workflows/list?limit=1"


@pytest.fixture(scope="module")
def token():
    value = load_token()
    if not value:
        pytest.skip("no API token on this machine (gleitzeit serve creates it)")
    return value


async def _status(path, headers=None, base=API_URL, method="GET"):
    async with aiohttp.ClientSession() as s:
        async with s.request(method, f"{base}{path}", headers=headers or {}, allow_redirects=False) as r:
            return r.status


# ---------------------------------------------------------------- API

@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}, {"Authorization": "Bearer wrong"},
                                     {"X-API-Key": ""}])
async def test_api_rejects_missing_or_wrong_token(headers):
    assert await _status(PROTECTED, headers) == 401


async def test_api_accepts_the_token_as_header_or_bearer(token):
    assert await _status(PROTECTED, {"X-API-Key": token}) == 200
    assert await _status(PROTECTED, {"Authorization": f"Bearer {token}"}) == 200


@pytest.mark.parametrize("path", ["/workers/", "/system/config", "/tasks/x", "/health/detailed",
                                  "/workflows/x/export", "/metrics"])
async def test_every_area_is_protected(path):
    assert await _status(path) == 401


# Routes anyone may call. Everything else the API serves - including routes
# added later - must refuse a request without the token (adversarial audit A01).
# /docs, /redoc and /openapi.json describe the API without data (0.6.0: TODO).
PUBLIC_ROUTES = {"/", "/health/", "/health/ready", "/health/live", "/docs", "/redoc",
                 "/openapi.json", "/favicon.ico", "/favicon.svg", "/apple-touch-icon.png"}


def _all_routes():
    import re
    from fastapi.routing import APIRoute
    from gleitzeit.api.main import app
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path not in PUBLIC_ROUTES:
            path = re.sub(r"\{[^}]+\}", "x", route.path)
            for method in sorted(route.methods):
                yield method, path


@pytest.mark.parametrize("method,path", list(_all_routes()))
async def test_every_route_but_the_public_ones_needs_the_token(method, path):
    for headers in ({}, {"X-API-Key": "wrong"}):
        assert await _status(path, headers, method=method) == 401, (method, path, headers)


@pytest.mark.parametrize("path", ["/health/", "/health/ready", "/health/live"])
async def test_health_probes_are_public(path):
    assert await _status(path) == 200


async def test_websocket_needs_the_token(token):
    ws_url = API_URL.replace("http", "ws", 1) + "/ws/events"
    with pytest.raises(Exception):
        async with websockets.connect(ws_url) as ws:
            await ws.recv()
    async with websockets.connect(ws_url, additional_headers={"X-API-Key": token}) as ws:
        assert '"connected"' in await ws.recv()


async def test_client_finds_the_token_itself():
    async with GleitzeitClient(API_URL) as client:
        assert client.api_key
        await client.list_workflows(limit=1)


async def test_client_with_wrong_token_fails_clearly():
    async with GleitzeitClient(API_URL, api_key="wrong") as client:
        with pytest.raises(AuthenticationError, match="gleitzeit token"):
            await client.list_workflows(limit=1)


# ---------------------------------------------------------------- UI

@pytest.fixture
async def ui_session(token):
    """An aiohttp session logged in to the UI."""
    jar = aiohttp.CookieJar(unsafe=True)   # cookies for an IP host like 127.0.0.1
    async with aiohttp.ClientSession(cookie_jar=jar) as s:
        async with s.post(f"{UI_URL}/login", data={"token": token, "next": "/workflows"},
                          headers={"Origin": UI_URL}, allow_redirects=False) as r:
            assert r.status == 303 and r.headers["Location"] == "/workflows"
            cookie = r.cookies["gleitzeit_session"]
            assert cookie["httponly"] and cookie["samesite"].lower() == "strict"
            assert cookie.value != token          # the token itself never goes to the browser
        yield s


@pytest.mark.ui
async def test_ui_pages_redirect_to_login():
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{UI_URL}/workflows", allow_redirects=False) as r:
            assert r.status == 303 and r.headers["Location"].startswith("/login?next=/workflows")
        async with s.get(f"{UI_URL}/api/workflows/list") as r:
            assert r.status == 401
        async with s.get(f"{UI_URL}/static/css/main.css") as r:
            assert r.status == 200


@pytest.mark.ui
async def test_ui_wrong_token_is_rejected():
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{UI_URL}/login", data={"token": "wrong"}, headers={"Origin": UI_URL},
                          allow_redirects=False) as r:
            assert r.status == 303 and "error=1" in r.headers["Location"]
            assert "gleitzeit_session" not in r.cookies


@pytest.mark.ui
async def test_ui_login_gives_access(ui_session):
    async with ui_session.get(f"{UI_URL}/workflows") as r:
        assert r.status == 200 and "Log out" in await r.text()
    async with ui_session.get(f"{UI_URL}/api/workflows/list?limit=1") as r:
        assert r.status == 200


@pytest.mark.ui
@pytest.mark.parametrize("origin", [None, "http://evil.example"])
async def test_ui_refuses_cross_site_changes(ui_session, origin):
    headers = {"Origin": origin} if origin else {}
    async with ui_session.post(f"{UI_URL}/api/workflows/nope/cancel", headers=headers) as r:
        assert r.status == 403


@pytest.mark.ui
async def test_ui_same_origin_changes_pass(ui_session):
    async with ui_session.post(f"{UI_URL}/api/workflows/nope/retry", headers={"Origin": UI_URL}) as r:
        assert r.status == 404          # reached the API: unknown workflow


@pytest.mark.ui
async def test_ui_login_redirect_stays_local(token):
    async with aiohttp.ClientSession() as s:
        # browsers read `/\\` as `//`: never a Location another host can be read from
        # (adversarial audit, UI - the backslash arrives percent-encoded: a local path)
        for target in ("//evil.example/x", "/\\evil.example/x", "/\t/evil.example", "https://evil.example"):
            async with s.post(f"{UI_URL}/login", data={"token": token, "next": target},
                              headers={"Origin": UI_URL}, allow_redirects=False) as r:
                location = r.headers["Location"]
                assert location.startswith("/") and location[1:2] not in ("/", "\\", "\t"), (target, location)
        async with s.post(f"{UI_URL}/login", data={"token": token, "next": "/runs?x=1"},
                          headers={"Origin": UI_URL}, allow_redirects=False) as r:
            assert r.headers["Location"] == "/runs?x=1"


@pytest.mark.ui
async def test_ui_event_relay(ui_session):
    cookie = ui_session.cookie_jar.filter_cookies(UI_URL)["gleitzeit_session"].value
    ws_url = UI_URL.replace("http", "ws", 1) + "/ws/events"
    headers = {"Cookie": f"gleitzeit_session={cookie}", "Origin": UI_URL}
    async with websockets.connect(ws_url, additional_headers=headers) as ws:
        assert '"connected"' in await ws.recv()     # relayed from the API
    with pytest.raises(Exception):                   # no cookie: refused
        async with websockets.connect(ws_url, additional_headers={"Origin": UI_URL}) as ws:
            await ws.recv()
