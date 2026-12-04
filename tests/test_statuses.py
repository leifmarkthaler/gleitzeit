"""Final statuses come from one place (core/statuses.py).

Copies drifted: the client did not know completed_with_skips (waits ran into
the timeout), the timer worker did not know skipped/blocked.
"""

import pathlib
import re

from gleitzeit.core import statuses as S

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "gleitzeit"
# a literal list/tuple/set naming several final statuses = a copy of the list
COPY = re.compile(r"""[\[\(\{]\s*(['"])(completed|failed|cancelled)\1\s*,\s*(['"])(completed|completed_with_skips|failed|cancelled|blocked|skipped)\3\s*,""")


def test_no_copies_of_the_final_status_lists():
    found = [f"{p.relative_to(SRC)}:{n}"
             for p in list(SRC.rglob("*.py")) + list(SRC.rglob("*.html"))
             if p.name != "statuses.py"
             for n, line in enumerate(p.read_text(errors="replace").splitlines(), 1)
             if COPY.search(line)]
    assert not found, "use gleitzeit.core.statuses instead of a copy: " + ", ".join(found)


def test_the_sets():
    assert S.WORKFLOW_FINAL == {"completed", "completed_with_skips", "completed_with_failures", "failed", "cancelled"}
    assert S.WORKFLOW_SUCCEEDED < S.WORKFLOW_FINAL
    assert not set(S.WORKFLOW_ACTIVE) & S.WORKFLOW_FINAL
    assert S.TASK_FINAL == {"completed", "failed", "cancelled", "skipped", "blocked"}
    assert S.workflow_finished(b"completed_with_skips") and not S.workflow_finished("running")
    assert S.task_finished("blocked") and not S.task_finished("waiting")


def test_the_aliases_are_the_one_list():
    from gleitzeit.core import archive, replay, workflow_state
    assert workflow_state.TERMINAL_WORKFLOW_STATUSES is S.WORKFLOW_FINAL
    assert replay.FINISHED is S.WORKFLOW_FINAL
    assert set(archive.TERMINAL) == S.WORKFLOW_FINAL and archive.ALL_STATUSES == S.WORKFLOW_ALL
