#!/usr/bin/env python3
"""
planner.yaml in Python: an agent decides the subtasks, gz.map runs one
worker agent per subtask, then the results are combined.

    python examples/planner.py

Needs: Gleitzeit running (`gleitzeit serve`) and the Claude Code CLI.
1 + 3 + 1 calls with Haiku.
"""

import gleitzeit as gz


def claude(prompt, name=None):
    return gz.shell("claude", "-p", prompt, "--model", "haiku", "--tools", "", name=name, timeout=180)


@gz.task
def subtopics(plan_text):
    """The plan as a list (at most 5)."""
    lines = [line.strip(" -*0123456789.") for line in plan_text.splitlines()]
    return [line for line in lines if line][:5]


@gz.task
def notes(topics, answers):
    """The texts, named, for the summary prompt (a failed subtopic is left out)."""
    return "\n\n".join(f"Text {i + 1} ({topic}): {answer['stdout'].strip()}"
                       for i, (topic, answer) in enumerate(zip(topics, answers)) if answer)


@gz.workflow
def planner(subject):
    plan = claude(f"List 3 subtopics for a short explainer on {subject}. "
                  "One per line, no numbering, nothing else.", name="plan")
    topics = subtopics(plan.stdout)
    answers = gz.map(lambda topic: claude(f"Explain '{topic}' in two sentences, in the context of "
                                          f"{subject}. Answer with the text only.", name="research"),
                     topics, max_items=5, join="all_done")
    return claude("Below are short texts, one per subtopic. Combine them into one paragraph of at most "
                  f"100 words. Answer with the paragraph only.\n\n{notes(topics, answers)}", name="summary")


if __name__ == "__main__":
    run = planner.run("workflow orchestration", timeout=600)
    print(run.status)
    if run.status == "completed_with_failures":          # a subtopic failed - the summary is without it
        print("left out:", run.errors)
    print(run.result.stdout.strip() if run.ok else run.errors)
