#!/usr/bin/env python3
"""
A debate: two agents argue opposite sides, rebut each other, and a judge
decides.

    python examples/agentic/12_debate.py
    python examples/agentic/12_debate.py "Should a five-person team use microservices?"
    python examples/agentic/12_debate.py --rounds 3 --model qwen3.5:9b

1. Openings: the pro and the con agent state their case - in parallel.
2. Rounds: each agent reads the other's latest argument and rebuts it - both
   in parallel, every round (a loop; each round's arguments are kept).
3. The judge reads the whole debate and returns a verdict as JSON
   ({"winner": "pro" | "con", "reason": ...}) - structured, so the workflow
   can act on it and the history records it as data.

Every argument is its own task (`pro_open`, `con_open`, `pro#1`, `con#1`, ...),
so the run's history shows who said what in which round - and a replay with
another judge prompt reuses the whole debate.

Needs: Gleitzeit running (`gleitzeit serve`) and Ollama with the model
(`ollama pull qwen3.5:4b`).
"""

import argparse
import json

import gleitzeit as gz

MODEL = "qwen3.5:4b"
QUESTION = "Is cron enough for a small team's nightly batch jobs?"
VERDICT = {"type": "object",
           "properties": {"winner": {"type": "string", "enum": ["pro", "con"]},
                          "reason": {"type": "string"}},
           "required": ["winner", "reason"]}


POSITION = {"pro": "the answer is YES", "con": "the answer is NO"}


def ask(prompt, name, **params):
    return gz.ollama(prompt, MODEL, think=False, name=name, timeout=300, retry=2, **params)


def opening(side, question):
    return ask(f"Question: {question}\nYou argue that {POSITION[side]} - whatever you think yourself.\n"
               "State your case in at most three sentences.", name=f"{side}_open")


@gz.task
def debate_so_far(pro, con, rounds=None):
    """The debate as data: each side's latest argument and every round so far."""
    rounds = list(rounds or []) + [{"pro": pro["response"].strip(), "con": con["response"].strip()}]
    return {"pro": rounds[-1]["pro"], "con": rounds[-1]["con"], "rounds": rounds}


def rebuttals(question):
    def rebut(side, other, previous):
        return ask(f"Question: {question}\nYou argue that {POSITION[side]}. Your opponent argues that "
                   f"{POSITION[other]} and said: {previous[other]}\n"
                   f"Rebut that and strengthen your case that {POSITION[side]}, in at most three sentences.",
                   name=side)

    def round_(previous):
        return debate_so_far(rebut("pro", "con", previous), rebut("con", "pro", previous),
                             previous["rounds"], name="transcript")
    return round_


@gz.task
def verdict(judgement):
    """The judge's JSON answer as data."""
    return json.loads(judgement["response"])


@gz.workflow
def debate(question, rounds=2):
    """Two agents argue opposite sides over several rounds; a judge decides."""
    start = debate_so_far(opening("pro", question), opening("con", question), name="openings")
    transcript = gz.loop(rebuttals(question), start=start, max_iterations=rounds, name="debate")
    judgement = ask(f"You judge a debate on: {question}\n\nThe debate, round by round:\n{transcript['rounds']}\n\n"
                    f"PRO argued that {POSITION['pro']}, CON that {POSITION['con']}. Which side argued "
                    "better - with arguments, not assertions? Answer as JSON.",
                    name="judge", format=VERDICT)
    return verdict(judgement)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Two agents debate, a judge decides")
    parser.add_argument("question", nargs="?", default=QUESTION)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--model", default=MODEL)
    args = parser.parse_args()
    MODEL = args.model

    run = debate.run(args.question, args.rounds, timeout=900)
    print(run.status, run.workflow_id)
    for i, r in enumerate(run["debate"]["rounds"]):
        print(f"\n{'Openings' if i == 0 else f'Round {i}'}\n  PRO: {r['pro']}\n  CON: {r['con']}")
    print(f"\nVerdict: {run.result['winner'].upper()} - {run.result['reason']}" if run.ok else run.errors)
