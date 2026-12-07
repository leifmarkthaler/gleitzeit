# Design: workflows that are easy to write

Status: **draft** - for discussion, nothing built yet. If a workflow is not
easy to write, people will not use Gleitzeit, whatever it records underneath.

## Why

The same task - per procedure write → critique → fix (at most 2 rounds) →
check, all procedures in parallel - written several ways
(playground/entlassbrief):

| | file | reads like |
|---|---|---|
| Gleitzeit today | `step2_phrases.py` - 70 lines of orchestration | a builder: references, glue tasks, names, nested closures |
| LangGraph | `compare/langgraph_phrases.py` - 56 | a state machine: nodes and edges |
| CrewAI | `compare/crewai_phrases.py` - 61 | methods with decorators and string labels |
| this design | `step2_schemas.py` - prompts, schemas, a 5-line workflow | the prompts and the expected answers; the workflow says what happens |

Gleitzeit's runs give more (every step recorded and verifiable, replay with
reuse, workers, a UI) - but the code is the first thing people see. What made
step 2 harder to write than it should be - boilerplate *between* the parts
that are specific to the task:

1. **Prompt wrappers.** A prompt constant, a function that repeats its
   parameters and `.format()`s it, fixed values passed on every call.
2. **Glue tasks for model output** (`as_phrases`, `judge`): text into data.
3. **A helper per model** (`claude()` around `gz.shell`, `.stdout` vs
   `.response` when switching to Ollama), and `name=` on most calls.
4. **The check written by hand** - required sections, allowed placeholders:
   what pydantic does, done again, as a task of its own.
5. **The review loop written by hand** - repeat, stop when approved, fix
   unless approved, keep otherwise: a common pattern (reflection), rebuilt
   for every workflow, with its state carried in a hand-made record.
6. **Conditions as strings** (`"verdict.approved == True"`), closures three
   deep, a reading order from the inside out.

What is specific to the task is the **prompts**, the **shape of the
answers** and the **flow**. The design makes those three the code - and the
rest Gleitzeit's job.

What is fine and stays: a workflow is a Python function that *builds* a
definition (data) - what makes runs recordable, replayable and
distributable. Using a result as a value (`if verdict.approved:`) fails at
build time with a clear message.

## Goals

- The code shows the prompts, the answers' shape and the flow - mostly
  self-explanatory, even if somewhat longer than the shortest form.
- Still a definition: everything recorded, replayable, distributable - no
  code that runs only in the submitting process.
- Mistakes at build time, with a message that says what to write instead.
- Additive: today's API keeps working; the new forms compile to the same
  definitions (tasks, `map`, `loop`, `when`).

## 1. Prompts as templates

A model, configured once; a prompt is its text - a template - and calling it
is a step:

```python
model = gz.model("claude-cli:haiku", timeout=300, retry=2)   # the Claude Code CLI
# gz.model("ollama:qwen3.5:4b"), gz.model("openai:gpt-x", endpoint="work")

critique = model.prompt("""
    Prüfe diese Textbausteine für Entlassbriefe als erfahrene Oberärztin.
    Eingriff: {procedure.de}
    Bausteine: {phrases}
    Kriterien: medizinisch plausibel, generisch (nur die Platzhalter {placeholders}), Arztbrief-Stil.
    """, returns=Verdict, placeholders=", ".join(PLACEHOLDERS))

verdict = critique(procedure=procedure, phrases=draft)     # one step, named "critique"
```

- **Template syntax is Python's** `str.format`: `{field}`, `{value.field}`;
  `{{` / `}}` literal braces. No template language of Gleitzeit's own. The
  text is dedented and stripped.
- **Values bound in `model.prompt(...)`** (`placeholders=`) are filled in for
  every call; the call passes the rest by name. A field neither bound nor
  passed is an error at build time ("critique: {phrases} has no value").
- **The step's name** is the variable's name (`critique`) - several calls:
  `critique`, `critique_2`, ...; `name=` only when it should say more.
- **`returns=`**: `"text"` (default), `"json"` (parsed, tolerant of ```fences```
  and text around it), or a schema (section 2).
- **Every provider gives the same result shape** - switching the model is one
  line, or `model.use("ollama:qwen3.5:4b")` before building (a command-line
  flag) without touching the prompts.
- **A function form** for prompts that need logic to build their text:
  `@model.prompt(returns=...)` on a function returning the text.
- `workflow.run(..., labels=[...])` - labels per run in Python.
- Underneath: the existing task types (`shell`, `ollama`, `openai`) plus a new
  `extract: json` on their results (YAML too).

## 2. Results with a shape - checks instead of check tasks

### Two stages, kept apart

Checking a model's answer is two different questions (decided 2026-12-07):

**Stage 1 - is it valid JSON?** Mechanical, the same for every workflow -
done by the server, in the task itself (`extract: json`), never by user
code. The workflow says what happens when it is not:

```python
write = model.prompt("""...""", returns="json", invalid_json=gz.retry(3))   # ask again, up to 3 times
write = model.prompt("""...""", returns="json", invalid_json="fail")        # the task fails at once
```

```yaml
- name: write
  type: ollama
  params: {prompt: "...", extract: json, invalid_json: {retry: 3}}   # or: invalid_json: fail
```

- Tolerant parsing first (```fences```, text around the JSON); only what is
  still not JSON counts as invalid.
- `retry`: the same prompt again, plus the note that the last answer was
  not valid JSON (and where the parser stopped). Each attempt is recorded
  with its raw text; after the last one the task fails with "no valid JSON
  after 3 attempts".
- Separate from the task's ordinary `retry` (a crashed program, a timeout) -
  an invalid answer is not an infrastructure failure, and the two counts
  are configured and reported apart.
- Where the provider can constrain the output to a schema (Claude CLI
  `--json-schema`, Ollama `format=`, OpenAI structured outputs) stage 1
  cannot fail in the first place - the constraint is used when a shape is
  known (stage 2).

**Built (2026-12-07):** `extract: json`, `invalid_json: fail | {retry: n}` -
docs/workflows.md#json-answers. A part of a broken object is never taken for
the answer; several JSON values in one answer count as invalid.

**Repairing almost-valid JSON is a step of its own** (decided 2026-12-07) -
a repair changes data, so it is visible in the run graph with its input, its
output and what it changed, never done silently inside stage 1:

```python
verdict = gz.repair_json(critique.response)     # type: json, method: json/repair
```

- Deterministic and syntactic only: trailing commas, single quotes,
  comments, `True` / `None`, raw line breaks and quotes in strings. It
  refuses what a repair would make up: a truncated answer (unclosed at the
  end), prose, an empty result - the task fails.
- Its result says what happened: `{json, repaired, changes: ["trailing comma
  removed (line 3)", ...]}`.
- A repair by a model ("make this valid JSON") is the same idea as another
  step - a small model's task, recorded the same way.
- Later, as a shorthand: `invalid_json: {repair: syntax}` - the server adds
  the repair task to the run when it is needed (a task added at run time, a
  commit "added by invalid_json"), so the step stays visible.
- Tried (2026-12-07): json-repair fixes the syntactic cases, but turns a
  truncated answer into truncated content and prose into `""` - which is
  why the refusals above.

**The shape in the prompt is part of the prompt.** Tried with Haiku (3 calls
per form, the ACDF phrases, no constraint): a compact notation (BAML style,
`op_bericht: string[]  // 2-3 Varianten`, 447 chars), JSON Schema (1551) and
a JSON example (324) all gave valid answers - but different content: about
15 words per phrase with the schema, 19 with the compact form, 26 with the
example. So the shape goes where the author puts it - a `{shape}` field in
the template (as BAML's `{{ ctx.output_format }}`), rendered compactly from
the types or the example, constraints as comments; without the field it is
appended. The prompt as sent is in the attempt's record.

**Stage 2 - does the valid JSON say what it must?** Required fields, counts,
allowed values, rules of the domain. A step of its own on top of stage 1,
written in one of three ways:

| | how | good for |
|---|---|---|
| explicitly | plain functions on the answer, raising `ValueError` with a message (`rules=[...]`) | rules code can check - free, exact, the same every time |
| the pydantic way | a schema class, its validators (`returns=Model`) | shapes and rules in one place, fields known at build time |
| a validator model | a (small) model step judging the answer (`judge=[...]`) | what only a model can judge - "no patient data", tone, plausibility |

They combine (`returns=Model, rules=[...], judge=[...]` - in that order;
the cheap ones first, the model last). What happens when stage 2 fails is
the workflow's choice again: `invalid=gz.repair(2)` (ask again with the
messages), `"fail"`, or `"keep"` (the answer with its `problems`).

### Writing the shape and the rules

What a good answer must satisfy is part of the prompt's step, not a task of
its own. Two ways, the same behaviour - pick what reads better to you:

| | the template way | the pydantic way |
|---|---|---|
| the answer's shape | `expect=` - a plain dict of types | a pydantic class |
| the rules | `checks=[...]` - `gz.checks` and plain functions | validators in the class |
| example | `step2_templates.py` | `step2_schemas.py` |

Both: the shape appended to the prompt (as a JSON example), checked on the
worker; an answer that does not pass is repaired (the model gets all the
messages at once); `on_invalid=`; every attempt in the record. Mixing is
fine - `returns=Model, checks=[...]` runs the class first, then the
functions. A rule for one text (below: `allowed_placeholders`) works in
both - `checks.each_text(rule)` here, `AfterValidator(rule)` there.

### The template way - `expect=` and `checks=`

```python
PHRASES = {
    "op_bezeichnung": {"kurz": str, "ausfuehrlich": str, "en": str},
    "op_bericht": [str],
    "procedere": [str],
    # ... the other sections
}
PHRASE_RULES = [
    checks.length("op_bericht", 2, 3),
    checks.length("procedere", 3, 6),
    checks.each_text(allowed_placeholders),          # our own rule, one text at a time
]

VERDICT = {"approved": bool, "fixes": gz.optional([str])}
VERDICT_RULES = [checks.required_if("fixes", approved=False)]

write    = model.prompt("""...""", expect=PHRASES, checks=PHRASE_RULES)
critique = model.prompt("""...""", expect=VERDICT, checks=VERDICT_RULES)
```

Three layers - so that only the domain rule is code of one's own:

1. **`expect=` - the shape as data.** Types (`str`, `int`, `float`, `bool`),
   lists (`[str]`), nested dicts. Every key required and not empty unless
   `gz.optional(...)`. Turned into a JSON Schema - the same mechanism as
   YAML's `returns: {schema: ...}`; the shape goes into the prompt, so the
   prompt text says what to write, not how the JSON looks.
2. **`gz.checks` - a small standard library** of what every workflow needs:
   `length(field, low, high)`, `one_of(field, values)`,
   `required_if(field, **when)`, `matches(field, pattern)`,
   `each_text(rule)`, `no_urls`, `max_words(n)`. Each an ordinary function
   that returns an ordinary function - short enough to read; deliberately
   small, no domain rules in it.
3. **Rules of one's own** - plain functions raising `ValueError` with a
   message; a rule for one text is the easiest to write and to test, and
   `each_text` applies it to every text in the answer.

Rules run after the shape passed (they may assume it); all messages of one
answer go to the repair together.

### Reuse across workflows

Rules (and prompts) one uses in several workflows live in a module of one's
own (`medtext/checks.py`) and are imported. Gleitzeit ships what a
definition uses to the worker - **content-addressed, with the definition**:
the run's record says which version of the rules was used, and a replay uses
exactly that version, even when the module changed since. A module the
worker should import instead (installed there) is named as such; something
neither shippable nor installed is reported at build time.

### The pydantic way - schemas

The expected answer is a pydantic model; Gleitzeit enforces it:

```python
def allowed_placeholders_only(text: str) -> str:               # an ordinary pydantic validator
    unknown = set(re.findall(r"\[[^\[\]]+\]", text)) - set(PLACEHOLDERS)
    if unknown:
        raise ValueError(f"nicht erlaubte Platzhalter: {', '.join(sorted(unknown))}")
    return text

Text = Annotated[str, AfterValidator(allowed_placeholders_only)]

class OpName(BaseModel):
    kurz: str
    ausfuehrlich: Text
    en: str

class Phrases(BaseModel):
    op_bezeichnung: OpName
    op_bericht: list[Text] = Field(min_length=2, max_length=3)
    procedere: list[Text] = Field(min_length=3, max_length=6)
    ...

class Verdict(BaseModel):
    approved: bool
    fixes: list[str] = []

write = model.prompt("""...""", returns=Phrases)
```

- **Plain pydantic** - no Gleitzeit helpers in a schema: rules are ordinary
  validators (`AfterValidator`, `field_validator`, `model_validator`), testable
  without Gleitzeit; their messages are the ones the model gets when an
  answer is repaired.
- **Validated on the worker** - the step's result is the validated data. The
  classes are shipped with the definition as source **together with the
  functions and constants they use** (`allowed_placeholders_only`,
  `PLACEHOLDERS`), like `@gz.task` functions are today; imports must be
  available on the worker. Something that cannot be shipped (a function from
  a package the worker does not have) is reported at build time. YAML:
  `returns: {schema: <JSON Schema>}` - the standard constraints, no custom
  rules.
- **Invalid answers are repaired, not just flagged**: the model is asked again
  with the validation errors ("op_bericht: at least 2 items", "[Score] is not
  an allowed placeholder") - `repair=2` by default. Every invalid attempt
  stays in the run's record (the audit sees what was rejected and why).
- **`on_invalid=`**: `"fail"` (default - after the repairs the step fails) or
  `"keep"` (the last answer, with its `problems` - a catalog that should list
  what did not pass rather than lose it).
- **The answer's shape goes into the prompt** - generated from the schema
  (field names, types, the constraints, the field descriptions) and appended:
  the prompt text says *what* to write, not how the JSON looks.
- **Fields known at build time**: with `returns=Verdict`, `verdict.aproved`
  is an error when the workflow is built, and editors complete
  `verdict.approved`.
- **Reusable rules** are ordinary Python - a validator function in a module
  of one's own, imported where needed; Gleitzeit adds no rule library.
- Plain-Python checks stay possible (`@gz.task`) for what is not about one
  answer's shape - a catalog's totals, a comparison across items.

## 3. Patterns as building blocks

Common patterns are one call; what they do underneath is the flow one would
write by hand - recorded, visible round by round, replayable:

```python
reviewed = gz.refine(draft, review=critique, fix=fix, until="approved", at_most=2,
                     procedure=procedure)
```

- **`gz.refine(start, review=, fix=, until=, at_most=, **context)`** -
  reflection: review the current version, stop when `until` (a field of the
  review's result, or a condition) holds, else fix it along the review and
  review again; the result is the last version.
- **What it passes to the prompts**: the current version as `{draft}`, the
  review's result as `{review}` (`{review.fixes}`), and the context
  (`procedure=`) by name. The builder checks at build time that the prompts
  use only fields that are passed or bound - a mismatch is an error there,
  not an empty prompt at run time. Names other than `draft` / `review`:
  `gz.refine(..., draft_as="phrases")`.
- **More patterns, same idea** (today examples, then building blocks):
  `gz.vote(prompt, n=3, pick=...)`, `gz.debate(a, b, judge=, rounds=)`,
  `gz.route(classify, {"bug": ..., "question": ...})`, `gz.first(...)` /
  `gz.quorum(...)` (exist).
- Patterns are made from the parts below - anyone can write their own the
  same way, and the built-in ones are short enough to read.

## 4. The parts patterns are made of

For flows no pattern fits - and for writing patterns:

**Conditions written on results** - no strings, no lambdas:
`verdict.approved`, `verdict.score > 0.8`, `&` / `|` / `~` for and / or /
not, `gz.len(x)`. A comparison of references builds a condition the server
evaluates.

**Steps that run only sometimes**: every step takes `when=` / `unless=`;
`result.or_else(other)` is the result if its step ran, else `other`:

```python
fixed = fix(procedure=procedure, phrases=phrases, review=verdict, unless=verdict.approved)
return fixed.or_else(phrases)
```

**Control flow as decorators**, read top to bottom - the decorator replaces
the function with its result:

```python
@gz.for_each(procedures)                       # in parallel, one per procedure
def results(procedure):
    ...

@gz.repeat(start=draft, at_most=2)             # rounds, starting with the draft
def reviewed(phrases):
    ...
    gz.stop_when(verdict.approved)             # no further round
```

`@gz.for_each` = `gz.map`, `@gz.repeat` + `gz.stop_when` = `gz.loop` with
`until`; the explicit forms (`gz.map`, `gz.loop`, `gz.when`) stay and build
the same definition. `gz.refine` is `@gz.repeat` + `unless=` + `.or_else()`.

## 5. Step 2, rewritten

playground/entlassbrief/`step2_schemas.py` - the pydantic way;
`step2_templates.py` is the same workflow the template way (JSON examples in
the prompts, `checks=[...]`). The stage before both: `step2_proposed.py` -
decorators, the loop by hand.

```python
write = model.prompt("""
    Du schreibst Textbausteine für Entlassbriefe ...
    Eingriff: {procedure.de} ({procedure.en}); Region: {procedure.region}; Bereich: {procedure.bereich}
    Schreibe Bausteine für diese Abschnitte: ...
    """, returns=Phrases)

critique = model.prompt("""...{procedure.de} ... {draft} ...""", returns=Verdict)
fix = model.prompt("""...{procedure.de} ... {draft} ... {review.fixes} ...""", returns=Phrases)

@gz.workflow
def phrases(procedures):

    @gz.for_each(procedures)                    # in parallel, one per procedure
    def results(procedure):
        draft = write(procedure=procedure)
        return gz.refine(draft, review=critique, fix=fix,     # review, fix, at most twice
                         until="approved", at_most=2, procedure=procedure)

    return catalog(results)                     # plain Python: totals across all procedures
```

The code is the prompts, the answers' shape (`Phrases`, `Verdict`), one
plain-Python task (the catalog's totals) and a workflow that says what
happens. No glue tasks, no check task, no loop by
hand, no `name=`, no strings for conditions. The definition built is the same
kind as today's - map → loop → gated steps - every step recorded, replayable,
on the workers; every invalid answer and its repair in the record.

## 6. Build-time checks that say what to write

- A prompt field with no value (neither bound nor passed); a pattern whose
  prompts use fields it does not pass.
- A field of a result that its schema does not have (`verdict.aproved`).
- A body task named like the loop / map around it (FINDINGS #8).
- A condition the server cannot evaluate (a call; `and` / `or` instead of
  `&` / `|`); a branch given as a call instead of a function.
- Using a result as a value: "run a step only sometimes with `unless=` /
  `when=`, repeat with `gz.refine` or `@gz.repeat`".

## 7. Documentation

- The Python docs start with a prompt, a schema and `gz.refine` - not with
  `@gz.task` and references.
- "Gleitzeit for LangGraph / CrewAI users": the concepts side by side (node →
  step, conditional edge → `when=` / `gz.when`, `Send` → `@gz.for_each`,
  router + labels → patterns / `@gz.repeat`, checkpointer → the run graph,
  output_pydantic → `returns=`), and step 2 in all three.

## Under discussion: a review of the spine workflow (2026-12-07)

Not decided - collected to decide later together with the rest of this
draft. A review (by ChatGPT) of `playground/spine_revision/spine_revision.py`
proposed, in its words "ten lines of code, fifty inspectable execution
steps":

1. **`gz.llm(prompt, model="claude-cli:haiku", schema=..., retries=2)`** - one
   model call for every provider.
2. **A task context for files** - `ctx.read_json("paper.json")`,
   `ctx.write_text("report.md", ...)` instead of the injected `input_files` /
   `output_dir`.
3. **`gz.extract(source=, prompt=, schema=, model=, evidence="quote",
   verify=True)`** - structured extraction as one call that expands into its
   steps (prompt, inference, schema validation, evidence check).
4. **A component library** - `extract`, `classify`, `summarize`, `verify`,
   `consensus`, `retrieve`, `evaluate`, `review`; optional, built from the
   same primitives, a user's own components with the same abilities.
5. **Integrations** - `pubmed.search`, `pubmed.fulltext` - outside the core.
6. Three levels: integrations / AI components / core primitives, all expanding
   into the same graph; nothing hidden inside an opaque Python task.

Notes so far (Claude):

- 1 is this draft's `gz.model(...)` / `model.prompt(...)` with `returns=`
  (section 1); a one-off call would be `model.ask(text, returns=SCHEMA)`.
  Two parallel APIs for the same thing would be one too many. The record it
  asks for exists: JSON on the server with attempts (`extract: json`), schema
  failures apart from provider failures (TASK_RESULT_INVALID not retried),
  `on_invalid: keep`, keys never in the record.
- 2 is new and small: clearer than injected globals (editors know the names),
  testable with a stand-in `ctx`. Reading by name needs a rule when the name
  is not unique (after a map: several `paper.json`) - an error that says
  which. The globals would stay.
- 3-4 need one thing the builder lacks: **name scopes** - an explicit step
  name used twice is an error, so a helper that makes steps cannot be called
  twice without renaming each. A `@gz.component` naming its steps
  `extract.answer`, `extract.checked`, ... (grouped in the UI) would make
  built-in and own components the same. Section 3's patterns (`gz.refine`,
  `gz.vote`, ...) are the same idea.
- The evidence check would be a general one (every quote verbatim in the
  source) - it shows the text is there, not that it supports the claim.
- A library of eight at once is a lot against "a small general set, domain
  things in the user's code" (Open questions, `gz.checks`); it could start
  with what a real workflow needs (`extract`, `classify`).
- A fair point against the spine script: its `MODEL` is a global changed by
  a flag; as a workflow parameter it would be in the record as input.
- From a second review (example 16, the literature search): `gz.agent(model=,
  tools=, question=)` without a `decide` function (the prompt for choosing a
  tool built in - with `gz.model`); `gz.llm(prompt, model=, schema=)` as in
  point 1; a library of ready-made tools (`gleitzeit.tools.openalex.search`,
  `pubmed.search`, `arxiv.search`, Crossref, Semantic Scholar) - the tools of
  example 16 and the PubMed handler are most of it. Two flagship examples
  kept apart: the deterministic, systematic retrieval (the spine workflow)
  and the exploratory, agentic discovery (example 16).
- A possible order, if taken: `gz.model` (section 1) -> `ctx` -> name scopes
  / `@gz.component` -> `gz.extract` and `gz.classify`, the spine workflow
  rewritten with its lines counted before and after.

## Not in this design

- **A class-based flow** (`class Phrases(gz.Flow)` with methods wired by
  decorators and labels) - CrewAI's shape. The decorators here sit inline, in
  the order things happen, and name what happens - the graph stays readable
  top to bottom.
- **Running workflow code at run time** (LangGraph's model) - it would give up
  recording, replay with reuse and distribution. Python that should run at
  run time is a `@gz.task`.
- **A template language** - Python's `str.format` is enough; logic that
  builds a prompt goes into the function form.

## Order

1. Stage 1 on the server: `extract: json` on model and shell tasks, with
   `invalid_json: fail | {retry: n}` (YAML and Python), each attempt
   recorded - small, useful alone.
2. `gz.model(...)`, `model.prompt(template, returns="text" | "json", **bound)`
   and the function form; `model.use`; `run(labels=)` - builder only.
3. Checks on a step's answer: `expect=` (a dict of types), `gz.checks`,
   `checks=[...]` (plain functions) and `returns=Model` (pydantic) - shipped
   as source (content-addressed, the version in the record), run on the
   worker, repair with the messages, `on_invalid`; the shape appended to the
   prompt; fields known at build time (schemas and `expect=`); JSON Schema
   for YAML.
4. Conditions on references, `when=` / `unless=`, `.or_else()`.
5. `@gz.for_each`, `@gz.repeat`, `gz.stop_when`.
6. `gz.refine`, then the other patterns (vote, debate, route).
7. The build-time checks (section 6), the docs (section 7), the examples
   rewritten.

Each step is useful on its own and keeps today's API.

## Open questions - with suggested answers

- **A decorator that replaces the function with its result** - decided
  (2026-12-07): yes - it reads top to bottom; one sentence in the docs.
- **`returns="json"` / a schema - the result is the data, or `{text, data}`?**
  The data; the raw answer stays in the step's record for the audit.
- **`gz.checks` - how big?** Small: only what is not about a domain
  (lengths, choices, conditional fields, patterns, per text). Domain rules
  (placeholders, medical terms) stay in the user's code - a library of
  them would never fit anyone's domain.
- **The language of the messages** - they go to the model for the repair.
  `gz.checks` speaks English (models handle it in any prompt language); a
  rule of one's own speaks whatever it raises.
- **Two ways for checks - one too many?** No: the template way is what many
  start with (the prompt shows everything), the pydantic way what grows
  with a project; both are a few lines in the builder over the same
  mechanism (run on the worker, repair, record).
- **Schemas: where does validation run?** On the worker (the result is
  validated before it is stored), with the classes shipped as source. A
  schema with imports the worker does not have fails at build time where it
  can be seen, else as the step's error.
- **Repair: how often, with what prompt?** `repair=2` default; the repair
  prompt is the original one plus the errors and the invalid answer - shown
  in the record, configurable per prompt.
- **`gz.refine`'s fields** - `{draft}` and `{review}` by default, renameable
  (`draft_as=`); checked at build time against the prompts.
- **Model ids as strings or objects?** Strings for the common case
  (`"ollama:qwen3.5:4b"`), a provider object for options.
- **Conditions: how much Python?** Comparisons, `&` / `|` / `~`, `gz.len`,
  `in` - what the server's expressions support; anything else is refused at
  build time.
