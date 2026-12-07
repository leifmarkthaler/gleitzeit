#!/usr/bin/env python3
"""
Audit and replay: what makes a Gleitzeit run more than a log.

    python examples/audit_and_replay.py
    python examples/audit_and_replay.py --model qwen3.5:9b

1. Run an agentic workflow: one summary per note (in parallel), then a
   report written from the summaries.
2. Verify its history: every version of the run's graph is re-hashed - the
   submitted workflow and the map that added a summary per note.
3. Change one prompt - the report's - and replay. The new run is linked to
   the first; only the report runs again, the summaries are reused (no model
   calls for them).
4. Compare both runs task by task: what was reused, what changed, and how
   the report's text differs.

Needs: Gleitzeit running (`gleitzeit serve`) and Ollama with the model
(`ollama pull qwen3.5:4b`).
"""

import argparse
import asyncio
import difflib

import gleitzeit as gz
from gleitzeit.client import GleitzeitClient

MODEL = "qwen3.5:4b"

NOTES = [
    "Incident 1: the nightly import stopped at 02:10 because the disk was full; restarted at 07:30.",
    "Incident 2: the API answered with 503 for 12 minutes after a deploy; rolled back.",
    "Incident 3: a certificate expired on the staging host; renewed by hand, no customer impact.",
]


def ask(prompt, name):
    return gz.ollama(prompt, MODEL, think=False, name=name, timeout=180, retry=2)


def summarise(note):
    return ask(f"Summarise this incident in one short sentence: {note}", name="summary")


@gz.task
def as_list(summaries):
    return "\n".join(f"- {s['response'].strip()}" for s in summaries if s)


@gz.workflow
def incident_report(notes, style):
    """One summary per note, then a report in the given style."""
    summaries = as_list(gz.map(summarise, notes))
    return ask(f"Write a status report for the team from these incidents, {style}.\n\n{summaries}",
               name="report")


async def task_results(client, workflow_id):
    """{task name: (status, result)} for a finished run."""
    out = {}
    for t in await client.get_workflow_tasks(workflow_id):
        result = await client.get_task_result(t["task_id"], workflow_id) if t.get("status") == "completed" else None
        out[t["name"]] = (t.get("status"), result)
    return out


def text(result):
    return result.get("response", "") if isinstance(result, dict) else str(result)


async def main():
    # 1. run
    first = await incident_report.run_async(NOTES, "as three short bullet points", timeout=600)
    print(f"1. run {first.workflow_id}: {first.status}")

    async with GleitzeitClient() as client:
        # 2. verify
        history = await client.get_workflow_history(first.workflow_id, verify=True)
        print(f"\n2. history verified: {history['verified']}")
        for v in history["versions"]:
            print(f"   version {v['version']}: {v['cause'].get('kind')} {v['tasks']}")

        # 3. change the report's prompt, replay
        changed = incident_report.to_dict(NOTES, "as one paragraph for a manager, without jargon")
        replay = await client.replay_workflow(first.workflow_id, workflow=changed)
        second = replay["workflow_id"]
        print(f"\n3. replay {second}")
        print(f"   changed: {replay.get('changed')}  runs again: {replay.get('rerun')}")
        print(f"   reused:  {replay.get('reused')}")
        # what this example shows - checked, not only printed: only the report runs again
        assert replay.get("rerun") == ["report"], replay.get("rerun")
        assert "report" not in (replay.get("reused") or []) and replay.get("reused"), replay.get("reused")
        status = (await client.wait_for_workflow(second, timeout=600)).status
        lineage = await client.get_lineage(second)
        print(f"   {status}; replay of {lineage['workflow'].get('replay_of')}")

        # 4. compare task by task
        a, b = await task_results(client, first.workflow_id), await task_results(client, second)
        print("\n4. compared:")
        for name in sorted(set(a) | set(b)):
            if name not in b:      # a reused map's result is taken over, its instances are not run again
                how = "first run only (its map's result was reused)"
            elif name in replay.get("reused", []):
                how = "reused" + ("" if a[name][1] == b[name][1] else " - but the result differs?!")
            else:
                how = "ran again - " + ("same result" if a[name][1] == b[name][1] else "new result")
            print(f"   {name:12} {how}")
        before, after = text(a["report"][1]).splitlines(), text(b["report"][1]).splitlines()
        print("\n   the report, before -> after:")
        for line in difflib.unified_diff(before, after, "first run", "replay", lineterm="", n=0):
            print("   " + line)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run, verify, change one prompt, replay, compare")
    parser.add_argument("--model", default=MODEL)
    MODEL = parser.parse_args().model
    asyncio.run(main())
