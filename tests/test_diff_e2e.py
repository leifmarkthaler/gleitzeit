"""Comparing two runs with real replays (against a running `gleitzeit serve`):
a map reused whole, a changed task, the CLI's exit codes, one task's values,
and the same comparison before and after the original is archived."""

import asyncio

import pytest
import redis.asyncio as aioredis
from click.testing import CliRunner

from conftest import API_URL, REDIS_URL
from gleitzeit.cli.main import cli
from gleitzeit.client import GleitzeitClient
from test_e2e import finish, py

pytestmark = pytest.mark.api


def mapped(name, code, deps=(), items=None):
    return {"name": name, "type": "python", "depends_on": list(deps), "map": items, "max_items": 10,
            "params": {"code": code, "inputs": {"item": "${item}", "index": "${item_index}"}}}


def definition(total_code):
    return {"name": "diff-e2e", "tasks": [
        py("find", "result = [{'n': 1}, {'n': 2}, {'n': 3}]"),
        mapped("square", "result = inputs['item']['n'] ** 2", deps=["find"], items="${find}"),
        py("total", total_code, deps=["square"]),
        py("report", "result = f'total {inputs[\"total\"]}'", deps=["total"])]}


async def runs():
    """The original, a plain replay, one with total's code changed (same output)
    and one with another output."""
    async with GleitzeitClient(API_URL) as c:
        a = (await c.submit_workflow(definition("result = sum(inputs['square'])"))).workflow_id
        assert (await finish(c, a))[0] == "completed"
        out = {"a": a}
        for name, code in (("plain", None), ("same_output", "result = sum(inputs['square']) + 0"),
                           ("other_output", "result = sum(inputs['square']) * 2")):
            r = await c.replay_workflow(a, workflow=definition(code) if code else None)
            assert (await finish(c, r["workflow_id"]))[0] == "completed"
            out[name] = r["workflow_id"]
        return out


def invoke(*args):
    return CliRunner().invoke(cli, ["diff", *args, "--api-url", API_URL])


def strip(d):
    """A comparison without the runs' identities (where they were read from)."""
    return {k: v for k, v in d.items() if k not in ("a", "b")}


def test_comparing_real_replays():
    r = asyncio.run(runs())

    async def compare(b, **kw):
        async with GleitzeitClient(API_URL) as c:
            return await c.diff_runs(r["a"], b, **kw)

    plain = asyncio.run(compare(r["plain"], scope="all"))
    assert plain["outcome"] == "same" and plain["comparison_complete"]

    same = asyncio.run(compare(r["same_output"]))
    assert same["roots"] == ["total"] and same["outcome"] == "same"      # outputs scope: nothing came out different
    counts = same["summary"]["counts"]
    assert counts["not_expanded"] == 3 and counts["local_modification"] == 1   # the map reused whole
    assert asyncio.run(compare(r["same_output"], scope="all"))["outcome"] == "different"

    other = asyncio.run(compare(r["other_output"], only_changed=False))
    tasks = {t["key"]: t for t in other["tasks"]}
    assert other["roots"] == ["total"] and tasks["total"]["definition_changes"] == ["params.code"]
    assert tasks["report"]["classification"] == "propagated" and tasks["report"]["changed_upstream"] == ["total"]
    assert other["run"]["result"]["differs"] and other["exit_code"] == 1

    # the CLI: exit codes, a replay against its original, one task's values
    assert invoke(r["a"], r["plain"]).exit_code == 0
    shown = invoke(r["other_output"])                                    # one run: against its original
    assert shown.exit_code == 1 and "Root divergences" in shown.output and "params.code" in shown.output
    assert invoke(r["a"], r["other_output"], "--ignore", "total", "--ignore", "report").exit_code == 0
    value = invoke(r["a"], r["other_output"], "--task", "total")
    assert value.exit_code == 0 and "14 -> 28" in value.output
    assert invoke(r["a"], "workflow-does-not-exist").exit_code == 2

    # the replay's report has a short section against its original
    async def report():
        async with GleitzeitClient(API_URL) as c:
            return (await c.get_workflow_report(r["other_output"]),
                    await c.get_workflow_report(r["other_output"], format="markdown"))
    data, text = asyncio.run(report())
    against = data["lineage"]["against_original"]
    assert against["outcome"] == "different" and against["result_differs"]
    assert against["roots"] == [{"key": "total", "classification": "local_modification",
                                 "definition_changes": ["params.code"]}]
    text = text if isinstance(text, str) else text.get("content", "")
    assert "## Against the original" in text and "root divergence **total**" in text

    # the same comparison once the original is archived (live/archive parity)
    async def archive_original():
        from gleitzeit.core.archive import archive_now, get_archive
        redis = aioredis.from_url(REDIS_URL)
        try:
            done = await archive_now(redis, get_archive(), [r["a"]])
        finally:
            await redis.aclose()
        assert done["archived"] == [r["a"]]
    asyncio.run(archive_original())
    archived = asyncio.run(compare(r["other_output"], only_changed=False))
    assert archived["a"]["source"] == "archive" and other["a"]["source"] == "redis"
    assert strip(archived) == strip(other)
