#!/usr/bin/env python3
"""
08_answer_and_review.yaml in Python: several steps per item, with a loop in
each item. gz.map over a function that adds several tasks becomes a map with a
body; the gz.loop inside it runs once per question.

    python examples/agentic/08_answer_and_review.py

Needs: Gleitzeit running (`gleitzeit serve`) and the Claude Code CLI.
Per question 1 + up to 4 calls with Haiku.
"""

import json

import gleitzeit as gz


def claude(prompt, name=None):
    return gz.shell("claude", "-p", prompt, "--model", "haiku", "--tools", "", name=name, timeout=180)


def answer(question):
    """One question: a draft, then critique and revise until approved."""
    draft = claude(f"Answer in two sentences for a beginner: {question} Answer with the text only.",
                   name="draft")

    def review(previous):                     # previous: the last revision (the draft at first)
        critique = claude(
            f"Question: {question}\n\n"
            "Review the answer below. If it answers the question correctly, clearly and in under 60 "
            "words, answer only APPROVED. Otherwise list at most two fixes.\n\n"
            f"{previous.stdout}", name="critique")
        return claude(
            f"Review: {critique.stdout}\n\n"
            "If the review is APPROVED, return the answer below unchanged. Otherwise rewrite it "
            f"applying the fixes. Answer with the text only.\n\n{previous.stdout}", name="revise")

    return gz.loop(review, start=draft, until='critique.stdout.strip().upper() == "APPROVED"',
                   max_iterations=2, name="polish")


@gz.workflow
def answer_and_review(questions):
    # questions run in parallel; a failed one gives None, the others are kept
    return gz.map(answer, questions, join="all_done", name="per_question")


if __name__ == "__main__":
    questions = ["What is a consumer group in Redis Streams?",
                 "Why does content addressing make a history tamper-evident?"]
    run = answer_and_review.run(questions, timeout=900)
    print(run.status)
    print(json.dumps({q: (a or {}).get("stdout", "(failed)").strip() for q, a in zip(questions, run.result)},
                     indent=2))
