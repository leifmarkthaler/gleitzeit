"""
The run limits, as a fixed profile a caller can verify: gleitzeit.limits.

Each Gleitzeit process reads its limits from its own environment when it starts, and no process
reports them to another, so no single query states the limits every worker of a deployment
applies. What can be stated and checked instead:

- DEFAULTS: this release's limits with nothing overridden - unchanged by this module;
- OVERRIDES: the environment variable that changes each limit, where there is one;
- effective(): the limits of the calling process, read from the code that enforces them;
- fixed_profile_problems(environ): empty exactly when an environment overrides none of them - a
  server and workers started from it (gleitzeit serve: its workers inherit its environment) apply
  the defaults;
- through `gleitzeit serve` in the isolated stack: the server's loader holds a loop to the default
  limit (the limit accepted; one more refused - the run fails, its error naming the limit).
"""

import json
import os
import subprocess
import sys

import pytest

from gleitzeit import limits
from gleitzeit.client import GleitzeitClient
from conftest import API_URL

EXPECTED = {"graph_versions": 200, "loop_iterations": 100, "map_items": 1000, "map_items_default": 100,
            "run_tasks": 10000, "nesting_depth": 3}
VARIABLES = {"graph_versions": "GLEITZEIT_MAX_COMMITS_PER_RUN", "loop_iterations": "GLEITZEIT_MAX_LOOP_ITERATIONS",
             "run_tasks": "GLEITZEIT_MAX_TASKS_PER_WORKFLOW"}


def _in_a_process(env):
    """effective() and fixed_profile_problems() in a fresh Python with exactly `env`."""
    code = ("import json; from gleitzeit import limits; "
            "print(json.dumps({'effective': limits.effective(), 'problems': limits.fixed_profile_problems()}))")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _clean_env():
    return {k: v for k, v in os.environ.items() if k not in VARIABLES.values()}


def test_the_defaults_are_this_releases_limits():
    assert limits.DEFAULTS == EXPECTED
    assert limits.OVERRIDES == VARIABLES


def test_an_environment_without_overrides_applies_the_defaults():
    found = _in_a_process(_clean_env())
    assert found == {"effective": EXPECTED, "problems": []}


@pytest.mark.parametrize("name", sorted(VARIABLES))
def test_an_override_is_reported_and_breaks_the_fixed_profile(name):
    env = {**_clean_env(), VARIABLES[name]: "7"}
    found = _in_a_process(env)
    assert found["effective"][name] == 7
    assert {k: v for k, v in found["effective"].items() if k != name} == {k: v for k, v in EXPECTED.items() if k != name}
    assert len(found["problems"]) == 1 and VARIABLES[name] in found["problems"][0]


def test_a_variable_set_to_the_default_value_still_leaves_the_profile():
    found = _in_a_process({**_clean_env(), VARIABLES["loop_iterations"]: "100"})
    assert found["effective"] == EXPECTED and found["problems"]


def test_fixed_profile_problems_reads_a_given_environment():
    assert limits.fixed_profile_problems({}) == []
    assert limits.fixed_profile_problems({"GLEITZEIT_MAX_COMMITS_PER_RUN": "50", "PATH": "/bin"}) != []


def _loop(max_iterations):
    return {"name": "probe", "tasks": [
        {"name": "repeat",
         "loop": {"tasks": [{"name": "step", "type": "python", "params": {"code": "result = 1"}}],
                  "max_iterations": max_iterations, "until": "True"}}]}


@pytest.mark.api
async def test_the_servers_loader_holds_a_loop_to_the_default_limit():
    async with GleitzeitClient(API_URL) as c:
        limit = limits.DEFAULTS["loop_iterations"]
        # the loader checks a definition after it is submitted: a refused one ends as a failed run
        over = await c.wait_for_workflow((await c.submit_workflow(_loop(limit + 1))).workflow_id, timeout=60)
        assert over.status == "failed" and f"from 1 to {limit}" in (over.error or ""), over
        at = await c.wait_for_workflow((await c.submit_workflow(_loop(limit))).workflow_id, timeout=60)
        assert at.status == "completed", at
