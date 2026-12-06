# Design: workflows that are easy to write

Status: **draft** - for discussion, nothing built yet. If a workflow is not
easy to write, people will not use Gleitzeit, whatever it records underneath.

## Why

The same task - per procedure write → critique → fix (at most 2 rounds) →
check, all procedures in parallel - written three ways
(playground/entlassbrief: `step2_phrases.py`, `compare/`):

| | orchestration code | reads like |
|---|---|---|
| Gleitzeit | 70 lines | a builder: references, glue tasks, names, nested closures |
| LangGraph | 56 lines | a state machine: nodes and edges |
| CrewAI | 61 lines | methods with decorators - the cleanest to read |

Gleitzeit's runs give more (every step recorded and verifiable, replay with
reuse, workers, a UI) - but the code is the first thing people see. What made
step 2 harder to write than it should be:

1. **Glue tasks for model output.** Two of the six task functions
   (`as_phrases`, `judge`) only turn a model's text into data. In CrewAI the
   call returns the data.
2. **`name=` everywhere** - seven of the twelve calls, else all model calls
   are called `claude`. The names matter (the UI, `until`, the report) but
   most could be derived.
3. **A helper per model.** `claude()` wraps `gz.shell("claude", "-p", ...)`;
   switching to Ollama meant a second branch and reading `.stdout` or
   `.response`.
4. **Conditions as strings.** `gz.when("approved == True", ...)`,
   `until="verdict.approved == True"` - a typo is found when the run runs.
5. **State carried by hand.** The loop's value had to carry everything
   (`{"procedure", "phrases", "approved"}`) so the next round has it; `judge`
   merged dicts to keep it together.
6. **Nesting.** Closures three deep (`per_procedure` → `review_round` →
   `fix`) so each level sees the procedure.

What is fine and stays: workflows are plain Python functions that *build* a
definition (data) - it is what makes runs recordable, replayable and
distributable. References in f-strings (`f"...{draft}"` → `${draft}`) work
and read well. Using a result as a value (`if verdict.approved:`) already
fails at build time with a clear message.

## Goals

- A workflow reads like the code a reader would write without Gleitzeit -
  about as short as the CrewAI version, without its string labels.
- Still a definition: everything recorded, replayable, distributable - no
  code that runs only in the submitting process.
- Mistakes at build time, with a message that says what to write instead.
- Additive: today's API keeps working; the new forms compile to the same
  definitions (`map`, `loop`, `when`, tasks).

## 1. Model calls as functions

A model, configured once; a prompt is a function that returns the text; its
name is the task's name:

```python
haiku = gz.model("claude-cli:haiku")          # the Claude Code CLI (a shell task underneath)
local = gz.model("ollama:qwen3.5:4b")          # an Ollama task
gpt   = gz.model("openai:gpt-x", endpoint="work")   # the openai handler, a named endpoint

@haiku.prompt(returns="json")
def critique(p, phrases):
    return REVIEW_PROMPT.format(de=p["de"], phrases=phrases, placeholders=PLACEHOLDERS)
```

- Calling `critique(p, draft)` in a workflow adds one task named `critique`
  (several calls: `critique`, `critique_2`, ... - or `name=` when it matters).
  The function runs at build time with references, like a workflow function.
- `returns="json"`: the task's result **is** the parsed JSON - tolerant of
  ```fences``` and text around it, as the glue tasks were; a reply without
  JSON fails the task (and is retried like any failure). `returns="text"`
  (default): the text. Later: `returns=SomePydanticModel` - validated, its
  fields known at build time.
- The same for every provider: switching the model is one line
  (`haiku` → `local`); the result's shape does not change (no `.stdout` vs
  `.response`).
- Provider options (`timeout`, `retry`, `system`, `temperature`, `think`)
  on `gz.model(...)` or per prompt.
- `model.use("ollama:qwen3.5:4b")` before building switches what the prompts
  run on - e.g. from a command-line flag - without touching them.
- `workflow.run(..., labels=[...])` - labels per run in Python (today only
  through `GLEITZEIT_LABELS` or the client).
- Underneath: the existing task types (`shell`, `ollama`, `openai`) with a
  new `extract: json` parameter on their results - so a YAML definition gets
  the same: `type: ollama ... extract: json`.

**Solves 1, 2, 3.**

## 2. Conditions as Python

```python
gz.when(review, lambda r: r.approved, then=..., otherwise=...)
gz.loop(round, start=draft, until=lambda r: r.critique.approved, max_iterations=2)
```

- The lambda is translated at build time into the expression the server
  evaluates (`approved == True`). Supported: attribute and item access,
  comparisons, `and` / `or` / `not`, `len`, `in`, constants - what
  validation expressions support today. Anything else (a function call, a
  loop) is refused at build time: "gz.when: only comparisons of the result's
  fields can be decided on the server - got a call to foo()".
- `until` gets the round's results by task name (`r.critique`, as the string
  form today) - a typo is an attribute error when the workflow is built, not
  a run that never stops.
- Strings stay allowed (YAML, existing code).

**Solves 4.**

## 3. A loop that carries a value - and the rest by closure

```python
def per_procedure(p):
    def round(phrases):                               # the previous round's phrases
        review = critique(p, phrases)
        return gz.when(review, lambda r: r.approved,
                       then=lambda r: phrases,            # keep them
                       otherwise=lambda r: fix(p, phrases, r.fixes))
    final = gz.loop(round, start=write(p), until=lambda r: r.critique.approved, max_iterations=2)
    return check(final)
```

- The loop's value is just the phrases - not a hand-built record: what a round
  needs from outside (`p`) comes by closure, which Python readers expect.
- `then` / `otherwise` may return an existing result (`phrases`) - no
  `keep` task that only passes it on (the builder records "this branch's
  result is that task's").
- One closure level less (`fix` is a prompt function), and the remaining two
  are the ordinary Python shape of "for each procedure, repeat".

**Solves 5, 6 (mostly).**

## 4. Step 2, rewritten

```python
haiku = gz.model("claude-cli:haiku", timeout=300, retry=2)

@haiku.prompt(returns="json")
def write(p):
    return WRITE_PROMPT.format(de=p["de"], en=p["en"], region=p["region"], bereich=p["bereich"],
                               sections=SECTIONS_TEXT, placeholders=PLACEHOLDERS)

@haiku.prompt(returns="json")
def critique(p, phrases):
    return REVIEW_PROMPT.format(de=p["de"], phrases=phrases, placeholders=PLACEHOLDERS)

@haiku.prompt(returns="json")
def fix(p, phrases, fixes):
    return FIX_PROMPT.format(de=p["de"], phrases=phrases, fixes=fixes, placeholders=PLACEHOLDERS)

@gz.task
def check(phrases):
    ...                                    # as today (sections, placeholders)

@gz.task
def catalog(results):
    ...

@gz.workflow
def phrases(procedures):
    def per_procedure(p):
        def round(phrases):
            review = critique(p, phrases)
            return gz.when(review, lambda r: r.approved, then=lambda r: phrases,
                           otherwise=lambda r: fix(p, phrases, r.fixes))
        final = gz.loop(round, start=write(p), until=lambda r: r.critique.approved, max_iterations=2)
        return check(final)
    return catalog(gz.map(per_procedure, procedures, join="all_done"))
```

About 35 lines of orchestration instead of 70 - fewer than the CrewAI
version, the control flow visible in one place, no string labels, no glue
tasks, no `name=`. The definition it builds is the same shape as today's:
map → loop → when; every step recorded, replayable, on the workers.

## 5. Build-time checks that say what to write

- A body task named like the loop / map around it (FINDINGS #8) - refused by
  the builder already, not only by the server.
- A lambda that cannot run on the server; a `returns=` the provider cannot
  give; a prompt function that returns no string.
- The existing message for using a result as a value gets the alternatives:
  "decide with gz.when(result, lambda r: ...), repeat with gz.loop(...)".

## 6. Documentation

- "Gleitzeit for LangGraph / CrewAI users": the concepts side by side (node
  → task, conditional edge → `gz.when`, `Send` → `gz.map`, router + labels →
  `gz.when` / `gz.loop`, checkpointer → the run graph), and step 2 in all
  three (playground/entlassbrief/compare, cleaned up).
- docs/PYTHON_API.md starts with a model call and a loop - not with
  `@gz.task` and references.

## Not in this design

- **A class-based flow** (`class Phrases(gz.Flow)` with decorated methods) -
  CrewAI's shape. It reads well for linear pipelines, but control flow by
  decorator and label hides the graph, and sections 1-3 get most of its
  readability without it. Decide after 1-3 are in use.
- **Running workflow code at run time** (LangGraph's model: arbitrary Python
  between steps, in the caller's process) - it would give up recording,
  replay with reuse and distribution, which are the reason to use Gleitzeit.
  Python that should run at run time is a `@gz.task`.

## Order

1. `extract: json` on model and shell tasks (server side, YAML too) - small,
   useful alone.
2. `gz.model(...)` and `@model.prompt(returns=)` (Claude CLI, Ollama,
   OpenAI-compatible) - builder only.
3. Lambda conditions for `gz.when` and `until` - builder only (an AST walk).
4. Branches that return an existing result (no pass-through task).
5. The builder's own checks (section 5); the docs (section 6); step 2 and
   the examples rewritten with the new forms.

Each step is useful on its own and keeps today's API.

## Open questions - with suggested answers

- **`returns="json"` - the result is the data, or `{text, json}`?** The data:
  that is what people want downstream; the raw text stays in the task's
  record (its attempts) for the audit.
- **Model ids as strings (`"ollama:qwen3.5:4b"`) or objects?** Strings for
  the common case, a provider object for options - both build the same.
- **Lambdas: how much Python?** Only what the server's expressions support -
  refused at build time otherwise. Growing the expression language is a
  separate decision.
- **Where do prompt constants live?** Plain module constants, as now - no
  template system of Gleitzeit's own.
