#!/bin/sh
# Install and start Gleitzeit with Docker - nothing else needed (no Python).
#
#   sh install-docker.sh [DIRECTORY]          # default: ./gleitzeit
#   curl -fsSL .../install-docker.sh | sh     # the same, piped
#
# Writes a Docker setup into DIRECTORY (Gleitzeit from PyPI, Redis, RustFS as
# the archive), starts it, waits until it is healthy and prints the URLs and
# the API token. Run it again in the same directory to start it again.
#
# Environment:
#   GLEITZEIT_VERSION   a version from PyPI (default: the latest)
#   GLEITZEIT_WHEEL     path to a locally built wheel to install instead
#   COMPOSE_PROJECT_NAME  name of the Docker Compose project (default: gleitzeit)
#
# Everything runs inside main(), called on the last line: with `curl | sh` the
# shell reads the script from stdin, and a command reading stdin (docker
# compose exec) would swallow the rest of it - the script ended silently after
# "Waiting for Gleitzeit". Docker commands also get </dev/null.
set -eu

PYTHON_IMAGE="python:3.11-slim"

say() { printf '%s\n' "$*"; }
fail() { printf 'Error: %s\n' "$*" >&2; exit 1; }

main() {
    DIR="${1:-gleitzeit}"
    VERSION="${GLEITZEIT_VERSION:-}"
    WHEEL="${GLEITZEIT_WHEEL:-}"

    command -v docker >/dev/null 2>&1 || fail "docker is not installed: https://docs.docker.com/get-docker/"
    docker compose version </dev/null >/dev/null 2>&1 || fail "docker compose is not available (Docker Compose v2 is needed)"
    docker info </dev/null >/dev/null 2>&1 || fail "the Docker daemon is not running (start Docker Desktop / the docker service)"
    if [ -n "$WHEEL" ] && [ ! -f "$WHEEL" ]; then fail "GLEITZEIT_WHEEL=$WHEEL does not exist"; fi

    mkdir -p "$DIR"
    DIR=$(cd "$DIR" && pwd)

    # 1. The setup files: written by `gleitzeit docker init` in a throwaway
    #    container, so this machine needs no Python. Existing .env and
    #    gleitzeit.yaml are kept; the other files are replaced by this version's.
    if [ -n "$WHEEL" ]; then
        mkdir -p "$DIR/wheels"
        rm -f "$DIR"/wheels/gleitzeit-*.whl
        cp "$WHEEL" "$DIR/wheels/"
        SPEC="/out/wheels/$(basename "$WHEEL")"
    elif [ -n "$VERSION" ]; then
        SPEC="gleitzeit==$VERSION"
    else
        # 0.0.9 is the first version with `gleitzeit docker init` (right after a
        # release the package index can still serve an older one for a few minutes)
        SPEC="gleitzeit>=0.0.9"
    fi
    say "==> Writing the Docker setup into $DIR ($SPEC)"
    LOG="$DIR/.install.log"
    if ! docker run --rm -v "$DIR:/out" -e SPEC="$SPEC" -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
        "$PYTHON_IMAGE" sh -c '
            set -e
            pip install --quiet --no-cache-dir --root-user-action=ignore --disable-pip-version-check "$SPEC"
            gleitzeit docker init /out --force
            chown -R "$HOST_UID:$HOST_GID" /out
        ' </dev/null >"$LOG" 2>&1; then
        cat "$LOG" >&2
        fail "writing the setup failed (output above)"
    fi
    grep -v " INFO " "$LOG" || true
    rm -f "$LOG"

    # 2. Build and start
    say "==> Building and starting (docker compose up -d --build)"
    cd "$DIR"
    docker compose up -d --build </dev/null

    # 3. Wait until the API answers
    say "==> Waiting for Gleitzeit to become healthy"
    i=0
    until docker compose exec -T gleitzeit python -c \
        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/', timeout=3)" \
        </dev/null >/dev/null 2>&1; do
        i=$((i + 1))
        if [ "$i" -ge 90 ]; then
            docker compose logs --tail 40 gleitzeit </dev/null
            fail "Gleitzeit did not become healthy within 3 minutes (logs above)"
        fi
        sleep 2
    done

    TOKEN=$(docker compose exec -T gleitzeit gleitzeit token </dev/null 2>/dev/null | tail -1)
    [ -n "$TOKEN" ] || fail "Gleitzeit is running, but reading the API token failed: docker compose exec gleitzeit gleitzeit token"

    say ""
    say "Gleitzeit is running."
    say "  UI:     http://127.0.0.1:8004   (log in with the token)"
    say "  API:    http://127.0.0.1:8000   (header X-API-Key: <token>; docs at /docs)"
    say "  Token:  $TOKEN"
    say ""
    say "  In $DIR:"
    say "    docker compose logs -f gleitzeit    # logs"
    say "    docker compose down                 # stop (data is kept)"
    say "    gleitzeit.yaml                      # configuration (then: docker compose restart gleitzeit)"
}

main "$@"
