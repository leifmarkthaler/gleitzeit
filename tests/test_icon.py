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
    r = httpx.get(f"{UI_URL}/favicon.ico", timeout=10, follow_redirects=True)
    assert r.status_code == 200 and r.headers["Content-Type"].startswith("image/svg+xml")
    assert b'aria-label="gleitzeit"' in r.content
    login = httpx.get(f"{UI_URL}/login", timeout=10).text
    assert 'rel="icon"' in login and "/static/gleitzeit.svg" in login


def test_the_api_docs_show_the_icon():
    for path in ("/favicon.ico", "/favicon.svg"):
        r = httpx.get(f"{API_URL}{path}", timeout=10)
        assert r.status_code == 200 and r.headers["Content-Type"].startswith("image/svg+xml")
    for page in ("/docs", "/redoc"):
        assert 'href="/favicon.svg"' in httpx.get(f"{API_URL}{page}", timeout=10).text
    assert httpx.get(f"{API_URL}/openapi.json", timeout=10).json()["info"]["title"] == "Gleitzeit API"
