"""CLI helpers."""

from gleitzeit.cli.main import _final_task_names_at_head


def test_final_tasks_come_from_the_graph_at_head():
    graph = {"tasks": [
        {"name": "plan", "depends_on": []},
        {"name": "dispatch", "depends_on": ["plan"]},
        {"name": "research_0", "depends_on": []},                 # added while the run ran
        {"name": "summary", "depends_on": ["research_0"]},          # added too: the final task
        {"name": "each", "depends_on": ["dispatch"]},               # a map ...
        {"name": "each[0]", "depends_on": ["dispatch"], "instance_of": "each"},   # ... its instance
    ]}
    assert _final_task_names_at_head(graph) == {"summary", "each"}
