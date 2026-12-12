#!/bin/sh
# Make a historical archive fixture with a RELEASED Gleitzeit image (not the
# current code): a private network, its own Redis, the archive in a host
# folder. The fixture is what that version wrote - checked in unchanged.
#
#   tests/fixtures/archives/make_fixture.sh 0.5.6 schema1      # seal schema 1
#   tests/fixtures/archives/make_fixture.sh 0.5.8 schema2      # seal schema 2
#
# Needs the image gleitzeit:<version> (built from the released wheel by the
# release process) and redis:7-alpine.
set -eu
V="$1"; NAME="$2"
OUT="$(cd "$(dirname "$0")" && pwd)/$NAME"
N="gz-fixture-$(echo "$V" | tr . -)"
PORT="${FIXTURE_PORT:-8790}"
TOKEN="fixture-token-not-secret"
RUN="fixture-$NAME"
rm -rf "$OUT"; mkdir -p "$OUT/archive"; chmod 777 "$OUT/archive"
cleanup() { docker rm -f "$N-gz" "$N-redis" >/dev/null 2>&1 || true; docker network rm "$N" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup
docker network create "$N" >/dev/null
docker run -d --name "$N-redis" --network "$N" --label gleitzeit-fixture=1 redis:7-alpine >/dev/null
docker run -d --name "$N-gz" --network "$N" --label gleitzeit-fixture=1 -p "127.0.0.1:$PORT:8000" \
  -e REDIS_URL="redis://$N-redis:6379" -e GLEITZEIT_API_TOKEN="$TOKEN" \
  -e GLEITZEIT_ARCHIVE_BACKEND=filesystem -e GLEITZEIT_ARCHIVE_PATH=/archive \
  -v "$OUT/archive:/archive" "gleitzeit:$V" >/dev/null
api() { curl -sf -H "X-API-Key: $TOKEN" -H "Content-Type: application/json" "$@"; }
for i in $(seq 1 60); do api "http://127.0.0.1:$PORT/health/" >/dev/null 2>&1 && break; sleep 1; done
# a run with a dependency and a large value (a blob), with a chosen id
api -X POST "http://127.0.0.1:$PORT/workflows/submit" -d "{\"workflow_id\": \"$RUN\", \"workflow\": {
  \"name\": \"fixture $NAME\", \"tasks\": [
    {\"name\": \"make\", \"type\": \"python\", \"params\": {\"code\": \"result = {'text': 'x' * 70000, 'n': 1}\"}},
    {\"name\": \"use\", \"type\": \"python\", \"depends_on\": [\"make\"],
     \"params\": {\"code\": \"result = inputs['make']['n'] + 1\"}}]}}" >/dev/null
for i in $(seq 1 120); do
  S=$(api "http://127.0.0.1:$PORT/workflows/$RUN" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('status') or (d.get('state') or {}).get('status',''))" 2>/dev/null || true)
  [ "$S" = "completed" ] && break; sleep 1
done
[ "$S" = "completed" ] || { echo "run did not complete: $S"; docker logs "$N-gz" | tail -20; exit 1; }
for i in $(seq 1 120); do                       # sealed (and anchored) before it is archived
  E=$(api "http://127.0.0.1:$PORT/workflows/$RUN/history?verify=true" | python3 -c "import json,sys; e=json.load(sys.stdin).get('evidence') or {}; print(e.get('state',''))" 2>/dev/null || true)
  case "$E" in anchored|verified) break;; esac; sleep 1
done
api -X POST "http://127.0.0.1:$PORT/workflows/$RUN/archive" > "$OUT/archive-response.json"
docker exec "$N-gz" gleitzeit --version > "$OUT/VERSION" 2>/dev/null || echo "$V" > "$OUT/VERSION"
echo "made by gleitzeit:$V ($(cat "$OUT/VERSION")) on $(date -u +%Y-%m-%dT%H:%M:%SZ); run $RUN" > "$OUT/MADE_BY"
find "$OUT/archive" -type f | sed "s|$OUT/||" | sort
