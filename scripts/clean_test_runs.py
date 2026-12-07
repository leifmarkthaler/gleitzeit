#!/usr/bin/env python3
"""
Delete the test suite's runs from Redis - finished runs labelled "test".

The test suite labels every run it submits "test" (conftest.py); they are
hidden in the UI but stay in Redis until the archiver moves them - a few
hundred per suite run, thousands over a day: the lists and the archiver have
to look past them. `pytest` deletes the runs of its own session at the end
(`--keep-test-runs` keeps them); this script deletes all of them, e.g. once:

    python scripts/clean_test_runs.py            # all finished test runs
    python scripts/clean_test_runs.py --dry-run  # only count them

Only runs with the label "test", only finished ones (never a running run),
only from Redis (an archived copy is not touched) - through the API's
DELETE /workflows/{id}, the same delete as everywhere else.
"""

import argparse
import asyncio
import os
import sys
from datetime import datetime
from typing import Optional

FINISHED = {"completed", "completed_with_skips", "completed_with_failures", "failed", "cancelled"}


async def clean(api_url: str, since: Optional[datetime] = None, label: str = "test",
                dry_run: bool = False, parallel: int = 16) -> int:
    """Delete finished runs with `label` from Redis (submitted since `since`, if
    given). Returns how many were (or, with dry_run, would be) deleted."""
    from gleitzeit.client import GleitzeitClient
    async with GleitzeitClient(api_url) as client:
        runs, offset = [], 0
        while True:                                   # the list gives at most 1000 at a time
            page = (await client._request("GET", "/workflows/list",
                                          params={"limit": 1000, "offset": offset})).get("workflows", [])
            runs += page
            if len(page) < 1000:
                break
            offset += 1000
        doomed = []
        for run in runs:
            if run.get("archived") or label not in (run.get("labels") or []) or run.get("status") not in FINISHED:
                continue
            if since is not None:
                try:
                    submitted = datetime.fromisoformat(run.get("submitted_at") or run.get("created_at") or "")
                except ValueError:
                    continue
                if submitted < since:
                    continue
            doomed.append(run["workflow_id"])
        if dry_run:
            return len(doomed)
        gate = asyncio.Semaphore(parallel)

        async def delete(workflow_id):
            async with gate:
                try:
                    await client._request("DELETE", f"/workflows/{workflow_id}")
                    return 1
                except Exception:
                    return 0              # gone already, or archived meanwhile
        return sum(await asyncio.gather(*(delete(w) for w in doomed)))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.add_argument("--api-url", default=os.environ.get("GLEITZEIT_API_URL", "http://localhost:8000"))
    parser.add_argument("--label", default="test")
    parser.add_argument("--dry-run", action="store_true", help="only count the runs that would be deleted")
    args = parser.parse_args()
    n = asyncio.run(clean(args.api_url, label=args.label, dry_run=args.dry_run))
    print(f"{'would delete' if args.dry_run else 'deleted'} {n} finished run(s) labelled {args.label!r}")


if __name__ == "__main__":
    sys.exit(main())
