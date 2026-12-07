#!/usr/bin/env python3
"""
agent_loop.yaml in Python, with gz.agent: each round the model picks a tool
(or answers), the tool runs as its own task, until it answers.

    python examples/agent_loop.py

Needs: Gleitzeit running (`gleitzeit serve`) and the Claude Code CLI.
One call with Haiku per round (about 4).
"""

import ast
import difflib
import json
import operator

import gleitzeit as gz


@gz.task
def lookup(name):
    """A fact from the knowledge base, e.g. "mount everest height"."""
    facts = {"mount everest height": "8849 m", "mont blanc height": "4806 m",
             "k2 height": "8611 m", "zugspitze height": "2962 m"}
    match = difflib.get_close_matches(str(name).strip().lower(), facts, n=1, cutoff=0.6)
    return facts[match[0]] if match else f"no fact for '{name}'"


@gz.task
def calc(expression):
    """An arithmetic expression with numbers and + - * /, e.g. "(2 + 3) * 4"."""
    ops = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.Div: operator.truediv, ast.USub: operator.neg}

    def value(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            return ops[type(node.op)](value(node.left), value(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in ops:
            return ops[type(node.op)](value(node.operand))
        raise ValueError("only numbers and + - * /")

    try:
        return value(ast.parse(str(expression), mode="eval").body)
    except Exception as e:
        return f"error: {e}"


def decide(state):
    """One model call per round; `state` has the question, the tools and the steps so far."""
    return gz.shell("claude", "-p",
                    "You answer a question with the tools listed in the state below. Reply with exactly "
                    'one JSON object and nothing else: {"tool": "<a tool name>" | "done", "input": "..."}. '
                    'With "done", "input" is the final answer.\n\n'
                    f"State (question, tools, steps so far with their results):\n{state}",
                    "--model", "haiku", "--tools", "", name="decide", timeout=180)


@gz.workflow
def agent_loop(question):
    return gz.agent(decide, tools=[lookup, calc], question=question, max_rounds=6)


if __name__ == "__main__":
    run = agent_loop.run("How much higher is Mount Everest than Mont Blanc, in metres? "
                         "Give the difference doubled.", timeout=900)
    if not run.ok:
        raise SystemExit(f"{run.status}: {run.errors}")
    state = run.result
    print(run.status, "- answer:", state["answer"])
    for step in state["steps"]:
        print(f'  {step["tool"]}({json.dumps(step["input"])}) -> {step["result"]}')
