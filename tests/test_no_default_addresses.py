"""No test reaches the host's own Gleitzeit (S10): the literal default addresses
of Redis (6379), the API (8000) and the UI (8004) on localhost appear in src/ and
tests/ only where listed below - each entry says why that occurrence is safe and
how many there are, so a new one fails here until it is justified.

Tests take their addresses from conftest (TEST_REDIS_URL, API_URL, UI_URL):
a designated test Redis, and a port nothing listens on when no server is named."""

import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATTERN = re.compile(r"(?:localhost|127\.0\.0\.1):(?:6379|8000|8004)\b")

# path -> (occurrences, why they are safe)
ALLOWED = {
    # --- product defaults: what a user's own installation listens on --------
    "src/gleitzeit/cli/main.py": (15, "CLI option defaults (--redis-url, --api-url) and the `token` help text: "
                                      "the product's documented defaults, overridable by REDIS_URL / GLEITZEIT_API_URL"),
    "src/gleitzeit/cli/serve_unified.py": (2, "serve's Redis default when neither --redis-url nor REDIS_URL is given"),
    "src/gleitzeit/cli/clean_command.py": (1, "the clean command's --redis-url default"),
    "src/gleitzeit/cli/stop_command.py": (2, "the stop command's --redis-url default"),
    "src/gleitzeit/cli/docker_command.py": (4, "printed addresses of the user's own Docker installation"),
    "src/gleitzeit/client/base.py": (1, "the client's default API when GLEITZEIT_API_URL is not set"),
    "src/gleitzeit/client/client.py": (1, "docstring of that default"),
    "src/gleitzeit/builder.py": (1, "the builder's client default (same as the client's)"),
    "src/gleitzeit/core/async_process_manager.py": (2, "the worker processes' Redis default; a comment"),
    "src/gleitzeit/workers/runner.py": (2, "a worker started by hand: its --redis-url default"),
    "src/gleitzeit/workers/loki_exporter_worker.py": (1, "the exporter's --redis-url default"),
    "src/gleitzeit/workers/redis_monitor_worker.py": (1, "usage line in the module docstring"),
    "src/gleitzeit/api/routes/system.py": (2, "the API's own Redis when neither REDIS_URL nor the config names one"),
    "src/gleitzeit/api/routes/workflows.py": (2, "a placeholder URL for a component that never connects (transform/validate)"),
    "src/gleitzeit/api/services/event_broadcaster.py": (1, "an example in a docstring"),
    "src/gleitzeit/handlers/python.py": (1, "a comment explaining why task code is given GLEITZEIT_API_URL"),
    "src/gleitzeit/deploy/docker/Dockerfile": (1, "the container's health check of itself (inside the container)"),
    "src/gleitzeit/deploy/docker/docker-compose.yml": (4, "the compose file's published ports and its header comment"),
    "src/gleitzeit/deploy/docker/README.md": (2, "the Docker installation's addresses, documented"),
    # --- tests: strings only, nothing connects -------------------------------
    "tests/test_secrets_and_paths.py": (4, "URL redaction of a string - nothing connects"),
    "tests/test_redis_url.py": (2, "configuration parsing of a string - nothing connects"),
    "tests/test_wait_through_restart.py": (1, "a quoted error message in the docstring"),
    "tests/test_serve_startup.py": (1, "a docstring describing the bug this test prevents"),
    "tests/test_no_default_addresses.py": (0, "this file (its pattern is built so it does not match itself)"),
    "tests/client/README.md": (2, "instructions for running the client examples against one's own server"),
    # --- where tests choose their addresses ---------------------------------
    "conftest.py": (4, "REDIS_URL's default - every test that needs Redis is skipped (or fails with "
                       "GLEITZEIT_REQUIRE_TEST_REDIS=1) unless that Redis carries the test designation; "
                       "the rest are comments on the S10 incident"),
    "scripts/test_stack.sh": (4, "addresses inside the test container (no ports published): its own serve"),
    # --- operator scripts: run by hand against one's own installation --------
    "scripts/install-docker.sh": (3, "the installer's health check and printed addresses of what it installed"),
    "scripts/cleanup_orphaned_data.py": (3, "an operator tool's --redis-url default (and its help text)"),
    "scripts/clean_test_runs.py": (1, "an operator tool's --api-url default after GLEITZEIT_API_URL"),
    "scripts/bench_map.py": (1, "a benchmark of one's own `gleitzeit serve`: REDIS_URL's default"),
}


SKIP = ("__pycache__", ".egg-info", "node_modules", ".pytest_cache")


def occurrences() -> Counter:
    """Every text file under src/, tests/ and scripts/, and conftest.py (no git
    needed: the test container has none); build output skipped."""
    paths = [ROOT / "conftest.py"]
    for top in ("src", "tests", "scripts"):
        paths += [p for p in (ROOT / top).rglob("*") if p.is_file() and not any(x in str(p) for x in SKIP)]
    found = Counter()
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        n = len(PATTERN.findall(text))
        if n:
            found[str(path.relative_to(ROOT))] = n
    return found


def test_no_unlisted_default_address():
    found = occurrences()
    unexpected = {f: n for f, n in found.items() if f not in ALLOWED or n > ALLOWED[f][0]}
    assert not unexpected, ("default host addresses (Redis 6379, API 8000, UI 8004) where none is allowed - "
                            "take TEST_REDIS_URL / API_URL / UI_URL from conftest, or justify it in ALLOWED: "
                            f"{unexpected}")


def test_every_allowed_entry_is_justified_and_current():
    found = occurrences()
    for name, (count, why) in ALLOWED.items():
        assert len(why) > 15, f"{name}: say why it is safe"
        if (ROOT / name).exists():                    # scripts/ is not in the test container
            assert found.get(name, 0) == count, f"{name}: {found.get(name, 0)} occurrences, the list says {count}"


def test_the_test_api_and_ui_defaults_reach_nothing():
    text = (ROOT / "conftest.py").read_text()
    for name in ("API_URL", "UI_URL"):
        line = next(l for l in text.splitlines() if l.startswith(f"{name} = "))
        assert not PATTERN.search(line) and "127.0.0.1:9" in line, line
