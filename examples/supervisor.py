#!/usr/bin/env python3
"""
A supervisor: one agent delegates to specialist agents, round by round,
and decides when it knows enough to answer.

    python examples/supervisor.py
    python examples/supervisor.py "Should we move our CI from Jenkins to GitHub Actions?"
    python examples/supervisor.py --model qwen3.5:9b

The supervisor is an agent loop (`gz.agent`) whose tools are other agents:
a researcher, a risk analyst and a cost estimator - each a model call with
its own instructions. Each round the supervisor picks one specialist and
says what to ask it (native tool calling); the specialist's answer is added
to the supervisor's notes; when the supervisor has what it needs, it answers
with its recommendation. Which specialists it asks is the model's choice -
the prompt asks for all three, nothing enforces it (the history shows whom
it asked).

Every delegation is its own task in the run: the history shows which
specialist was asked what, in which round, and what it answered - the
supervisor's reasoning can be checked afterwards, step by step.

Needs: Gleitzeit running (`gleitzeit serve`) and Ollama with the model
(`ollama pull qwen3.5:4b`).
"""

import argparse

import gleitzeit as gz

MODEL = "qwen3.5:4b"
QUESTION = ("Our five-person team runs its nightly data import as a cron job. Should we move it to a "
            "workflow engine?")


def ask(prompt, name, **params):
    return gz.ollama(prompt, MODEL, think=False, name=name, timeout=300, retry=2, **params)


# the specialists - their names and docstrings are what the supervisor sees

def researcher(question):
    """Facts and options: what the approaches are and how they compare."""
    return ask("You are a researcher. Answer with facts and options only, in at most four sentences: "
               f"{question}", name="researcher")


def risk_analyst(plan):
    """Risks of a plan: what can go wrong, how likely, and how to reduce it."""
    return ask("You are a risk analyst. Name the two biggest risks of this plan and how to reduce each, "
               f"in at most four sentences: {plan}", name="risk_analyst")


def cost_estimator(plan):
    """Effort and cost of a plan, in person-days and running cost."""
    return ask("You are a cost estimator. Estimate the effort (person-days) and the running cost of this "
               f"plan, with your assumptions, in at most four sentences: {plan}", name="cost_estimator")


SPECIALISTS = [researcher, risk_analyst, cost_estimator]


def supervise(state):
    return ask("You are a supervisor. You answer the question in the state by delegating: call one "
               "specialist per round with a precise request. Consult each specialist at least once before "
               "you answer, and do not repeat a request. The steps show what they answered. When you have "
               "what you need, reply - without calling a tool - with your recommendation in at most five "
               f"sentences, based on their answers.\n\nState:\n{state}",
               name="supervisor", tools=SPECIALISTS)


@gz.workflow
def supervisor(question):
    """A supervisor delegates to specialist agents until it can recommend."""
    return gz.agent(supervise, tools=SPECIALISTS, question=question, max_rounds=6, name="delegation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="A supervisor delegates to specialist agents")
    parser.add_argument("question", nargs="?", default=QUESTION)
    parser.add_argument("--model", default=MODEL)
    args = parser.parse_args()
    MODEL = args.model

    run = supervisor.run(args.question, timeout=1200)
    print(run.status, run.workflow_id)
    if not run.ok:
        raise SystemExit(run.errors)
    for i, step in enumerate([s for s in run.result["steps"] if s["tool"] != "done"], 1):
        answer = step["result"].get("response", step["result"]) if isinstance(step["result"], dict) else step["result"]
        print(f"\nRound {i}: {step['tool']} <- {step['input']}\n  {str(answer).strip()}")
    print(f"\nRecommendation{'' if run.result.get('done') else ' (round limit reached)'}:\n"
          f"  {run.result.get('answer')}")
