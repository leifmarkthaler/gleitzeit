#!/usr/bin/env python3
"""
A literature search agent: it searches OpenAlex, PubMed, arXiv and Crossref,
picks the most relevant of what it found, and every pick is checked - every
search a step of the run.

    python examples/agentic/16_literature_search.py
    python examples/agentic/16_literature_search.py "provenance of LLM agent runs" -n 8 \\
        --model openai:gemini-3.5-flash

1. search      - an agent (gz.agent): each round the model chooses a search -
                 OpenAlex, PubMed (open access), arXiv or Crossref - or is done;
                 each search is a task of the run, with its query and results
2. candidates  - every publication the searches returned, once: duplicates
                 merged by DOI, else by title (a preprint and its published
                 version too), numbered c01, c02, ... - deterministic
3. pick        - the model picks n of the candidates by their id, with a reason
                 (JSON, checked against a schema); chosen - an id that is not
                 a candidate is rejected: the model cannot add a publication;
                 no candidates - no model call (gz.when)
4. verify      - per pick: OpenAlex looked up (kept as a file), the title
                 compared, the full abstract taken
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


# ---------------------------------------------------------------- the tools: each call is a task of the run

@gz.task
def openalex_search(query: str) -> dict:
    """Search scholarly works in OpenAlex. Returns the total number of hits and up to 8: title, year, venue, DOI, citations, abstract start."""
    import json
    import urllib.parse
    import urllib.request
    url = "https://api.openalex.org/works?per-page=8&search=" + urllib.parse.quote(query)
    data = json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "gleitzeit-example"}),
                                            timeout=30))
    out = []
    for w in data.get("results", []):
        inverted = w.get("abstract_inverted_index") or {}
        abstract = " ".join(word for _, word in sorted((i, k) for k, v in inverted.items() for i in v))
        out.append({"title": w.get("title"), "year": w.get("publication_year"),
                    "venue": ((w.get("primary_location") or {}).get("source") or {}).get("display_name"),
                    "doi": (w.get("doi") or "").replace("https://doi.org/", "") or None,
                    "cited_by": w.get("cited_by_count"), "abstract": abstract[:250]})
    return {"total": (data.get("meta") or {}).get("count"), "results": out}


@gz.task
def pubmed_search(query: str) -> dict:
    """Search PubMed, the open-access subset of PMC. Returns the total number of hits and up to 8: PMID, title, journal, year, DOI, PMC id."""
    import json
    import urllib.parse
    import urllib.request
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    get = lambda url: json.load(urllib.request.urlopen(url, timeout=30))          # noqa: E731
    term = urllib.parse.quote(f"({query}) AND pubmed pmc open access[filter]")
    search = get(f"{base}/esearch.fcgi?db=pubmed&retmode=json&retmax=8&tool=gleitzeit&term={term}")
    total = int(search.get("esearchresult", {}).get("count", 0))
    pmids = search.get("esearchresult", {}).get("idlist", [])
    if not pmids:
        return {"total": total, "results": []}
    summary = get(f"{base}/esummary.fcgi?db=pubmed&retmode=json&tool=gleitzeit&id={','.join(pmids)}")
    out = []
    for pmid in summary.get("result", {}).get("uids", []):
        doc = summary["result"][pmid]
        ids = {a.get("idtype"): a.get("value") for a in doc.get("articleids", [])}
        out.append({"pmid": pmid, "title": doc.get("title"), "venue": doc.get("fulljournalname"),
                    "year": (doc.get("pubdate") or "")[:4], "doi": ids.get("doi"), "pmcid": ids.get("pmc")})
    return {"total": total, "results": out}


@gz.task
def arxiv_search(query: str) -> dict:
    """Search arXiv preprints. Returns the total number of hits and up to 8: arXiv id, title, year, summary start."""
    import urllib.parse
    import urllib.request
    import xml.etree.ElementTree as ET
    ns = {"a": "http://www.w3.org/2005/Atom"}
    url = "https://export.arxiv.org/api/query?max_results=8&search_query=all:" + urllib.parse.quote(query)
    feed = ET.fromstring(urllib.request.urlopen(url, timeout=30).read())
    out = []
    for e in feed.findall("a:entry", ns):
        arxiv = e.findtext("a:id", "", ns).rsplit("/abs/", 1)[-1].split("v")[0]
        out.append({"arxiv": arxiv, "doi": f"10.48550/arxiv.{arxiv}",
                    "title": " ".join(e.findtext("a:title", "", ns).split()), "venue": "arXiv",
                    "year": e.findtext("a:published", "", ns)[:4],
                    "abstract": " ".join(e.findtext("a:summary", "", ns).split())[:250]})
    total = feed.findtext("{http://a9.com/-/spec/opensearch/1.1/}totalResults")
    return {"total": int(total) if total else None, "results": out}


@gz.task
def crossref_search(query: str) -> dict:
    """Search Crossref (journal articles, proceedings, books by DOI). Returns the total number of hits and up to 8: title, year, venue, DOI, abstract start."""
    import json
    import re
    import urllib.parse
    import urllib.request
    url = "https://api.crossref.org/works?rows=8&query=" + urllib.parse.quote(query)
    data = json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "gleitzeit-example"}),
                                            timeout=30))
    out = []
    for w in data.get("message", {}).get("items", []):
        year = ((w.get("issued") or {}).get("date-parts") or [[None]])[0][0]
        out.append({"title": (w.get("title") or [""])[0], "year": year, "venue": (w.get("container-title") or [""])[0],
                    "doi": w.get("DOI"), "abstract": re.sub(r"<[^>]+>", "", w.get("abstract") or "")[:250]})
    return {"total": data.get("message", {}).get("total-results"), "results": out}


# ---------------------------------------------------------------- plain Python steps

@gz.task
def candidates(state):
    """Every publication the searches returned, once - merged by DOI, else by
    title (a preprint and its published version too, both DOIs kept as
    `versions`) - numbered c01, c02, ... with the tools that found it."""
    import re
    title_key = lambda t: " ".join(re.findall(r"[a-z0-9]+", (t or "").lower()))     # noqa: E731
    merged, by_doi, by_title = [], {}, {}
    for step in state["steps"]:
        result = step.get("result")
        results = result.get("results") if isinstance(result, dict) else result
        if step["tool"] in ("done", "invalid") or not isinstance(results, list):
            continue
        for found in results:
            if not found.get("title"):
                continue
            doi = (found.get("doi") or "").lower() or None
            entry = by_doi.get(doi) if doi else None
            entry = entry or by_title.get(title_key(found["title"]))
            if entry is None:
                entry = {"title": found["title"], "found_by": [], "versions": []}
                merged.append(entry)
            if doi and doi not in entry["versions"]:
                entry["versions"].append(doi)
            for key in ("year", "venue", "pmid", "pmcid", "arxiv", "abstract", "cited_by"):
                if found.get(key) and not entry.get(key):
                    entry[key] = found[key]
            # a published DOI before an arXiv one
            if doi and (not entry.get("doi") or entry["doi"].startswith("10.48550/") and not doi.startswith("10.48550/")):
                entry["doi"] = doi
            entry["found_by"] = sorted(set(entry["found_by"]) | {step["tool"]})
            if doi:
                by_doi[doi] = entry
            by_title[title_key(found["title"])] = entry
    for i, entry in enumerate(merged, 1):
        entry["id"] = f"c{i:02d}"
    return merged


@gz.task
def distinct_so_far(state):
    """How many different publications the searches have returned so far (by DOI, else title)."""
    import re
    seen = set()
    for step in state["steps"]:
        result = step.get("result")
        for found in (result.get("results") if isinstance(result, dict) else []) or []:
            seen.add((found.get("doi") or "").lower() or " ".join(re.findall(r"[a-z0-9]+", (found.get("title") or "").lower())))
    return len(seen - {""})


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
def lookup_url(pick):
    """Where OpenAlex has the pick: by DOI, else by PMC id, else by its title."""
    import urllib.parse
    if pick.get("doi"):
        return f"https://api.openalex.org/works/doi:{pick['doi']}"
    if pick.get("pmcid"):
        return f"https://api.openalex.org/works/pmcid:{pick['pmcid']}"
    return "https://api.openalex.org/works?per-page=1&search=" + urllib.parse.quote(pick["title"])


@gz.task
def compare(pick):
    """OpenAlex's answer (lookup/openalex.json) against the pick: the DOI it was
    looked up by is the one OpenAlex has - else the titles alike (Jaccard: shared
    words over all words of both). Its full abstract and metadata."""
    import json
    import re
    with open(input_files[0], encoding="utf-8") as f:
        answer = json.load(f)
    work = (answer.get("results") or [None])[0] if "results" in answer else answer
    words = lambda s: set(re.findall(r"[a-z0-9]+", (s or "").lower()))           # noqa: E731
    if not work or not work.get("title"):
        return {**pick, "verified": False, "reason": "not found in OpenAlex"}
    found_doi = (work.get("doi") or "").replace("https://doi.org/", "").lower()
    a, b = words(pick["title"]), words(work["title"])
    similarity = len(a & b) / max(1, len(a | b))
    versions = [v.lower() for v in pick.get("versions") or []] + [(pick.get("doi") or "").lower()]
    if pick.get("doi") and found_doi:
        if found_doi in versions:
            verified, reason = True, "DOI matches"
        elif pick["doi"].lower().startswith("10.48550/") and similarity >= 0.8:
            # OpenAlex lists the preprint under another DOI with the same title: the preprint exists;
            # that DOI is probably its published version - a title is no proof of that
            verified, reason = True, f"preprint found - probably published as {found_doi} (titles match)"
        else:
            verified, reason = False, f"DOI mismatch ({found_doi})"           # another publication: never by title
    else:
        verified, reason = similarity >= 0.8, f"title similarity {similarity:.2f}"
    inverted = work.get("abstract_inverted_index") or {}
    abstract = " ".join(word for _, word in sorted((i, k) for k, v in inverted.items() for i in v))
    probable = found_doi if verified and pick.get("doi") and found_doi and found_doi not in versions else None
    return {**pick, "verified": verified, "reason": reason, "title_similarity": round(similarity, 2),
            "title": work["title"], "year": work.get("publication_year") or pick.get("year"),
            "doi": pick.get("doi") or found_doi or None,              # the one that was found, not a probable one
            **({"probably_published_as": probable} if probable else {}),
            "venue": ((work.get("primary_location") or {}).get("source") or {}).get("display_name") or pick.get("venue"),
            "authors": [a["author"]["display_name"] for a in work.get("authorships", []) if a.get("author")],
            "abstract": abstract or pick.get("abstract")}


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
        r = s.get("result")
        results = r.get("results") if isinstance(r, dict) else r
        searches.append({"tool": s["tool"], "input": s["input"], "results": len(results) if isinstance(results, list) else 0,
                         "total": r.get("total") if isinstance(r, dict) else None})
    kept = [c for c in checked if c and c.get("verified")]
    dropped = [c for c in checked if c and not c.get("verified")]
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
                for s in searches]]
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
    """One pick: looked up in OpenAlex, compared."""
    answer = gz.http(lookup_url(pick, name="where"), save_as="openalex.json", name="lookup",
                     headers={"User-Agent": "gleitzeit-example"}, rate_limit=5, rate_limit_key="openalex",
                     expected_status=200, timeout=60, retry=2)
    return compare(pick, files=[answer["openalex.json"]], name="compare")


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
    run = literature_search.run(args.topic, args.model, args.n, args.rounds, timeout=1800)
    print(run.status, run.workflow_id)
    r = run.result or {}
    print(f"{r.get('searches')} searches, {r.get('results')} results, {r.get('candidates')} different publications; "
          f"{r.get('picked')} of {r.get('wanted')} picked, {r.get('rejected')} rejected, {r.get('verified')} verified, "
          f"{r.get('not_verified')} not verified, {r.get('lookup_failed')} lookups failed")
    for p in r.get("publications", []):
        print(f"  {p['year']}  {p['title'][:90]}  ({p['doi']})")
    print(f"\nhttp://localhost:8004/workflows/{run.workflow_id}#files")
