#!/usr/bin/env python3
"""
Structured decisions with gz.model_decision: two actors in one decision moment, each with its own
prompt and permitted choices, then the offline check of the recorded decisions.

    python examples/model_decision.py                         # ollama:qwen3:4b
    python examples/model_decision.py --model ollama:qwen3.5:9b
    python examples/model_decision.py --model openai:gemini/gemma-4-31b-it

Needs: Gleitzeit running (`gleitzeit serve`) and the model - Ollama with it pulled, or an
OpenAI-compatible endpoint configured in gleitzeit.yaml under that alias (docs/handlers/openai.md).
Gleitzeit runs the decisions; who gets a contested resource is the caller's rule (here: the
first accepted proposal in item order), never the model's or Gleitzeit's.
"""

import argparse
import asyncio
import json
import os

import gleitzeit as gz

CHOICE = {"type": "object", "required": ["choice", "resource"], "additionalProperties": False,
          "properties": {"choice": {"enum": ["open", "defer", "stop"]}, "resource": {"type": "string"}}}
NO_OPEN = {**CHOICE, "properties": {**CHOICE["properties"], "choice": {"enum": ["defer", "stop"]}}}

ACTORS = [
    {"prompt": "You run unit A. Bay-1 is free. Answer only with JSON: choice (open, defer or stop) "
               "and resource.", "schema": CHOICE, "options": {"temperature": 0, "seed": 1}},
    {"prompt": "You run unit B. Bay-1 is free; you may not open. Answer only with JSON: choice "
               "(defer or stop) and resource.", "schema": NO_OPEN, "options": {"temperature": 0, "seed": 2}},
]


def moment(model: str):
    @gz.workflow
    def decision_moment(items):
        gz.map(lambda it: gz.model_decision(model, it.prompt, it.schema, options=it.options),
               items, name="decisions")
    return decision_moment


def options_for(model: str):
    """Ollama settings as given; a hosted model gets max_tokens instead of sampling options."""
    if model.startswith("openai:"):
        return [{**a, "options": {"max_tokens": 128}} for a in ACTORS]
    return ACTORS


def allocate(decisions):
    """The caller's rule for a contested resource - here: the first accepted proposal wins."""
    taken, outcome = set(), []
    for d in decisions:
        p = d["proposal"] if d["status"] == "accepted" else None
        if p and p["choice"] == "open" and p["resource"] not in taken:
            taken.add(p["resource"])
            outcome.append("granted " + p["resource"])
        elif p:
            outcome.append(p["choice"] if p["choice"] != "open" else "refused (taken)")
        else:
            outcome.append(f"no proposal ({d['rejection']['stage']}: {d['rejection']['reason']})")
    return outcome


async def check(run_id: str):
    import redis.asyncio as aioredis
    from gleitzeit import decisions
    r = aioredis.from_url(os.environ.get("REDIS_URL", "redis://localhost:6379"))
    try:
        return await decisions.check_run(r, run_id)
    finally:
        await r.aclose()


def main(model: str = "ollama:qwen3:4b", api_url=None, timeout: int = 300):
    run = moment(model).run(options_for(model), api_url=api_url, timeout=timeout)
    if not run.ok:
        raise SystemExit(f"the run failed: {run.errors}")
    results = list(run["decisions"])
    for actor, d, outcome in zip("AB", results, allocate(results)):
        print(f"unit {actor}: {d['status']:<8} {json.dumps(d['proposal'])}  -> {outcome}")
    report = asyncio.run(check(run.workflow_id))
    print("offline check:", "verified" if report["verified"] else report["counts"])
    return run, results, report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default=os.environ.get("GLEITZEIT_DECISION_MODEL", "ollama:qwen3:4b"))
    args = parser.parse_args()
    main(args.model)
