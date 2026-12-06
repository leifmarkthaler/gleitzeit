"""Timestamps: `datetime.utcnow().timestamp()` reads the naive UTC time as LOCAL
time - the epoch is off by the machine's UTC offset (it changes with daylight
saving). Every log entry was an hour early on a machine in Central Europe (the
UI showed 8:44 for an event at 9:44). Use time.time() for "now"; for a stored
naive UTC string, core.run_index.utc_timestamp. This test keeps
the pattern out - it passes unnoticed on machines in UTC (CI)."""

import pathlib
import re

SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "gleitzeit"
PATTERN = re.compile(r"utcnow\(\)\s*\.\s*(timestamp|timetuple)\(\)")


def test_no_naive_utc_converted_as_local_time():
    found = [f"{p.relative_to(SRC)}:{n}" for p in SRC.rglob("*.py")
             for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if PATTERN.search(line)]
    assert found == [], f"utcnow().timestamp() is local time, not UTC - use time.time(): {found}"
