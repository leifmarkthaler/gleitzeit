"""Every entry point is tested and documented - taken from the code, so a new
one without a test or a reference entry fails here, when it is built, not at
release time (docs/README.md; found 2026-12-09: `gleitzeit workflow archive`
went through 0.5.4 without a line in docs/cli.md).

- client: every public method is called by a test and listed in
  docs/CLIENT_GUIDE.md; so is every function the client package exports
  (CLIENT_FUNCTIONS);
- CLI: every command is invoked by a test; it and its options are in
  docs/cli.md;
- API: every route is in docs/api.md.

"Called" and "listed" are checked by name - whether the test checks the right
thing, and the text says the right thing, is for review."""

import ast
import re
from pathlib import Path

import click

import gleitzeit
from gleitzeit.cli.main import cli

PKG = Path(gleitzeit.__file__).parent
ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
TESTS = Path(__file__).resolve().parent
TEST_FILES = [p for p in sorted(TESTS.rglob("test_*.py")) if p.name != "test_surface.py"]
TEST_TEXT = "\n".join(p.read_text() for p in TEST_FILES)

# Not for users or not testable here - with the reason. Keep this short.
CLIENT_NOT_PUBLIC = {
    "initialize": "internal: called by connect()",
    "shutdown": "internal: called by close()",
}
CLI_NOT_INVOKED = {
    "serve": "starts the whole system - the test suite runs against one (CI starts it)",
    "stop": "stops the server the suite runs against",
    "docker init": "tested as a function (test_docker_init.py), writes into a folder",
}
CLI_OPTIONS_UNDOCUMENTED = {"--help"}


def _client_methods():
    """Public async methods of the client classes (not nested helpers)."""
    found = {}
    for path in sorted((PKG / "client").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.AsyncFunctionDef) and not item.name.startswith("_"):
                        found[item.name] = path.name
    return found


def _commands(group=cli, prefix=()):
    for name, cmd in sorted(group.commands.items()):
        if getattr(cmd, "hidden", False):
            continue
        path = prefix + (name,)
        yield " ".join(path), cmd
        if isinstance(cmd, click.Group):
            yield from _commands(cmd, path)


def _leaf_commands():
    return [(p, c) for p, c in _commands() if not isinstance(c, click.Group)]


def _routes():
    from gleitzeit.api.main import app
    out = []
    for route in app.routes:
        methods = getattr(route, "methods", None) or set()
        path = getattr(route, "path", "")
        if not path or path.startswith(("/docs", "/redoc", "/openapi")) or path in ("/", "/favicon.ico"):
            continue
        if getattr(route, "include_in_schema", True) is False:
            continue
        for m in sorted(methods - {"HEAD", "OPTIONS"}):
            out.append((m, path))
    return out


def _norm(path):
    """`{workflow_id}`, `{id}`, `{a}`: one placeholder - docs name them freely."""
    return re.sub(r"\{[^}]*\}", "{}", path).rstrip("/")


# --------------------------------------------------------------------------- client

def test_every_public_client_method_is_called_by_a_test():
    missing = [m for m in _client_methods() if m not in CLIENT_NOT_PUBLIC
               and not re.search(rf"\.{m}\(", TEST_TEXT)]
    assert not missing, f"client methods no test calls: {missing}"


def test_every_public_client_method_is_in_the_client_guide():
    guide = (DOCS / "CLIENT_GUIDE.md").read_text()
    missing = [m for m in _client_methods() if m not in CLIENT_NOT_PUBLIC
               and not re.search(rf"[`.]{m}\(", guide)]            # `name(...)` or `client.name()`
    assert not missing, f"client methods not in docs/CLIENT_GUIDE.md: {missing}"


# Functions (not methods) the client package exports for users - with what they are. Keep it short.
CLIENT_FUNCTIONS = {
    "find_token": "the read-only lookup of the API token: (token, source) - core/api_token.py",
}


def test_every_public_client_function_is_exported_called_and_in_the_client_guide():
    import inspect
    import gleitzeit.client as client
    guide = (DOCS / "CLIENT_GUIDE.md").read_text()
    exported = {n for n in client.__all__ if inspect.isfunction(getattr(client, n, None))}
    problems = [f"{n}: exported but not in CLIENT_FUNCTIONS" for n in sorted(exported - set(CLIENT_FUNCTIONS))]
    for name in CLIENT_FUNCTIONS:
        if name not in exported:
            problems.append(f"{name}: not a function in gleitzeit.client.__all__")
        if not re.search(rf"\b{name}\(", TEST_TEXT):
            problems.append(f"{name}: no test calls it")
        if not re.search(rf"`{name}\(", guide):
            problems.append(f"{name}: not in docs/CLIENT_GUIDE.md")
    assert not problems, problems


# --------------------------------------------------------------------------- CLI

def _invoked(path):
    """A test invokes the command: its words as consecutive string arguments
    ("workflow", "archive"), or the last word through a helper that adds the
    group (cli("list") in test_cli.py - the group named in the same file), or
    on a command line (`gleitzeit workflow archive`)."""
    words = path.split()
    seq = r",\s*".join(rf"[\"']{re.escape(w)}[\"']" for w in words)
    if re.search(seq, TEST_TEXT) or f"gleitzeit {path}" in TEST_TEXT:
        return True
    if len(words) > 1:
        for p in TEST_FILES:
            text = p.read_text()
            if re.search(rf"[\"']{re.escape(words[0])}[\"'], \*args", text) and \
                    re.search(rf"\w+\([\"']{re.escape(words[-1])}[\"']", text):
                return True
    return False


def test_every_cli_command_is_invoked_by_a_test():
    missing = [p for p, _ in _leaf_commands() if p not in CLI_NOT_INVOKED and not _invoked(p)]
    assert not missing, f"CLI commands no test invokes: {missing}"


def test_every_cli_command_and_option_is_in_the_cli_reference():
    ref = (DOCS / "cli.md").read_text()
    missing = []
    for path, cmd in _commands():
        if path not in ref:
            missing.append(path)
            continue
        for param in cmd.params:
            if isinstance(param, click.Option) and not param.hidden:     # hidden: not for users
                longs = [o for o in param.opts if o.startswith("--")] or param.opts
                if not any(o in ref for o in longs) and not set(longs) & CLI_OPTIONS_UNDOCUMENTED:
                    missing.append(f"{path} {longs[0]}")
    assert not missing, f"not in docs/cli.md: {missing}"


# --------------------------------------------------------------------------- API

def test_every_api_route_is_in_the_api_reference():
    ref = (DOCS / "api.md").read_text()
    documented = {(m, _norm(p)) for m, p in re.findall(r"`(GET|POST|PUT|PATCH|DELETE) (/[^`?\s]*)", ref)}
    missing = [f"{m} {p}" for m, p in _routes() if (m, _norm(p)) not in documented]
    assert not missing, f"API routes not in docs/api.md: {missing}"


def test_the_exceptions_are_still_real():
    """An exception for something that no longer exists is removed, not kept."""
    commands = {p for p, _ in _commands()}
    assert set(CLI_NOT_INVOKED) <= commands, set(CLI_NOT_INVOKED) - commands
    assert set(CLIENT_NOT_PUBLIC) <= set(_client_methods())


def test_the_guard_itself_can_fail():
    """The checks above would miss nothing only if they can say no."""
    assert not _invoked("workflow does-not-exist")
    assert not re.search(r"\.no_such_method_0\(", TEST_TEXT)
    assert ("GET", _norm("/workflows/{x}/nothing")) not in {
        (m, _norm(p)) for m, p in re.findall(r"`(GET|POST|PUT|PATCH|DELETE) (/[^`?\s]*)", (DOCS / "api.md").read_text())}
