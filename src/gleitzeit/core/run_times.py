"""A run's times from its state: when it started, when it finished, how long it
took - one rule for the report (core/report.py) and the run list
(core/run_index.py), so the two never disagree.

- started:  loaded (the definition read) - else started
- finished: completed, failed or cancelled
- duration: from submitted (else started) to finished; None while it runs

Timestamps are naive UTC ISO strings (core/time conventions)."""

from datetime import datetime
from typing import Any, Dict, Optional


def parse(value) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def seconds(start, end) -> Optional[float]:
    a, b = parse(start), parse(end)
    return round((b - a).total_seconds(), 3) if a and b else None


def run_times(state: Dict[str, Any]) -> Dict[str, Any]:
    started = state.get("loaded_at") or state.get("started_at") or None
    finished = state.get("completed_at") or state.get("failed_at") or state.get("cancelled_at") or None
    return {"started_at": started, "finished_at": finished,
            "duration_s": seconds(state.get("submitted_at") or started, finished)}
