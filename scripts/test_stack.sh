#!/bin/sh
# Run the test suite against a Gleitzeit of its own, in Docker - never against
# a developer's Redis or server:
#
#   scripts/test_stack.sh                       # the whole suite (-n 4)
#   scripts/test_stack.sh tests/test_x.py -k name
#   TEST_STACK_S3=1 scripts/test_stack.sh       # also an S3 archive store (RustFS) for the S3 tests
#   GLEITZEIT_CRASH_TESTS=1 scripts/test_stack.sh -n 0 tests/test_crash_recovery.py
#
# What it starts (a private network, unique names, label gleitzeit-test-stack):
#   - Redis, designated for tests (key gleitzeit:test-instance - conftest.py
#     refuses any Redis without it);
#   - the test container (docker/test.Dockerfile: this checkout and its test
#     dependencies): `gleitzeit serve` and pytest in one container - tasks write
#     into the tests' temporary folders and call servers the tests start on
#     127.0.0.1; one HOME, so one API token and one archive;
#   - with TEST_STACK_S3=1: RustFS for the S3 archive tests.
# No ports are published; nothing of the host is used. Everything is removed
# afterwards, also when the tests fail or are interrupted.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ID="gz-ts-$$"
LABEL="gleitzeit-test-stack=$ID"

teardown() {
  docker rm -f $(docker ps -aq --filter "label=$LABEL") >/dev/null 2>&1 || true
  docker network rm "$ID" >/dev/null 2>&1 || true
}
trap teardown EXIT INT TERM

echo "building the test image from $ROOT" >&2
DOCKER_BUILDKIT=1 docker build -q -t gleitzeit:test-stack -f "$ROOT/docker/test.Dockerfile" "$ROOT" >/dev/null
docker network create "$ID" >/dev/null
docker run -d --name "$ID-redis" --network "$ID" --label "$LABEL" redis:7-alpine redis-server --appendonly yes >/dev/null
for i in $(seq 1 30); do docker exec "$ID-redis" redis-cli ping >/dev/null 2>&1 && break; sleep 0.5; done
docker exec "$ID-redis" redis-cli SET gleitzeit:test-instance "$ID" >/dev/null
S3=""
if [ "${TEST_STACK_S3:-}" = "1" ]; then
  docker run -d --name "$ID-s3" --network "$ID" --label "$LABEL" \
    -e RUSTFS_ACCESS_KEY=teststackkey -e RUSTFS_SECRET_KEY=teststacksecret rustfs/rustfs:1.0.6 >/dev/null
  S3="-e GLEITZEIT_TEST_S3_ENDPOINT=http://$ID-s3:9000 -e GLEITZEIT_TEST_S3_ACCESS_KEY=teststackkey -e GLEITZEIT_TEST_S3_SECRET_KEY=teststacksecret"
fi
ARGS="${*:--n 4}"
# shellcheck disable=SC2086
# switches for tests that need them, passed through when set
PASS=""
for v in GLEITZEIT_CRASH_TESTS GLEITZEIT_UI_TESTS; do
  eval "val=\${$v:-}"; [ -n "$val" ] && PASS="$PASS -e $v=$val"
done
docker run --name "$ID-tests" --network "$ID" --label "$LABEL" $S3 $PASS \
  -e REDIS_URL="redis://$ID-redis:6379" -e GLEITZEIT_REQUIRE_TEST_REDIS=1 \
  -e GLEITZEIT_API_URL=http://127.0.0.1:8000 -e GLEITZEIT_UI_URL=http://127.0.0.1:8004 \
  gleitzeit:test-stack sh -c "
    gleitzeit serve --api-host 127.0.0.1 --ui-host 127.0.0.1 > /tmp/serve.log 2>&1 &
    for i in \$(seq 1 90); do curl -s -o /dev/null http://127.0.0.1:8000/health && break; sleep 1; done
    curl -s -o /dev/null http://127.0.0.1:8000/health || { tail -40 /tmp/serve.log; exit 1; }
    sleep 5
    python -m pytest -p no:cacheprovider $ARGS; code=\$?
    [ \$code -ne 0 ] && tail -30 /tmp/serve.log
    exit \$code"
