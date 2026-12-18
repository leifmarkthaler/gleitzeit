#!/bin/sh
# Run the test suite against a Gleitzeit of its own, in Docker - never against
# a developer's Redis or server. Test-only: it changes no product file and no
# test.
#
#   scripts/test_stack.sh                       # the whole suite (-n 4)
#   scripts/test_stack.sh tests/test_x.py -k name
#   TEST_STACK_S3=1 scripts/test_stack.sh       # also an S3 archive store (RustFS) for the S3 tests
#   TEST_STACK_REQUIRE="tests/test_a.py tests/test_b.py::test_c" scripts/test_stack.sh ...
#                                               # these must run: not collected or skipped = failure
#   TEST_STACK_RECORD=/some/dir scripts/test_stack.sh ...
#                                               # where the run record goes (default: a new folder in $TMPDIR)
#
# What it starts (an internal Docker network, unique names, label gleitzeit-test-stack):
#   - Redis, marked for this run (key gleitzeit:test-instance = the run's id);
#   - the test container (docker/test.Dockerfile: this checkout and its test
#     dependencies) in Redis' network namespace: its loopback is the stack's, so
#     tests that name redis://localhost:6379 reach the stack Redis, not a
#     developer's. `gleitzeit serve` and pytest run in it - tasks write into the
#     tests' temporary folders and call servers the tests start on 127.0.0.1;
#   - with TEST_STACK_S3=1: RustFS for the S3 archive tests.
# The network is internal (no route out, no published ports): nothing of the
# host is reachable. Everything is removed afterwards, also when the tests fail
# or are interrupted.
#
# Before any test: REDIS_URL, redis://localhost:6379 and redis://127.0.0.1:6379
# must all reach the same Redis carrying this run's mark, and the host's Redis
# must be unreachable - else nothing runs.
# After the tests the run fails also when a test was skipped because a service
# was missing ("needs Redis/the Gleitzeit API/UI at ..."), or a TEST_STACK_REQUIRE
# entry was not collected or skipped.
#
# The run record (TEST_STACK_RECORD): checkout SHA and its uncommitted diff,
# harness hashes, image ids, Python and dependency versions, the command, the
# collected tests with outcomes and skip reasons (junit.xml), the summary, the
# server log.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ID="gz-ts-$$-$(date +%s)"
LABEL="gleitzeit-test-stack=$ID"
IMAGE="gleitzeit:test-stack-$ID"
REDIS_IMAGE="redis:7-alpine"
REC="${TEST_STACK_RECORD:-${TMPDIR:-/tmp}/gleitzeit-test-stack/$ID}"
mkdir -p "$REC"

teardown() {
  docker cp "$ID-tests:/tmp/record/." "$REC/" >/dev/null 2>&1 || true
  docker rm -f $(docker ps -aq --filter "label=$LABEL") >/dev/null 2>&1 || true
  docker network rm "$ID" >/dev/null 2>&1 || true
  docker image rm "$IMAGE" >/dev/null 2>&1 || true
  echo "run record: $REC" >&2
}
trap teardown EXIT INT TERM

ARGS="${*:--n 4}"
{
  echo "id: $ID"
  echo "date_utc: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "checkout: $ROOT"
  echo "head: $(git -C "$ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
  echo "uncommitted_files: $(git -C "$ROOT" status --porcelain 2>/dev/null | wc -l | tr -d ' ')"
  echo "command: scripts/test_stack.sh $ARGS"
  echo "pytest_args: $ARGS"
  echo "require: ${TEST_STACK_REQUIRE:-}"
  echo "s3: ${TEST_STACK_S3:-0}"
  for f in scripts/test_stack.sh docker/test.Dockerfile docker/test.Dockerfile.dockerignore; do
    echo "harness_sha256 $f: $(shasum -a 256 "$ROOT/$f" | cut -d' ' -f1)"
  done
} > "$REC/run.txt"
git -C "$ROOT" status --porcelain > "$REC/git-status.txt" 2>/dev/null || true
git -C "$ROOT" diff HEAD > "$REC/git-diff-head.patch" 2>/dev/null || true

echo "building the test image from $ROOT" >&2
DOCKER_BUILDKIT=1 docker build -q -t "$IMAGE" -f "$ROOT/docker/test.Dockerfile" "$ROOT" >/dev/null
docker pull -q "$REDIS_IMAGE" >/dev/null 2>&1 || true
{
  echo "test_image_id: $(docker image inspect -f '{{.Id}}' "$IMAGE")"
  echo "redis_image: $REDIS_IMAGE $(docker image inspect -f '{{index .RepoDigests 0}}' "$REDIS_IMAGE")"
} >> "$REC/run.txt"

docker network create --internal "$ID" >/dev/null
docker run -d --name "$ID-redis" --network "$ID" --label "$LABEL" "$REDIS_IMAGE" redis-server --appendonly yes >/dev/null
for i in $(seq 1 30); do docker exec "$ID-redis" redis-cli ping >/dev/null 2>&1 && break; sleep 0.5; done
docker exec "$ID-redis" redis-cli SET gleitzeit:test-instance "$ID" >/dev/null
S3=""
if [ "${TEST_STACK_S3:-}" = "1" ]; then
  docker run -d --name "$ID-s3" --network "$ID" --label "$LABEL" \
    -e RUSTFS_ACCESS_KEY=teststackkey -e RUSTFS_SECRET_KEY=teststacksecret rustfs/rustfs:1.0.6 >/dev/null
  S3="-e GLEITZEIT_TEST_S3_ENDPOINT=http://$ID-s3:9000 -e GLEITZEIT_TEST_S3_ACCESS_KEY=teststackkey -e GLEITZEIT_TEST_S3_SECRET_KEY=teststacksecret"
fi
# switches for tests that need them, passed through when set
PASS=""
for v in GLEITZEIT_CRASH_TESTS GLEITZEIT_UI_TESTS; do
  eval "val=\${$v:-}"; [ -n "$val" ] && PASS="$PASS -e $v=$val"
done
# shellcheck disable=SC2086
docker run --name "$ID-tests" --network "container:$ID-redis" --label "$LABEL" $S3 $PASS \
  -e TEST_STACK_ID="$ID" -e TEST_STACK_REQUIRE="${TEST_STACK_REQUIRE:-}" \
  -e REDIS_URL="redis://127.0.0.1:6379" \
  -e GLEITZEIT_API_URL=http://127.0.0.1:8000 -e GLEITZEIT_UI_URL=http://127.0.0.1:8004 \
  "$IMAGE" sh -c "
    mkdir -p /tmp/record
    python -I - <<'PY' || exit 3
import os, socket, sys, redis
want = os.environ['TEST_STACK_ID'].encode()
seen = {}
for url in (os.environ['REDIS_URL'], 'redis://localhost:6379', 'redis://127.0.0.1:6379'):
    r = redis.Redis.from_url(url, socket_connect_timeout=2)
    mark, run_id = r.get('gleitzeit:test-instance'), r.info('server')['run_id']
    if mark != want:
        sys.exit(f'preflight: {url} is not this run\'s stack Redis (mark {mark!r})')
    seen[url] = run_id
if len(set(seen.values())) != 1:
    sys.exit(f'preflight: the Redis URLs reach different servers: {seen}')
for host in ('host.docker.internal', 'gateway.docker.internal'):
    try:
        socket.create_connection((host, 6379), timeout=2).close()
        sys.exit(f'preflight: the host Redis is reachable at {host}:6379')
    except OSError:
        pass
with open('/tmp/record/preflight.txt', 'w') as f:
    f.write(f'stack redis run_id {set(seen.values()).pop()} reached via {sorted(seen)}; mark {want.decode()}\n'
            'host.docker.internal:6379 and gateway.docker.internal:6379 unreachable\n')
print('preflight: all Redis URLs reach the marked stack Redis; the host is unreachable', file=sys.stderr)
PY
    python --version > /tmp/record/python.txt 2>&1
    uv pip freeze > /tmp/record/dependencies.txt 2>/dev/null || pip freeze > /tmp/record/dependencies.txt
    # the validator cache baked into the image (what the offline RO-Crate checks read)
    if [ -n \"\${GLEITZEIT_ROCRATE_CACHE:-}\" ]; then
      { sha256sum \"\$GLEITZEIT_ROCRATE_CACHE.sqlite\"
        COLUMNS=250 rocrate-validator cache list --cache-path \"\$GLEITZEIT_ROCRATE_CACHE\"; } > /tmp/record/rocrate-cache.txt 2>&1
    fi
    # serve's config: the repository's, plus one OpenAI-compatible endpoint on the loopback
    # (stack-hosted -> 127.0.0.1:11434/v1, where tests start a synthetic model) - so a hosted
    # decision runs through serve's own workers; recorded with the run
    python -I -c 'import yaml; c = yaml.safe_load(open(\"gleitzeit.yaml\")); o = c[\"handlers\"][\"openai\"][\"config\"]; o[\"endpoints\"] = dict(o.get(\"endpoints\") or {}, **{\"stack-hosted\": {\"base_url\": \"http://127.0.0.1:11434/v1\"}}); yaml.safe_dump(c, open(\"/tmp/record/serve-config.yaml\", \"w\"), sort_keys=False)' || exit 1
    gleitzeit serve --config-file /tmp/record/serve-config.yaml --api-host 127.0.0.1 --ui-host 127.0.0.1 > /tmp/record/serve.log 2>&1 &
    for i in \$(seq 1 90); do curl -s -o /dev/null http://127.0.0.1:8000/health && break; sleep 1; done
    curl -s -o /dev/null http://127.0.0.1:8000/health || { tail -40 /tmp/record/serve.log; exit 1; }
    sleep 5
    python -m pytest -p no:cacheprovider -rfEsxX --junitxml=/tmp/record/junit.xml -o junit_family=xunit1 $ARGS; code=\$?
    [ \$code -ne 0 ] && [ \$code -ne 5 ] && tail -30 /tmp/record/serve.log
    python -I - <<'PY'; check=\$?
import os, sys, xml.etree.ElementTree as ET
path = '/tmp/record/junit.xml'
if not os.path.exists(path):
    sys.exit('check: no junit.xml - pytest did not run')
cases = []
for tc in ET.parse(path).getroot().iter('testcase'):
    path_, cls = tc.get('file', ''), tc.get('classname', '')
    module = path_[:-3].replace('/', '.') if path_.endswith('.py') else ''
    inner = cls[len(module) + 1:] if module and cls.startswith(module + '.') else ''
    nodeid = path_ + '::' + (inner.replace('.', '::') + '::' if inner else '') + tc.get('name', '')
    outcome, reason = 'passed', ''
    for child in tc:
        if child.tag in ('failure', 'error', 'skipped'):
            outcome = {'failure': 'failed', 'error': 'error', 'skipped': 'skipped'}[child.tag]
            reason = (child.get('message') or '').replace('\n', ' ')[:300]
            if child.tag == 'skipped' and child.get('type') == 'pytest.xfail':
                outcome = 'xfailed'
            break
    cases.append((nodeid, outcome, reason))
with open('/tmp/record/tests.tsv', 'w') as f:
    for c in cases:
        f.write('\t'.join(c) + '\n')
counts = {}
for _, o, _ in cases:
    counts[o] = counts.get(o, 0) + 1
bad = []
for nodeid, o, reason in cases:
    if o == 'skipped' and any(s in reason for s in ('needs Redis at', 'needs the Gleitzeit API at', 'needs the Gleitzeit UI at')):
        bad.append(f'missing service: {nodeid}: {reason}')
for req in os.environ.get('TEST_STACK_REQUIRE', '').split():
    hits = [c for c in cases if c[0] == req or c[0].startswith(req + '::') or c[0].startswith(req.rstrip('/') + '/')]
    if not hits:
        bad.append(f'required, not collected: {req}')
    bad += [f'required, skipped: {n}: {r}' for n, o, r in hits if o == 'skipped']
with open('/tmp/record/summary.txt', 'w') as f:
    f.write(f'collected {len(cases)}: ' + ', '.join(f'{k} {v}' for k, v in sorted(counts.items())) + '\n')
    for b in bad:
        f.write('CHECK FAILED: ' + b + '\n')
print(open('/tmp/record/summary.txt').read(), end='', file=sys.stderr)
sys.exit(1 if bad else 0)
PY
    echo \"pytest_exit: \$code; check_exit: \$check\" >> /tmp/record/summary.txt
    [ \$code -ne 0 ] && exit \$code
    exit \$check"
