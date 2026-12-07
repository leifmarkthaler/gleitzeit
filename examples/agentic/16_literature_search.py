#!/usr/bin/env python3
"""
A literature search agent: it searches OpenAlex, PubMed and arXiv, picks the
most relevant publications and checks that each one exists - every search a
step of the run.

    python examples/agentic/16_literature_search.py
    python examples/agentic/16_literature_search.py "provenance of LLM agent runs" -n 8 \\
        --model openai:gemini-3.5-flash

1. search   - an agent (gz.agent): each round the model chooses a search - in
              OpenAlex, PubMed (open access) or arXiv - or is done; each search
              is a task of the run, with its query and its results
2. pick     - the model picks the n most relevant from what the searches
              returned, as JSON (checked against a schema)
3. verify   - per pick: OpenAlex looked up (kept as a file), the title compared
              - a model can misremember an identifier; only what is found counts
4. found.md / found.json - the verified list, files of the run

--model: ollama:<model> (default ollama:qwen3.5:4b, local), claude-cli:<model>
(the Claude Code CLI, e.g. claude-cli:haiku) or openai:<model> - an
OpenAI-compatible endpoint configured in gleitzeit.yaml (e.g. Gemini:
openai:gemini-3.5-flash; docs/handlers/openai.md).

Needs: Gleitzeit running (`gleitzeit serve`), the model, internet access.
"""

import argparse
import json

import gleitzeit as gz

MODEL = "ollama:qwen3.5:4b"
TOPIC = "agentic orchestration of LLM workflows, provenance and reproducibility of workflow runs"

PICKS = {"type": "object", "required": ["publications"], "additionalProperties": False,
         "properties": {"publications": {"type": "array", "minItems": 1, "items": {
             "type": "object", "required": ["title", "why"],
             "properties": {"title": {"type": "string"}, "doi": {"type": ["string", "null"]},
                            "pmcid": {"type": ["string", "null"]}, "arxiv": {"type": ["string", "null"]},
                            "year": {"type": ["integer", "string", "null"]}, "why": {"type": "string"}}}}}}


# ---------------------------------------------------------------- the tools: each call is a task of the run

@gz.task
def openalex_search(query: str) -> str:
    """Search scholarly works in OpenAlex. Returns up to 8: title, year, venue, DOI, citations, abstract start."""
    import json
    import urllib.parse
    import urllib.request
    url = "https://api.openalex.org/works?per-page=8&search=" + urllib.parse.quote(query)
    request = urllib.request.Request(url, headers={"User-Agent": "gleitzeit-example"})
    data = json.load(urllib.request.urlopen(request, timeout=30))
    out = []
    for w in data.get("results", []):
        inverted = w.get("abstract_inverted_index") or {}
        abstract = " ".join(word for _, word in sorted((i, k) for k, v in inverted.items() for i in v))
        out.append({"title": w.get("title"), "year": w.get("publication_year"),
                    "venue": ((w.get("primary_location") or {}).get("source") or {}).get("display_name"),
                    "doi": (w.get("doi") or "").replace("https://doi.org/", "") or None,
                    "cited_by": w.get("cited_by_count"), "abstract": abstract[:250]})
    return json.dumps(out, ensure_ascii=False)


@gz.task
def pubmed_search(query: str) -> str:
    """Search PubMed, the open-access subset of PMC. Returns up to 8: PMID, title, journal, year, DOI, PMC id."""
    import json
    import urllib.parse
    import urllib.request
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    get = lambda url: json.load(urllib.request.urlopen(url, timeout=30))          # noqa: E731
    term = urllib.parse.quote(f"({query}) AND pubmed pmc open access[filter]")
    pmids = get(f"{base}/esearch.fcgi?db=pubmed&retmode=json&retmax=8&tool=gleitzeit&term={term}")
    pmids = pmids.get("esearchresult", {}).get("idlist", [])
    if not pmids:
        return "[]"
    summary = get(f"{base}/esummary.fcgi?db=pubmed&retmode=json&tool=gleitzeit&id={','.join(pmids)}")
    out = []
    for pmid in summary.get("result", {}).get("uids", []):
        doc = summary["result"][pmid]
        ids = {a.get("idtype"): a.get("value") for a in doc.get("articleids", [])}
        out.append({"pmid": pmid, "title": doc.get("title"), "journal": doc.get("fulljournalname"),
                    "year": (doc.get("pubdate") or "")[:4], "doi": ids.get("doi"), "pmcid": ids.get("pmc")})
    return json.dumps(out, ensure_ascii=False)


@gz.task
def arxiv_search(query: str) -> str:
    """Search arXiv preprints. Returns up to 8: arXiv id, title, year, summary start."""
    import json
    import urllib.parse
    import urllib.request
    import xml.etree.ElementTree as ET
    ns = {"a": "http://www.w3.org/2005/Atom"}
    url = "https://export.arxiv.org/api/query?max_results=8&search_query=all:" + urllib.parse.quote(query)
    feed = ET.fromstring(urllib.request.urlopen(url, timeout=30).read())
    out = []
    for e in feed.findall("a:entry", ns):
        out.append({"arxiv": e.findtext("a:id", "", ns).rsplit("/abs/", 1)[-1].split("v")[0],
                    "title": " ".join(e.findtext("a:title", "", ns).split()),
                    "year": e.findtext("a:published", "", ns)[:4],
                    "summary": " ".join(e.findtext("a:summary", "", ns).split())[:250]})
    return json.dumps(out, ensure_ascii=False)


# ---------------------------------------------------------------- plain Python steps

@gz.task
def lookup_url(pick):
    """Where OpenAlex has the pick: by DOI, PMC id or arXiv id, else by its title."""
    import re
    import urllib.parse
    doi = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", (pick.get("doi") or "").strip(), flags=re.I)
    arxiv_id = pick.get("arxiv") or (doi if "arxiv" in doi.lower() else "")     # arXiv:2508.02866, 10.48550/arxiv.X
    arxiv = re.search(r"(\d{4}\.\d{4,5})", arxiv_id or "")
    if arxiv:
        return f"https://api.openalex.org/works/doi:10.48550/arXiv.{arxiv.group(1)}"
    if doi:
        return f"https://api.openalex.org/works/doi:{doi}"
    if pick.get("pmcid"):
        return f"https://api.openalex.org/works/pmcid:{pick['pmcid']}"
    return "https://api.openalex.org/works?per-page=1&search=" + urllib.parse.quote(pick["title"])


@gz.task
def compare(pick):
    """OpenAlex's answer (lookup/openalex.json) against the pick: found, and the same title?"""
    import json
    import re
    with open(input_files[0], encoding="utf-8") as f:
        answer = json.load(f)
    work = (answer.get("results") or [None])[0] if "results" in answer else answer
    words = lambda s: set(re.findall(r"[a-z0-9]+", (s or "").lower()))           # noqa: E731
    if not work or not work.get("title"):
        return {**pick, "verified": False, "reason": "not found"}
    overlap = len(words(pick["title"]) & words(work["title"])) / max(1, len(words(pick["title"])))
    return {**pick, "verified": overlap >= 0.85, "reason": f"title overlap {overlap:.2f}",
            "found_title": work["title"], "year": work.get("publication_year"),
            "doi": (work.get("doi") or "").replace("https://doi.org/", "") or pick.get("doi"),
            "venue": ((work.get("primary_location") or {}).get("source") or {}).get("display_name")}


@gz.task
def report(topic, searches, checked):
    """found.md and found.json - the verified publications, and what was searched."""
    import json
    import os
    kept = [c for c in checked if c and c.get("verified")]
    lines = [f"# Publications on: {topic}", "",
             f"{len(kept)} of {len(checked)} picks verified; {len(searches)} searches.", "",
             "| Title | Year | Venue | Identifier | Why |", "|---|---|---|---|---|"]
    for c in kept:
        ident = c.get("doi") or c.get("pmcid") or (f"arXiv:{c['arxiv']}" if c.get("arxiv") else "")
        lines.append(f"| {c['found_title']} | {c.get('year') or ''} | {c.get('venue') or ''} | {ident} | {c['why']} |")
    dropped = [c for c in checked if c and not c.get("verified")]
    if dropped:
        lines += ["", "Not verified:", *[f"- {c['title']} ({c['reason']})" for c in dropped]]
    lines += ["", "Searches:", *[f"- {s['tool']}: {s['input']}" for s in searches]]
    with open(os.path.join(output_dir, "found.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    with open(os.path.join(output_dir, "found.json"), "w", encoding="utf-8") as f:
        json.dump({"topic": topic, "publications": kept, "not_verified": dropped, "searches": searches},
                  f, ensure_ascii=False, indent=2)
    return {"verified": len(kept), "picked": len(checked), "searches": len(searches),
            "publications": [{"title": c["found_title"], "year": c.get("year"),
                              "id": c.get("doi") or c.get("pmcid") or c.get("arxiv")} for c in kept]}


@gz.task
def searches_of(state):
    """The searches the agent made - tool and query."""
    return [{"tool": s["tool"], "input": s["input"]} for s in state["steps"] if s["tool"] not in ("done", "invalid")]


# ---------------------------------------------------------------- the workflow

def ask(text, name, as_json=False):
    """A model call - Ollama, the Claude Code CLI or an OpenAI-compatible endpoint."""
    provider, model = MODEL.split(":", 1)
    extra = {"extract": "json", "invalid_json": {"retry": 2}} if as_json else {}
    if provider == "ollama":
        return gz.ollama(text, model, think=False, name=name, timeout=300, **extra)
    if provider == "claude-cli":
        return gz.shell("claude", "-p", "--model", model, "--tools", "", stdin=text, name=name, timeout=300, **extra)
    return gz.openai(text, model, name=name, timeout=300, **extra)


def scout(state):
    """One round: the model chooses the next search - or is done."""
    return ask("You search for scholarly publications on the question in the state below, with the tools listed "
               "there. Use different queries and all three tools; stop when you have about 25 good candidates. "
               'Reply with exactly one JSON object and nothing else: {"tool": "<a tool name>" | "done", '
               '"input": "<the search query>"} - with "done", "input" is a one-line summary.\n\n'
               f"State (question, tools, searches so far with their results):\n{state}", "decide")


def verify(pick):
    """One pick: looked up in OpenAlex, compared."""
    answer = gz.http(lookup_url(pick, name="where"), save_as="openalex.json", name="lookup",
                     headers={"User-Agent": "gleitzeit-example"}, rate_limit=5, rate_limit_key="openalex",
                     expected_status=200, timeout=60, retry=2)
    return compare(pick, files=[answer["openalex.json"]], name="compare")


@gz.workflow
def literature_search(topic, n=10, rounds=12):
    found = gz.agent(scout, tools=[openalex_search, pubmed_search, arxiv_search],
                     question=f"Find publications on: {topic}", max_rounds=rounds, name="search")
    picked = ask(f"From the search results below, pick the {n} publications most relevant to: {topic}. "
                 "Take titles and identifiers (doi, pmcid, arxiv) exactly as the results give them - never "
                 'add one. Answer with JSON only: {"publications": [{"title": "...", "doi": "... or null", '
                 '"pmcid": "... or null", "arxiv": "... or null", "year": ..., "why": "one sentence"}]}\n\n'
                 f"Search results:\n{found['steps']}", "pick", as_json=True)
    picks = gz.validate_json(picked.json, PICKS, name="picks")
    checked = gz.map(verify, picks.json.publications, join="all_done", name="verified")
    return report(topic, searches_of(found), checked)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Search, pick and verify publications for a topic")
    parser.add_argument("topic", nargs="?", default=TOPIC)
    parser.add_argument("-n", type=int, default=10, help="how many to pick")
    parser.add_argument("--rounds", type=int, default=12, help="at most this many search rounds")
    parser.add_argument("--model", default=MODEL, help="ollama:<model>, claude-cli:<model> or openai:<model>")
    args = parser.parse_args()
    MODEL = args.model
    run = literature_search.run(args.topic, args.n, args.rounds, timeout=1800)
    print(run.status, run.workflow_id)
    result = run.result or {}
    print(f"{result.get('verified')} of {result.get('picked')} picks verified, {result.get('searches')} searches")
    for p in result.get("publications", []):
        print(f"  {p['year']}  {p['title'][:90]}  ({p['id']})")
    print(f"\nhttp://localhost:8004/workflows/{run.workflow_id}#files")
