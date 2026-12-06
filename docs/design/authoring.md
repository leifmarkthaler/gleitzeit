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
review = critique(p, phrases)
gz.when(review.approved, then=phrases, otherwise=revise)
gz.when(review.score > 0.8, ...)                  # comparisons too
gz.stop_when(review.approved)                    # in a loop's body: end after this round
```

- A comparison of references (`review.score > 0.8`, `review.label == "bug"`,
  `review.approved` alone, `&` / `|` / `~` for and / or / not, `gz.len(x)`)
  builds a **condition** - an object the builder turns into the expression
  the server evaluates. Today such comparisons raise; then they build.
- What stays forbidden is *using* a result as a value: `if review.approved:`
  (Python asks for a bool - there is none yet) keeps failing at build time,
  now with the way out: "decide with gz.when(review.approved, ...); end a
  loop with gz.stop_when(...)".
- `gz.stop_when(condition)` inside a loop's body says when the loop ends - next
  to the result it is about, instead of an `until` that names a task of the
  body. `until="..."` (a string) stays for YAML and existing code.
- A branch that only passes a result on is that result (`then=phrases`); a
  branch that must *do* something is a small named function, called only in
  that branch:

```python
def revise():                                    # runs only when the review wants fixes
    return fix(p, phrases, review.fixes)

gz.when(review.approved, then=phrases, otherwise=revise)
```

  Named functions read better than lambdas, and a function (not a call) is
  what tells the builder "only in this branch" - `otherwise=fix(...)` would
  add the task unconditionally.
- Lambdas are not needed for any of it; they could be accepted too
  (`lambda r: r.approved`), but the documentation shows the forms above.

**Solves 4.**

## 3. A loop that carries a value - and the rest by closure

```python
def per_procedure(p):
    def round(phrases):                               # the previous round's phrases
        review = critique(p, phrases)
        gz.stop_when(review.approved)

        def revise():
            return fix(p, phrases, review.fixes)

        return gz.when(review.approved, then=phrases, otherwise=revise)   # keep them - or fix
    final = gz.loop(round, start=write(p), max_iterations=2)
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
            gz.stop_when(review.approved)

            def revise():
                return fix(p, phrases, review.fixes)

            return gz.when(review.approved, then=phrases, otherwise=revise)
        final = gz.loop(round, start=write(p), max_iterations=2)
        return check(final)
    return catalog(gz.map(per_procedure, procedures, join="all_done"))
```

About 35 lines of orchestration instead of 70 - fewer than the CrewAI
version, the control flow visible in one place, no string labels, no glue
tasks, no `name=`, no lambdas. The definition it builds is the same shape as today's:
map → loop → when; every step recorded, replayable, on the workers.

## 5. Build-time checks that say what to write

- A body task named like the loop / map around it (FINDINGS #8) - refused by
  the builder already, not only by the server.
- A condition the server cannot evaluate (a call, `and` / `or` instead of
  `&` / `|`); a branch given as a call (`otherwise=fix(...)` - a task added
  unconditionally) instead of a function; a `returns=` the provider cannot
  give; a prompt function that returns no string.
- The existing message for using a result as a value gets the alternatives:
  "decide with gz.when(review.approved, ...), end a loop with
  gz.stop_when(...)".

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
3. Conditions on references (comparisons build conditions), `gz.stop_when`,
   named branch functions - builder only.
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
- **Conditions: how much Python?** Comparisons, and / or / not, `gz.len`, `in`
  - what the server's expressions support; anything else is refused at build
  time. Growing the expression language is a separate decision.
- **`&` / `|` instead of `and` / `or`** - Python's `and` / `or` cannot be
  overloaded (they ask for a bool, which `if` would too). The message for
  `review.approved and ...` says to use `&`.
- **Where do prompt constants live?** Plain module constants, as now - no
  template system of Gleitzeit's own.
