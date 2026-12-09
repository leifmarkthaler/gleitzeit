"""The evidence seal (docs/design/evidence.md) end to end - against a running
`gleitzeit serve`."""

import asyncio

import pytest
import redis.asyncio as aioredis

from conftest import API_URL, REDIS_URL
from gleitzeit.client import GleitzeitClient
from gleitzeit.core import fingerprint, run_graph
from gleitzeit.core.sharding import default_sharding as sh
from gleitzeit.core.task_record import get_attempts
from test_e2e import finish, py

pytestmark = pytest.mark.api


def test_each_attempt_records_its_input_and_it_matches_the_reconstruction():
    """The execution worker hashes what the handler is given (parameters, then
    the files it reads); reconstructed from the run's records the fingerprint
    is the same - for plain tasks, a task reading another's files, and one
    whose input is a large value (a blob reference, by digest)."""
    big = "x" * 200_000

    async def go():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "evidence-input", "tasks": [
                py("load", "result = {'n': 3}"),
                py("double", "result = inputs['load']['n'] * 2", deps=["load"]),
                py("write", "import os\nopen(os.path.join(output_dir, 'a.txt'), 'w').write('hello')\nresult = 1"),
                {"name": "read", "type": "python", "depends_on": ["write"],
                 "params": {"files": ["write/*.txt"], "code": "result = open(input_files[0]).read()"}},
                py("large", f"result = {big!r}"),
                {"name": "size", "type": "shell", "depends_on": ["large"],
                 "params": {"command": "sh", "args": ["-c", "wc -c"], "stdin": "${large}"}},
            ]})).workflow_id
            status, _ = await finish(c, wf)
            assert status == "completed"
        r = aioredis.from_url(REDIS_URL)
        try:
            graph = await run_graph.load(r, wf)
            out = {}
            for node in graph.tasks:
                state = {k.decode(): v.decode() for k, v in
                         (await r.hgetall(sh.get_task_key(node["id"], wf).encode())).items()}
                recorded = [a.get("input_fingerprint") for a in await get_attempts(r, wf, node["id"])]
                out[node["key"]] = (recorded, await fingerprint.recorded(r, wf, node, state))
            return out
        finally:
            await r.aclose()
    out = asyncio.run(go())
    for key, (recorded, reconstructed) in out.items():
        assert recorded and recorded[-1], f"{key}: no fingerprint recorded"
        assert recorded[-1] == reconstructed, f"{key}: recorded {recorded[-1]} != reconstructed {reconstructed}"
