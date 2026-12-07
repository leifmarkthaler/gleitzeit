#!/usr/bin/env python3
"""
The agentic patterns in Python, with a local model (Ollama) - no API key,
nothing leaves the machine. Each pattern is a workflow function; run all or some:

    python examples/local_models.py                      # all patterns
    python examples/local_models.py agent reflection     # some
    python examples/local_models.py --model qwen3.5:9b   # another Ollama model
    python examples/local_models.py approval --approve   # approve by itself
    python examples/local_models.py --model openai:gemma-4-31b-it   # an OpenAI-compatible endpoint

Needs: Gleitzeit running (`gleitzeit serve`) and Ollama with the model
(`ollama pull qwen3.5:4b`, or GLEITZEIT_OLLAMA_MODEL / --model). With
`openai:<model>`: an endpoint configured in gleitzeit.yaml - e.g. Gemini /
Gemma 4 via Google AI Studio, its key in a file the worker reads, never in a
task (docs/handlers/openai.md); the dynamic planner is left out (the tasks it
adds are Ollama tasks).

Small models follow instructions less reliably than large ones, so two
patterns here leave less to the model: the reflection loops decide "approved?"
in the workflow (a task reads the critique, gz.when keeps or revises), and the
agent uses the model's native tool calling (gz.ollama(..., tools=[...])) - with
qwen3.5:4b it answered 5 of 5 times correctly, against 1 of 5 when it wrote
its actions as JSON text. The runs record every step - with
a small model, check the steps, not only the answer.
"""

import argparse
import ast
import asyncio
import difflib
import operator
import os
import time

import gleitzeit as gz
from gleitzeit.client import GleitzeitClient

MODEL = os.environ.get("GLEITZEIT_OLLAMA_MODEL", "qwen3.5:4b")


def provider() -> str:
    """ollama, or openai for an OpenAI-compatible endpoint (--model openai:<model>)."""
    return "openai" if MODEL.startswith("openai:") else "ollama"


def llm(prompt, name=None, tools=None, options=None, **params):
    """One prompt to the model; the result's text is .response (also with openai:)."""
    if provider() == "openai":                 # think and format are Ollama settings
        return gz.openai(prompt, MODEL.split(":", 1)[1], tools=tools, name=name, timeout=300,
                         temperature=(options or {}).get("temperature"))
    return gz.ollama(prompt, MODEL.removeprefix("ollama:"), name=name, think=False, timeout=300,
                     tools=tools, **({"options": options} if options else {}), **params)


# ---------------------------------------------------------------- tasks

@gz.task
def lines(answer):
    """The lines of a model's answer as a list (at most 4), without bullets or numbers."""
    items = [line.strip(" -*0123456789.") for line in answer["response"].splitlines()]
    return [item for item in items if item][:4]


@gz.task
def verdict(critique):
    """Whether a critique approves: the workflow decides, not the model. The first word,
    compared exactly - a small model often adds a sentence after it ("NOT APPROVED" is not)."""
    words = critique["response"].split()
    return {"approved": bool(words) and words[0].strip(".,:;!*\"'").upper() == "APPROVED"}


@gz.task
def keep(text):
    """The text unchanged (an approved round)."""
    return text


@gz.task
def category(answer):
    """bug, question - or unclear: the first word, compared exactly ("not a bug" is no bug)."""
    words = answer["response"].split()
    word = words[0].strip(".,:;!*\"'").lower() if words else ""
    return {"category": word if word in ("bug", "question") else "unclear"}


@gz.task
def file_bug(ticket):
    return "filed as a bug"


@gz.task
def answer_from_faq(ticket):
    return "answered from the FAQ"


@gz.task
def to_a_person(ticket):
    return "unclear - passed to a person"


def not_a_bug(ticket):
    """A question goes to the FAQ; an answer that is neither bug nor question to a person."""
    return gz.when("category == 'question'", ticket, then=answer_from_faq, otherwise=to_a_person, name="question")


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
    ops = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}

    def value(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            return ops[type(node.op)](value(node.left), value(node.right))
        raise ValueError("only numbers and + - * /")

    try:
        return value(ast.parse(str(expression), mode="eval").body)
    except Exception as e:
        return f"error: {e}"


def reflect(start, about="", rounds=3, name=None):
    """Critique and revise until approved: the model critiques, the workflow
    decides (verdict) whether to keep the text or have it revised."""
    def round_(previous):
        critique = llm(f"{about}If the text below is clear, correct and under 60 words, answer only "
                       f"APPROVED. Otherwise list at most two fixes.\n\n{previous.response}", name="critique")
        return gz.when("approved == True", verdict(critique),
                       then=lambda v: keep(previous),
                       otherwise=lambda v: llm(f"Apply these fixes: {critique.response}\n\nAnswer with the "
                                               f"revised text only.\n\n{previous.response}", name="revise"),
                       name="next")
    return gz.loop(round_, start=start, until="verdict.approved == True", max_iterations=rounds, name=name)


# ---------------------------------------------------------------- patterns

@gz.workflow
def fan_out():
    """One agent per item, results in order."""
    return gz.map(lambda topic: llm(f"Explain {topic} (software) in one short sentence."),
                  ["Redis Streams", "consumer groups", "content addressing"], join="all_done")


@gz.workflow
def race():
    """Two samples, the first answer wins, the other is stopped."""
    return gz.first(lambda temperature: llm("Name one prime number above 50. Answer with the number only.",
                                            options={"temperature": temperature}), [0.1, 0.9])


def judge(i):
    return llm('Review: "Setup took two minutes and the docs answered everything." '
               "Is it positive? Answer yes or no.", name="judge", options={"temperature": 0.8})


@gz.task
def majority(judgements):
    """A strict majority of all judges - or no decision. A judge that failed or answered
    neither yes nor no is counted as invalid, not as a no."""
    answers = []
    for j in judgements:
        words = j["response"].split() if j else []
        answers.append(words[0].strip(".,:;!*\"'").lower() if words else "")
    yes, no = answers.count("yes"), answers.count("no")
    need = len(judgements) // 2 + 1
    return {"positive": True if yes >= need else False if no >= need else None,
            "yes": yes, "no": no, "invalid": len(answers) - yes - no}


@gz.workflow
def vote():
    """Three independent judgements, all of them counted: majority wins.
    (gz.quorum(2, ...) would only wait for two answers - not a majority.)"""
    return majority(gz.map(judge, [1, 2, 3], join="all_done"))


@gz.workflow
def reflection():
    """Critique and revise until approved, at most 3 rounds."""
    return reflect(llm("Write two sentences explaining what a message queue is.", name="draft"))


@gz.workflow
def router():
    """Classify, run only the matching branch."""
    ticket = llm('Ticket: "The app crashes when I upload a PDF." Is this a bug or a question? '
                 "Answer with one word.", name="classify")
    return gz.when("category == 'bug'", category(ticket), then=file_bug, otherwise=not_a_bug)


@gz.workflow
def approval():
    """A person approves before it continues."""
    draft = llm("Write a one-line announcement for a software release.", name="draft")
    ok = gz.approval("publish", after=draft, timeout=3600)
    return gz.python("result = {'text': inputs['text'], 'approved': inputs['ok'].get('approved')}",
                     name="publish", text=draft.response, ok=ok)


@gz.workflow
def planner():
    """An agent decides the subtasks, a worker per subtask, a summary."""
    topics = lines(llm("List 3 subtopics of workflow orchestration. One per line, nothing else.", name="plan"))
    notes = gz.map(lambda topic: llm(f"Explain '{topic}' in one sentence."), topics, join="all_done",
                   name="research")
    return llm(f"Combine these notes into one short paragraph:\n{notes}", name="summary")


_DISPATCH = """
import asyncio
from gleitzeit.client import GleitzeitClient

topics = [line.strip(" -*0123456789.") for line in inputs["plan"].splitlines() if line.strip(" -*0123456789.")][:4]
ask = lambda prompt: {"model": inputs["model"], "think": False, "prompt": prompt}
tasks = [{"name": f"research_{i}", "type": "ollama", "timeout": 300,
          "params": ask(f"Explain '{t}' in one sentence.")} for i, t in enumerate(topics)]
tasks.append({"name": "summary", "type": "ollama", "timeout": 300,
              "depends_on": [t["name"] for t in tasks],
              "params": ask("Combine these notes into one short paragraph:\\n"
                            + "\\n".join("$${%s.response}" % t["name"] for t in tasks))})

async def add():
    async with GleitzeitClient() as client:
        return await client.add_tasks(inputs["run"], tasks, author="planner")

added = asyncio.run(add())
result = {"topics": topics, "added": [t["name"] for t in added["tasks"]]}
"""


@gz.workflow
def dynamic_planner():
    """The agent changes the graph itself: a task adds tasks to its own run."""
    plan = llm("List 3 subtopics of workflow orchestration. One per line, nothing else.", name="plan")
    gz.python(_DISPATCH, name="dispatch", run="${workflow.id}", plan=plan.response,
              model=MODEL.removeprefix("ollama:"))


@gz.workflow
def answer_and_review():
    """Per question a draft, then critique and revise until approved."""
    def answer(question):
        draft = llm(f"Answer in two sentences for a beginner: {question}", name="draft")
        return reflect(draft, about=f"Question: {question}\n", rounds=2, name="polish")
    return gz.map(answer, ["What is a consumer group in Redis Streams?",
                           "Why does content addressing make a history tamper-evident?"],
                  join="all_done", name="per_question")


@gz.workflow
def agent():
    """Each round the model calls a tool (native tool calling) or answers, until it answers."""
    def decide(state):
        return llm("Answer the question in the state. Use the tools for every fact and every calculation - "
                   "never your own knowledge. The steps so far show what the tools returned. When you know "
                   f"the answer, reply with it in one sentence.\n\nState:\n{state}",
                   name="decide", tools=[lookup, calc])
    return gz.agent(decide, tools=[lookup, calc], max_rounds=8,
                    question="How much higher is Mount Everest than Mont Blanc, in metres? Double that.")


PATTERNS = {"fan_out": fan_out, "race": race, "vote": vote, "reflection": reflection, "router": router,
            "approval": approval, "planner": planner, "dynamic_planner": dynamic_planner,
            "answer_and_review": answer_and_review, "agent": agent}


# ---------------------------------------------------------------- running

def text(value):
    """Model results as their text, for printing."""
    if isinstance(value, dict) and "response" in value:
        return value["response"].strip()
    if isinstance(value, list):
        return [text(v) for v in value]
    return value


async def run_approval(auto_approve):
    workflow_id = approval.submit()
    async with GleitzeitClient() as client:
        deadline = time.time() + 600           # the draft takes seconds; it may also fail
        while (status := (await client.get_workflow_status(workflow_id)).status) != "waiting":
            if status not in ("pending", "running", "scheduled", "paused"):
                return status, f"(ended before the approval: {status})"
            if time.time() > deadline:
                return status, "(not waiting for the approval after 10 minutes)"
            await asyncio.sleep(1)
        if auto_approve:
            await client.send_signal(workflow_id, "publish", {"approved": True})
        else:
            print(f"   waiting - approve with:\n   gleitzeit signal send {workflow_id} publish "
                  "--payload '{\"approved\": true}'")
        status = await client.wait_for_workflow(workflow_id, timeout=3600)
        tasks = {t["name"]: t for t in await client.get_workflow_tasks(workflow_id)}
        return status.status, await client.get_task_result(tasks["publish"]["task_id"], workflow_id)


def main():
    global MODEL
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("patterns", nargs="*", metavar="pattern",
                        help=f"default: all - {', '.join(PATTERNS)}")
    parser.add_argument("--model", default=MODEL, help=f"an Ollama model (default {MODEL}) or openai:<model>")
    parser.add_argument("--approve", action="store_true", help="approve the approval pattern by itself")
    args = parser.parse_args()
    unknown = [p for p in args.patterns if p not in PATTERNS]
    if unknown:
        parser.error(f"unknown pattern(s) {', '.join(unknown)} - choose from {', '.join(PATTERNS)}")
    MODEL = args.model
    chosen = args.patterns or list(PATTERNS)
    if provider() == "openai" and "dynamic_planner" in chosen:
        chosen.remove("dynamic_planner")       # the tasks it adds to its run are Ollama tasks
        print("dynamic_planner: left out with an openai: model")
    for name in chosen:
        started = time.time()
        if name == "approval":
            status, result = asyncio.run(run_approval(args.approve))
        else:
            run = PATTERNS[name].run(timeout=900)
            try:
                # the dynamic planner's summary is a task the run added to itself
                status, result = run.status, run["summary"] if name == "dynamic_planner" else run.result
            except gz.TaskFailed as e:
                status, result = run.status, f"(no result: {e}) {run.errors}"
        print(f"{name:18} {status:22} {time.time() - started:4.0f}s  {str(text(result))[:200]}")
        if name.startswith("agent") and isinstance(result, dict):
            for step in result["steps"]:
                print(f"{'':20}{step['tool']}({step['input']!r}) -> {step['result']}")


if __name__ == "__main__":
    main()
