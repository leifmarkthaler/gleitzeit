"""Every /api/... address the UI's pages and scripts fetch has a route of its own
in the UI server - and is not swallowed by a parameter route
(/api/workflows/list must not land in /api/workflows/{workflow_id})."""

import re
from pathlib import Path

from starlette.routing import Match

import gleitzeit.ui.api.app as ui_app
from gleitzeit.ui.api.app import app

UI = Path(ui_app.__file__).parents[1]                # gleitzeit/ui of the package in use - also an installed wheel
CALL = re.compile(r"""fetch\(\s*[`'"](/api/[^`'"?]*)""")


def called_paths():
    paths = set()
    for f in list(UI.rglob("*.html")) + list(UI.rglob("*.js")):
        for path in CALL.findall(f.read_text()):
            # ${...} in a template string stands for one path segment
            paths.add(re.sub(r"\$\{[^}]*\}", "X", path).rstrip("/"))
    return sorted(paths)


def route_for(path, method="GET"):
    scope = {"type": "http", "path": path, "method": method}
    for route in app.routes:
        match, _ = route.matches(scope)
        if match != Match.NONE:
            return route
    return None


def test_the_ui_calls_are_found():
    assert "/api/workflows/list" in called_paths()


def test_every_api_address_the_ui_calls_has_a_route():
    missing = [p for p in called_paths() if not route_for(p) and not route_for(p, "POST") and not route_for(p, "DELETE")]
    assert not missing, f"UI calls without a route: {missing}"


def test_literal_routes_are_not_swallowed_by_parameter_routes():
    for path in ("/api/workflows/list",):
        assert "{" not in route_for(path).path, route_for(path).path


def test_static_files_are_versioned_by_their_content():
    """A changed script gets a new URL - a hand-written `app.js?v=17` that was
    not raised left a new page with an old script ("Can't find variable")."""
    import re
    from pathlib import Path
    import gleitzeit.ui.api.app as ui_app
    templates = Path(ui_app.__file__).parents[1] / "templates"
    by_hand = [f"{p.name}: {m}" for p in templates.rglob("*.html")
               for m in re.findall(r'/static/[^"\']+\?v=[^"\']+', p.read_text())]
    assert by_hand == []
    url = ui_app.asset("js/app.js")
    assert re.fullmatch(r"/static/js/app\.js\?v=[0-9a-f]{12}", url)
    assert ui_app.asset("js/app.js") == url                    # the same file, the same URL
