"""
The released 0.5.9 changelog lists every known limitation it kept open, under
"targeted for 0.5.10". Each item below is the opening words of one entry.
"""

import re
from pathlib import Path

import pytest

CHANGELOG = Path(__file__).resolve().parents[1] / "CHANGELOG.md"


def _limitations():
    text = CHANGELOG.read_text()
    release = text.split("\n## 0.5.9", 1)[1].split("\n## ", 1)[0]
    assert "**Known limitations, targeted for 0.5.10**" in release
    return release.split("**Known limitations, targeted for 0.5.10**", 1)[1]


@pytest.mark.parametrize("item", [
    pytest.param("a completion error caught after the task's status was written", id="completion-error-after-status-write"),
    pytest.param("an interrupted unpause can let two workers", id="interrupted-unpause-and-four-more"),
    pytest.param("a lost slot-grant reply", id="lost-slot-grant-reply"),
    pytest.param("a DependencyWorker more than 2 minutes behind", id="dependency-worker-2-minutes-behind"),
    "Cancelling",
    "Submit and replay are not idempotent",
    pytest.param("a worker stopped while it claims a task", id="worker-stopped-while-claiming"),
    pytest.param("a worker without the task's handler", id="worker-without-handler"),
    pytest.param("pending recovery can take over a message", id="pending-recovery-takes-over"),
    pytest.param("a DependencyWorker more than 10 minutes behind", id="dependency-worker-10-minutes-behind"),
    pytest.param("a run can be sealed while an older attempt", id="sealed-while-older-attempt-runs"),
    pytest.param("a worker that dies after recording an attempt", id="dies-after-recording-completed"),
    pytest.param("a failed, ignored write that finishes an attempt", id="ignored-write-finishing-attempt"),
    pytest.param("a failed, ignored write that starts an attempt", id="ignored-write-starting-attempt"),
    pytest.param("an interrupted attempt that no later attempt closes", id="unclosed-interrupted-attempt"),
])
def test_a_known_limitation_is_listed_for_0_5_10(item):
    items = re.findall(r"^- (.+?)(?=^- |\Z)", _limitations(), re.S | re.M)
    assert any(i.startswith(item + ":") or i.startswith(item + " ") for i in items), item
