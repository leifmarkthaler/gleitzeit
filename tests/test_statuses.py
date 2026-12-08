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
    assert S.WORKFLOW_FINAL == {"completed", "completed_with_skips", "completed_with_warnings",
                                "completed_with_failures", "failed", "cancelled"}
    assert S.WORKFLOW_SUCCEEDED == {"completed", "completed_with_skips", "completed_with_warnings"}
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


def test_the_loop_and_commit_limits_come_from_the_environment():
    """GLEITZEIT_MAX_LOOP_ITERATIONS / GLEITZEIT_MAX_COMMITS_PER_RUN - read at
    start (where the server runs); a bad value falls back to the default."""
    import os
    import subprocess
    import sys
    code = "from gleitzeit.core import loops, commits; print(loops.MAX_ITERATIONS_LIMIT, commits.MAX_COMMITS)"
    def limits(**env):
        e = {k: v for k, v in os.environ.items() if not k.startswith("GLEITZEIT_MAX_")}
        return subprocess.run([sys.executable, "-c", code], env={**e, **env}, capture_output=True, text=True,
                              check=True).stdout.split()
    assert limits() == ["100", "200"]
    assert limits(GLEITZEIT_MAX_LOOP_ITERATIONS="500", GLEITZEIT_MAX_COMMITS_PER_RUN="2000") == ["500", "2000"]
    assert limits(GLEITZEIT_MAX_LOOP_ITERATIONS="0", GLEITZEIT_MAX_COMMITS_PER_RUN="lots") == ["100", "200"]
