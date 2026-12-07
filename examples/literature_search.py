#!/usr/bin/env python3
"""
A literature search agent: it searches OpenAlex, PubMed, arXiv and Crossref,
picks the most relevant of what it found, and every pick is checked - every
search a step of the run.

    python examples/literature_search.py
    python examples/literature_search.py "provenance of LLM agent runs" -n 8 \\
        --model openai:gemini-3.5-flash

1. search      - an agent (gz.agent): each round the model chooses a search -
                 OpenAlex, PubMed, arXiv or Crossref (the academic handler,
                 docs/handlers/academic.md: each source's rate limit across all
                 workers) - or is done; each search a task of the run
2. candidates  - every publication the searches returned, once: duplicates
                 merged by DOI, else by title (a preprint and its published
                 version too), numbered c01, c02, ... - deterministic
3. pick        - the model picks n of the candidates by their id, with a reason
                 (JSON, checked against a schema); chosen - an id that is not
                 a candidate is rejected: the model cannot add a publication;
                 no candidates - no model call (gz.when)
4. verify      - per pick: gz.academic.lookup - OpenAlex's record (kept as a
                 file), the DOI and the title checked, the full abstract
5. found.md / found.json - the picks, what was rejected, every search

--model: ollama:<model> (default ollama:qwen3.5:4b, local), claude-cli:<model>
(the Claude Code CLI, e.g. claude-cli:haiku) or openai:<model> - an
OpenAI-compatible endpoint configured in gleitzeit.yaml (e.g. Gemini:
openai:gemini-3.5-flash; docs/handlers/openai.md).

Needs: Gleitzeit running (`gleitzeit serve`), the model, internet access.
"""

import argparse

import gleitzeit as gz

MODEL = "ollama:qwen3.5:4b"
TOPIC = "agentic orchestration of LLM workflows, provenance and reproducibility of workflow runs"

PICKS = {"type": "object", "required": ["picks"], "additionalProperties": False,
         "properties": {"picks": {"type": "array", "items": {
             "type": "object", "required": ["id", "why"], "additionalProperties": False,
             "properties": {"id": {"type": "string", "pattern": "^c[0-9]+$"}, "why": {"type": "string"}}}}}}


# ---------------------------------------------------------------- the tools: each search is a task of the run

def openalex_search(query):
    """Search scholarly works in OpenAlex - the total number of hits and up to 8 publications."""
    return gz.academic.search(query, sources=["openalex"], limit=8, abstract_chars=250, name="openalex_search")


def pubmed_search(query):
    """Search PubMed (medicine, life sciences) - the total number of hits and up to 8 publications."""
    return gz.academic.search(query, sources=["pubmed"], limit=8, abstract_chars=250, name="pubmed_search")


def arxiv_search(query):
    """Search arXiv preprints (all words must match) - the total number of hits and up to 8 publications."""
    return gz.academic.search(query, sources=["arxiv"], limit=8, abstract_chars=250, name="arxiv_search")


def crossref_search(query):
    """Search Crossref (journal articles, proceedings, books) - the total number of hits and up to 8 publications."""
    return gz.academic.search(query, sources=["crossref"], limit=8, abstract_chars=250, name="crossref_search")


# ---------------------------------------------------------------- plain Python steps

@gz.task
def candidates(state):
    """Every publication the searches returned, once - merged by DOI, else by
    title (a preprint and its published version too, both DOIs kept as
    `versions`) - numbered c01, c02, ... with the searches that found it."""
    from gleitzeit.handlers.academic import merge                  # the academic search's own merging
    by_tool = {}
    for step in state["steps"]:
        if isinstance(step.get("result"), dict) and step["result"].get("candidates") is not None:
            by_tool.setdefault(step["tool"], []).extend(step["result"]["candidates"])
    merged = merge(by_tool)
    for i, entry in enumerate(merged, 1):
        entry["id"] = f"c{i:02d}"
    return merged


@gz.task
def distinct_so_far(state):
    """How many different publications the searches have returned so far - counted
    as `candidates` merges them (the academic search's own merging)."""
    from gleitzeit.handlers.academic import merge
    by_tool = {}
    for step in state["steps"]:
        result = step.get("result")
        if isinstance(result, dict) and result.get("candidates"):
            by_tool.setdefault(step["tool"], []).extend(result["candidates"])
    return len(merge(by_tool))


@gz.task
def pick_prompt(topic, n, found):
    """The candidates as a numbered list for the model."""
    lines = [f"{c['id']}: {c['title']} ({c.get('year') or '?'}, {c.get('venue') or '?'})"
             + (f" - {c['abstract'][:200]}" if c.get("abstract") else "") for c in found]
    wanted = min(n, len(found))
    return (f"Pick exactly {wanted} different publications most relevant to: {topic}\n\nChoose only from these "
            'candidates, by their id. Answer with JSON only: {"picks": [{"id": "c07", "why": "one sentence"}, ...]}'
            "\n\n" + "\n".join(lines))


@gz.task
def chosen(found, picks, n):
    """The picks resolved to candidates - at most n; an id that is not a
    candidate, a second pick of one, or one beyond n is rejected - and how many
    are missing when the model picked fewer than it was asked to."""
    by_id = {c["id"]: c for c in found}
    out, rejected = [], []
    for p in picks["picks"]:
        if p["id"] not in by_id:
            reason = "not a candidate"
        elif p["id"] in {c["id"] for c in out}:
            reason = "picked twice"
        elif len(out) >= n:
            reason = f"more than {n}"
        else:
            out.append({**by_id[p["id"]], "why": p["why"]})
            continue
        rejected.append({"id": p["id"], "why": p["why"], "reason": reason})
    wanted = min(n, len(found))
    return {"picks": out, "rejected": rejected, "wanted": wanted, "missing": max(0, wanted - len(out))}


@gz.task
def nothing_found(found):
    """No candidates: nothing to pick - no model call."""
    return {"picks": [], "rejected": [], "wanted": 0, "missing": 0}


@gz.task
def report(topic, state, found, selection, checked):
    """found.md and found.json - the picks, what was not verified or could not
    be looked up, what was rejected, every search with its hits."""
    import json
    import os

    def cell(value):                               # a table cell: no | or line break of its own
        return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")

    searches = []
    for s in state["steps"]:
        if s["tool"] in ("done", "invalid"):
            continue
        r = s.get("result") if isinstance(s.get("result"), dict) else {}
        source = next(iter((r.get("sources") or {}).values()), {})
        searches.append({"tool": s["tool"], "input": s["input"], "results": r.get("returned", 0),
                         "total": source.get("total"), **({"error": source["error"]} if "error" in source else {})})
    looked_up = []              # each pick as the search found it - the lookup's record beside it, not mixed in
    for pick, lookup in zip(selection["picks"], checked):  # (a preprint's lookup can find another version)
        if lookup:
            record = lookup.get("record") or {}
            looked_up.append({**pick, "verified": lookup["verified"], "reason": lookup["reason"],
                              "openalex": {k: record.get(k) for k in ("doi", "title", "year", "venue", "cited_by")
                                           if record.get(k) not in (None, "", [])},
                              **({"probably_published_as": lookup["probably_published_as"]}
                                 if lookup.get("probably_published_as") else {})})
    kept = [c for c in looked_up if c["verified"]]
    dropped = [c for c in looked_up if not c["verified"]]
    failed = [p for p, c in zip(selection["picks"], checked) if not c]           # the lookup task failed
    returned = sum(s["results"] for s in searches)
    lines = [f"# Publications on: {topic}", "",
             f"{len(searches)} searches returned {returned} results - {len(found)} different publications "
             f"(the rest duplicates); {len(selection['picks'])} of {selection['wanted']} picked, {len(kept)} verified"
             + (f", {selection['missing']} missing - the model picked fewer" if selection["missing"] else "") + ".", "",
             "| Title | Year | Venue | DOI | Found by | Why |", "|---|---|---|---|---|---|"]
    for c in kept:
        lines.append(f"| {cell(c['title'])} | {cell(c.get('year'))} | {cell(c.get('venue'))} | {cell(c.get('doi'))} "
                     f"| {cell(', '.join(t.replace('_search', '') for t in c['found_by']))} | {cell(c['why'])} |")
    if dropped:
        lines += ["", "Picked, not verified:", *[f"- {c['id']} {c['title']} ({c['reason']})" for c in dropped]]
    if failed:
        lines += ["", "Picked, the lookup failed:", *[f"- {p['id']} {p['title']}" for p in failed]]
    if selection["rejected"]:
        lines += ["", "Rejected picks:", *[f"- {r['id']}: {r['reason']}" for r in selection["rejected"]]]
    lines += ["", "Searches (results / hits in the source):",
              *[f"- {s['tool']}: {s['input']} ({s['results']} / {s['total'] if s['total'] is not None else '?'})"
                + (f" - failed: {s['error']}" if s.get("error") else "") for s in searches]]
    with open(os.path.join(output_dir, "found.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    with open(os.path.join(output_dir, "found.json"), "w", encoding="utf-8") as f:
        json.dump({"topic": topic, "publications": kept, "not_verified": dropped, "lookup_failed": failed,
                   "rejected": selection["rejected"], "wanted": selection["wanted"], "missing": selection["missing"],
                   "candidates": len(found), "searches": searches}, f, ensure_ascii=False, indent=2)
    return {"searches": len(searches), "results": returned, "candidates": len(found), "wanted": selection["wanted"],
            "picked": len(selection["picks"]), "rejected": len(selection["rejected"]), "verified": len(kept),
            "not_verified": len(dropped), "lookup_failed": len(failed),
            "publications": [{"title": c["title"], "year": c.get("year"), "doi": c.get("doi")} for c in kept]}


# ---------------------------------------------------------------- the workflow

def ask(text, name, model_spec, as_json=False):
    """A model call - Ollama, the Claude Code CLI or an OpenAI-compatible endpoint."""
    provider, model = model_spec.split(":", 1)
    extra = {"extract": "json", "invalid_json": {"retry": 2}} if as_json else {}
    if provider == "ollama":
        return gz.ollama(text, model, think=False, name=name, timeout=300, **extra)
    if provider == "claude-cli":
        return gz.shell("claude", "-p", "--model", model, "--tools", "", stdin=text, name=name, timeout=300, **extra)
    return gz.openai(text, model, name=name, timeout=300, **extra)


def scout(state, model):
    """One round: how many different publications so far - then the model
    chooses the next search, or is done."""
    count = distinct_so_far(state, name="distinct")
    return ask("You search for scholarly publications on the question in the state below, with the tools listed "
               f"there. So far the searches have found {count} different publications. Use different queries and "
               "several tools; stop when there are about 30 different relevant ones. Reply with exactly one JSON "
               'object and nothing else: {"tool": "<a tool name>" | "done", "input": "<the search query>"} - '
               'with "done", "input" is a one-line summary.\n\n'
               f"State (question, tools, searches so far with their results):\n{state}", "decide", model)


def verify(pick):
    """One pick: OpenAlex's record, the DOI and the title checked."""
    return gz.academic.lookup(doi=pick.doi, title=pick.title, name="lookup")


@gz.workflow
def literature_search(topic, model=MODEL, n=10, rounds=12):
    def decide(state):                     # a round of the agent, with the run's model
        return scout(state, model)

    found = gz.agent(decide,
                     tools=[openalex_search, pubmed_search, arxiv_search, crossref_search],
                     question=f"Find publications on: {topic}", max_rounds=rounds, name="search")
    pool = candidates(found)

    def pick(pool):                        # the model picks among the candidates, by id
        answer = ask(pick_prompt(topic, n, pool), "pick", model, as_json=True)
        picks = gz.validate_json(answer.json, PICKS, name="picks")
        return chosen(pool, picks.json, n)

    selection = gz.when("len(value) > 0", pool, then=pick, otherwise=nothing_found, name="selection")
    checked = gz.map(verify, selection.picks, join="all_done", name="verified")
    return report(topic, found, pool, selection, checked)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Search, pick and verify publications for a topic")
    parser.add_argument("topic", nargs="?", default=TOPIC)
    parser.add_argument("-n", type=int, default=10, help="how many to pick")
    parser.add_argument("--rounds", type=int, default=12, help="at most this many search rounds")
    parser.add_argument("--model", default=MODEL, help="ollama:<model>, claude-cli:<model> or openai:<model>")
    args = parser.parse_args()
    if args.n < 1 or args.rounds < 1:
        parser.error("-n and --rounds must be at least 1")
    if args.model.split(":", 1)[0] not in ("ollama", "claude-cli", "openai") or ":" not in args.model:
        parser.error(f"--model {args.model}: ollama:<model>, claude-cli:<model> or openai:<model>")
    run = literature_search.run(args.topic, args.model, args.n, args.rounds, timeout=1800)
    print(run.status, run.workflow_id)
    r = run.result or {}
    print(f"{r.get('searches')} searches, {r.get('results')} results, {r.get('candidates')} different publications; "
          f"{r.get('picked')} of {r.get('wanted')} picked, {r.get('rejected')} rejected, {r.get('verified')} verified, "
          f"{r.get('not_verified')} not verified, {r.get('lookup_failed')} lookups failed")
    for p in r.get("publications", []):
        print(f"  {p['year']}  {p['title'][:90]}  ({p['doi']})")
    print(f"\nhttp://localhost:8004/workflows/{run.workflow_id}#files")
