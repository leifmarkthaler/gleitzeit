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

## 2. Conditions written on results - no strings, no lambdas

```python
verdict = critique(p, phrases)
verdict.approved                       # a condition
verdict.score > 0.8                    # comparisons too
(verdict.score > 0.8) & ~verdict.flagged
```

- A comparison of references (`verdict.score > 0.8`, `verdict.label == "bug"`,
  `verdict.approved` alone, `&` / `|` / `~` for and / or / not, `gz.len(x)`)
  builds a **condition** - an object the builder turns into the expression
  the server evaluates. Today such comparisons raise; then they build.
- What stays forbidden is *using* a result as a value: `if verdict.approved:`
  (Python asks for a bool - there is none yet) keeps failing at build time,
  now with the way out: "run a step only sometimes with
  `fix(..., unless=verdict.approved)`; end a repeat with
  `gz.stop_when(...)`".
- Conditions are used by `when=` / `unless=` (section 3), `gz.stop_when`
  (section 4) and the explicit `gz.when(condition, then=, otherwise=)`.
  Strings (`until="..."`) stay for YAML and existing code.

**Solves 4.**

## 3. Steps that run only sometimes - `when=`, `unless=`, `.or_else()`

```python
fixed = fix(p, phrases, verdict.fixes, unless=verdict.approved)
return fixed.or_else(phrases)          # the fixed phrases - or, approved, the unchanged ones
```

- Every task call - a prompt, `@gz.task`, `gz.shell`, ... - takes `when=` or
  `unless=` with a condition: the step runs only if it holds; else it is
  skipped (and recorded as skipped).
- `result.or_else(other)`: the result if its step ran, else `other` - an
  existing result or a constant. One step deeper: `a.or_else(b).or_else(c)`.
- Underneath what Gleitzeit does today: a validation task gates the step
  (`on_failure: skip`), a collector takes the first that completed. Written
  as one line that says what it means.
- The explicit form stays: `gz.when(condition, then=..., otherwise=...)`,
  with a function for a branch that must do something (`otherwise=revise`;
  a call, `otherwise=fix(...)`, would add the task unconditionally - refused
  at build time).

**Solves 5 - the round's value is just the phrases, no record carried by hand, no `keep` task.**

## 4. Control flow as decorators - read top to bottom

```python
@gz.for_each(procedures)                 # in parallel, one per procedure
def results(p):
    ...

@gz.repeat(start=draft, at_most=2)       # rounds, starting with the draft
def reviewed(phrases):
    ...
    gz.stop_when(verdict.approved)       # no further round
```

- The word that says what happens comes first - "for each procedure",
  "repeat at most twice" - and the body follows, as in a `for` loop. Today
  the body comes first and `gz.map(per_procedure, ...)` / `gz.loop(round,
  ...)` below says what it was.
- The decorator **replaces the function with its result**: after
  `@gz.for_each(procedures)`, `results` is the list of the bodies' results;
  after `@gz.repeat(...)`, `reviewed` is the last round's result. So
  `catalog(results)` and `check(reviewed)` read as they should. (One sentence
  in the docs; the function is called once, when the workflow is built, as
  workflow functions are now.)
- `@gz.for_each(items, join="all_done", max_items=...)` = `gz.map`;
  `@gz.repeat(start=, at_most=)` = `gz.loop(max_iterations=)`;
  `gz.stop_when(condition)` in the body = the loop's `until`.
- What a body needs from outside (`p`) comes by closure, as in any Python
  function.
- The explicit forms stay (`gz.map`, `gz.loop`, `gz.when`) - the decorators
  build the same definition.

**Solves 6 - and the reading order.**

## 5. Step 2, rewritten

```python
model = gz.model("claude-cli:haiku", timeout=300, retry=2)

@model.prompt(returns="json")
def write(p):
    return WRITE_PROMPT.format(de=p["de"], en=p["en"], region=p["region"], bereich=p["bereich"],
                               sections=SECTIONS_TEXT, placeholders=PLACEHOLDERS)

@model.prompt(returns="json")
def critique(p, phrases):
    return REVIEW_PROMPT.format(de=p["de"], phrases=phrases, placeholders=PLACEHOLDERS)

@model.prompt(returns="json")
def fix(p, phrases, fixes):
    return FIX_PROMPT.format(de=p["de"], phrases=phrases, fixes=fixes, placeholders=PLACEHOLDERS)

@gz.task
def check(procedure, phrases):
    ...                                    # as today (sections, placeholders)

@gz.task
def catalog(results):
    ...

@gz.workflow
def phrases(procedures):

    @gz.for_each(procedures)                         # in parallel, one per procedure
    def results(p):

        @gz.repeat(start=write(p), at_most=2)        # review rounds, starting with the draft
        def reviewed(phrases):
            verdict = critique(p, phrases)
            gz.stop_when(verdict.approved)           # approved: no further round
            fixed = fix(p, phrases, verdict.fixes, unless=verdict.approved)
            return fixed.or_else(phrases)            # the fixed phrases - or, approved, unchanged

        return check(p["de"], reviewed)

    return catalog(results)
```

It reads top to bottom: for each procedure - repeat at most twice, starting
with the draft - critique, stop when approved, fix unless approved, else keep
- check - one catalog. About 40 lines instead of 70, fewer than the CrewAI
version, the whole control flow in one place: no string labels, no glue
tasks, no `name=`, no lambdas. The definition it builds is the same shape as
today's - map → loop → a gated task and a collector; every step recorded,
replayable, on the workers.

## 6. Build-time checks that say what to write

- A body task named like the loop / map around it (FINDINGS #8) - refused by
  the builder already, not only by the server.
- A condition the server cannot evaluate (a call, `and` / `or` instead of
  `&` / `|`); a branch given as a call (`otherwise=fix(...)` - a task added
  unconditionally) instead of a function; a `returns=` the provider cannot
  give; a prompt function that returns no string.
- The existing message for using a result as a value gets the alternatives:
  "run a step only sometimes with `unless=` / `when=`, end a repeat with
  gz.stop_when(...)".
- `gz.stop_when` outside a `@gz.repeat` body; two of them in one body.

## 7. Documentation

- "Gleitzeit for LangGraph / CrewAI users": the concepts side by side (node
  → task, conditional edge → `gz.when`, `Send` → `gz.map`, router + labels →
  `gz.when` / `gz.loop`, checkpointer → the run graph), and step 2 in all
  three (playground/entlassbrief/compare, cleaned up).
- docs/PYTHON_API.md starts with a model call and a loop - not with
  `@gz.task` and references.

## Not in this design

- **A class-based flow** (`class Phrases(gz.Flow)` with methods wired by
  decorators and labels) - CrewAI's shape. The decorators here are
  different: they sit inline, in the order things happen, and name what
  happens (`for_each`, `repeat`) - the graph stays readable top to bottom;
  CrewAI's routers and string labels spread it over methods.
- **Running workflow code at run time** (LangGraph's model: arbitrary Python
  between steps, in the caller's process) - it would give up recording,
  replay with reuse and distribution, which are the reason to use Gleitzeit.
  Python that should run at run time is a `@gz.task`.

## Order

1. `extract: json` on model and shell tasks (server side, YAML too) - small,
   useful alone.
2. `gz.model(...)` and `@model.prompt(returns=)` (Claude CLI, Ollama,
   OpenAI-compatible) - builder only.
3. Conditions on references (comparisons build conditions); `when=` /
   `unless=` on every task call and `.or_else()` - builder only.
4. `@gz.for_each`, `@gz.repeat` and `gz.stop_when` - builder only.
5. The builder's own checks (section 6); the docs (section 7); step 2 and
   the examples rewritten with the new forms.

Each step is useful on its own and keeps today's API.

## Open questions - with suggested answers

- **A decorator that replaces the function with its result** - unusual in
  Python. Decided (2026-12-07): yes - it reads top to bottom, and the user
  likes decorators; one sentence in the docs explains it.

- **`returns="json"` - the result is the data, or `{text, json}`?** The data:
  that is what people want downstream; the raw text stays in the task's
  record (its attempts) for the audit.
- **Model ids as strings (`"ollama:qwen3.5:4b"`) or objects?** Strings for
  the common case, a provider object for options - both build the same.
- **Conditions: how much Python?** Comparisons, and / or / not, `gz.len`, `in`
  - what the server's expressions support; anything else is refused at build
  time. Growing the expression language is a separate decision.
- **`&` / `|` instead of `and` / `or`** - Python's `and` / `or` cannot be
  overloaded (they ask for a bool, which `if` would too). The message for
  `review.approved and ...` says to use `&`.
- **Where do prompt constants live?** Plain module constants, as now - no
  template system of Gleitzeit's own.
