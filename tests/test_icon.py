"""The Gleitzeit icon in the browser tab - the UI's pages, /favicon.ico (which
browsers ask for whatever a page says; it redirected to the login page) and
the API's docs pages (they showed FastAPI's icon). Against the running server."""

import os

import pytest
import httpx

from conftest import API_URL

pytestmark = pytest.mark.api

UI_URL = os.environ.get("GLEITZEIT_UI_URL", "http://localhost:8004")


def test_the_ui_serves_its_icon_without_a_login():
    ico = httpx.get(f"{UI_URL}/favicon.ico", timeout=10)                 # Safari: no SVG icons
    assert ico.status_code == 200 and ico.content[:4] == b"\x00\x00\x01\x00"   # an ICO file
    touch = httpx.get(f"{UI_URL}/apple-touch-icon.png", timeout=10)
    assert touch.status_code == 200 and touch.content[:8] == b"\x89PNG\r\n\x1a\n"
    login = httpx.get(f"{UI_URL}/login", timeout=10).text
    for href in ("/static/favicon.ico", "/static/gleitzeit.svg", "/static/apple-touch-icon.png"):
        assert href in login


def test_the_api_docs_show_the_icon():
    for path, kind in (("/favicon.ico", "image/x-icon"), ("/favicon.svg", "image/svg+xml"),
                       ("/apple-touch-icon.png", "image/png")):
        r = httpx.get(f"{API_URL}{path}", timeout=10)
        assert r.status_code == 200 and r.headers["Content-Type"].startswith(kind)
    for page in ("/docs", "/redoc"):
        assert 'href="/favicon.ico"' in httpx.get(f"{API_URL}{page}", timeout=10).text
    assert httpx.get(f"{API_URL}/openapi.json", timeout=10).json()["info"]["title"] == "Gleitzeit API"
