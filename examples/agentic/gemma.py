#!/usr/bin/env python3
"""
The agentic patterns with Gemma 4 through Google AI Studio - the same
workflows as local_models.py, with `openai` tasks (the OpenAI-compatible
handler, endpoint `gemini`) instead of Ollama:

    python examples/agentic/gemma.py                         # all patterns
    python examples/agentic/gemma.py agent reflection        # some
    python examples/agentic/gemma.py --model gemma-4-26b-a4b-it

Needs: Gleitzeit running (`gleitzeit serve`), a `gemini` endpoint in
gleitzeit.yaml, and an API key from Google AI Studio - in the environment of
`gleitzeit serve` (GEMINI_API_KEY) or in a file only you can read:

    handlers:
      openai:
        config:
          endpoints:
            gemini:
              base_url: https://generativelanguage.googleapis.com/v1beta/openai
              api_key_env: GEMINI_API_KEY
              api_key_file: ~/.gleitzeit/gemini_api_key

    umask 077; printf '%s' 'YOUR-KEY' > ~/.gleitzeit/gemini_api_key

The worker reads the key, so it never appears in a task's parameters, the run
history or the archive. "The model is overloaded" (503) and rate limits (429)
are retried by Gleitzeit - each attempt shows in the history. The agent uses
Gemma's native function calling. (The dynamic planner is left out: the tasks
it adds are Ollama tasks.)
"""

import argparse
import sys

import gleitzeit as gz
import local_models as patterns

MODEL = "gemma-4-31b-it"


def llm(prompt, name=None, tools=None, options=None, **_ollama_only):
    """What local_models.py calls for every model call - here Gemma. (think and format are Ollama settings.)"""
    return gz.openai(prompt, MODEL, endpoint="gemini", tools=tools, name=name, timeout=300,
                     temperature=(options or {}).get("temperature"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--model", default=MODEL)
    args, rest = parser.parse_known_args()
    MODEL = patterns.MODEL = args.model
    patterns.llm = llm                      # the patterns call llm(...) when they are built
    patterns.PATTERNS.pop("dynamic_planner")
    sys.argv = [sys.argv[0]] + rest + ["--model", MODEL]
    patterns.main()
