"""CLI helpers."""

from gleitzeit.cli.main import _final_task_names_at_head


def test_final_tasks_come_from_the_graph_at_head():
    graph = {"tasks": [
        {"key": "plan", "depends_on": []},
        {"key": "dispatch", "depends_on": ["plan"]},
        {"key": "research_0", "depends_on": []},                 # added while the run ran
        {"key": "summary", "depends_on": ["research_0"]},          # added too: the final task
        {"key": "each", "depends_on": ["dispatch"]},               # a map ...
        {"key": "each[0]", "depends_on": ["dispatch"], "instance_of": "each"},   # ... its instance
    ]}
    assert _final_task_names_at_head(graph) == {"summary", "each"}
