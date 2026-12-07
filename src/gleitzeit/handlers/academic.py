"""
Academic search across sources (type: academic) - OpenAlex, PubMed, arXiv and
Crossref together, the results merged; and a publication looked up and
checked:

    - name: found
      type: academic                     # academic/search is the default method
      params:
        query: "provenance of LLM agent workflows"
        sources: [openalex, pubmed, arxiv, crossref]     # the default: all four
        limit: 10                        # per source

    - name: checked
      type: academic
      method: academic/lookup
      params: {doi: "10.1145/3731599.3767582", title: "LLM Agents for Interactive Workflow Provenance"}

academic/search -> {query, sources: {name: {total, returned} | {error}},
candidates: [record + found_by + versions], returned, distinct}: every
publication once - merged by DOI, else by title (a preprint and its published
version too: both DOIs in `versions`, the published one as `doi`). A source
that fails is recorded with its error; the others count (all failing fails the
task).

academic/lookup -> {found, verified, reason, record, probably_published_as}:
one publication in OpenAlex by doi, pmcid, arxiv or title; verified when
OpenAlex has the DOI it was looked up by (and a title given with it fits:
similarity >= 0.5) - a different DOI is a mismatch, never verified by its
title - else when the titles are alike (>= 0.8; Jaccard, also of the main
titles before a colon: a left-out subtitle does not count against it). A
preprint OpenAlex lists under another DOI with the same title is found; that
DOI is only probably its published version. OpenAlex's answer is kept as a
file of the run (openalex.json).

It calls the sources' code directly (handlers/scholarly.py, handlers/pubmed.py)
- with their rate limits across all workers.
"""

import asyncio
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

from .base import BaseHandler
from .pubmed import NcbiError, PubMedHandler
from .registry import HandlerRegistry
from .scholarly import (SourceClient, SourceError, arxiv_search, crossref_search, doi_of, openalex_raw,
                        openalex_record, openalex_search, record)
from ..core import files as run_files
from ..core.models import Task, TaskResult, TaskStatus

logger = logging.getLogger(__name__)

SOURCES = ("openalex", "pubmed", "arxiv", "crossref")


def _words(text: Optional[str]) -> List[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _jaccard(a: Optional[str], b: Optional[str]) -> float:
    x, y = set(_words(a)), set(_words(b))
    return len(x & y) / max(1, len(x | y))


def title_similarity(a: Optional[str], b: Optional[str]) -> float:
    """Jaccard - the words both titles share over all words of both (symmetric:
    a short title does not match a long unrelated one) - also of their main
    titles, the part before a colon: reference lists often leave a subtitle
    out ("LLM Agents for Interactive Workflow Provenance" for "...: Reference
    Architecture and Evaluation Methodology")."""
    main = lambda t: (t or "").split(":")[0]                     # noqa: E731
    return max(_jaccard(a, b), _jaccard(main(a), main(b)), _jaccard(a, main(b)), _jaccard(main(a), b))


def merge(results: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Every publication once - by DOI, else by title; a published DOI before
    an arXiv one; what one source has and another lacks filled in."""
    merged, by_doi, by_title = [], {}, {}
    for source, records in results.items():
        for found in records:
            if not found.get("title"):
                continue
            doi, title = doi_of(found.get("doi")), " ".join(_words(found["title"]))
            entry = (by_doi.get(doi) if doi else None) or by_title.get(title)
            if entry is None:
                entry = {**found, "doi": None, "found_by": [], "versions": []}
                merged.append(entry)
            for key, value in found.items():
                if value not in (None, "", []) and entry.get(key) in (None, "", []) and key != "doi":
                    entry[key] = value
            for d in (doi, doi_of(found.get("published_doi"))):
                if d and d not in entry["versions"]:
                    entry["versions"].append(d)
            if doi and (not entry["doi"] or entry["doi"].startswith("10.48550/") and not doi.startswith("10.48550/")):
                entry["doi"] = doi
            entry["found_by"] = sorted(set(entry["found_by"]) | {source})
            if doi:
                by_doi[doi] = entry
            by_title[title] = entry
    for entry in merged:
        entry.pop("source", None)
    return merged


@HandlerRegistry.register
class AcademicHandler(BaseHandler):
    """Academic search across OpenAlex, PubMed, arXiv and Crossref; a publication looked up and checked."""

    def __init__(self, config: Dict[str, Any] = None):
        super().__init__(config)
        self.clients = {name: SourceClient(name, self.config.get(name) or self.config) for name in
                        ("openalex", "arxiv", "crossref")}
        self.pubmed = PubMedHandler(self.config.get("pubmed") or {})

    def attach_redis(self, redis) -> None:
        for client in self.clients.values():
            client.redis = redis
        self.pubmed.attach_redis(redis)

    @classmethod
    def get_capabilities(cls) -> Dict[str, Any]:
        return {"protocol": "academic/v1", "task_types": ["academic"], "methods": {
            "academic/search": {"description": "One query across scholarly sources, the results merged",
                                "required": ["query"],
                                "optional": ["sources", "limit", "open_access", "min_year", "max_year",
                                             "abstract_chars", "timeout"]},
            "academic/lookup": {"description": "One publication looked up in OpenAlex and checked",
                                "required": [], "optional": ["doi", "pmcid", "arxiv", "title", "timeout"]}}}

    async def execute(self, task: Task) -> TaskResult:
        method = {"academic/search": self._search, "academic/lookup": self._lookup}.get(task.method)
        if method is None:
            return self.create_result(task=task, status=TaskStatus.FAILED,
                                      error=f"[METHOD_NOT_SUPPORTED] Unknown method: {task.method}")
        try:
            result = await method(task.params)
        except (SourceError, NcbiError) as e:
            return self.create_result(task=task, status=TaskStatus.FAILED, error=str(e))
        except ValueError as e:
            return self.create_result(task=task, status=TaskStatus.FAILED, error=f"[TASK_PARAMETER_ERROR] {e}")
        return self.create_result(task=task, status=TaskStatus.COMPLETED, result=result)

    # ---------------------------------------------------------------- search

    async def _pubmed(self, params: Dict[str, Any]) -> Dict[str, Any]:
        timeout = params.get("timeout") or 60
        found = await self.pubmed._search({"query": params["query"], "open_access": params.get("open_access", False),
                                           "limit": params.get("limit", 10)}, timeout)
        pmids = [r["pmid"] for r in found["records"]]
        summaries = {s["pmid"]: s for s in (await self.pubmed._summary({"pmids": pmids}, timeout) if pmids else [])}
        results = []
        for r in found["records"]:
            s = summaries.get(r["pmid"], {})
            results.append(record(title=(s.get("title") or "").rstrip(".") or None, year=int(s["year"]) if s.get("year") else None,
                                  venue=s.get("journal"), authors=s.get("authors"), doi=doi_of(r.get("doi") or s.get("doi")),
                                  pmid=r["pmid"], pmcid=r.get("pmcid") or s.get("pmcid"),
                                  url=f"https://pubmed.ncbi.nlm.nih.gov/{r['pmid']}/", source="pubmed"))
        return {"query": params["query"], "total": found["count"], "results": results}

    async def _search(self, params: Dict[str, Any]) -> Dict[str, Any]:
        query = str(params.get("query") or "").strip()
        if not query:
            raise ValueError("academic/search needs a query")
        sources = params.get("sources") or list(SOURCES)
        sources = [sources] if isinstance(sources, str) else list(sources)
        unknown = [s for s in sources if s not in SOURCES]
        if unknown:
            raise ValueError(f"sources: {', '.join(SOURCES)} - not {', '.join(unknown)}")
        sub = {k: params[k] for k in ("limit", "min_year", "max_year", "open_access", "abstract_chars") if k in params}
        sub["query"] = query
        if params.get("timeout"):
            for client in self.clients.values():
                client.timeout = params["timeout"]
        calls = {"openalex": lambda: openalex_search(self.clients["openalex"], sub),
                 "crossref": lambda: crossref_search(self.clients["crossref"], sub),
                 "arxiv": lambda: arxiv_search(self.clients["arxiv"], sub),
                 "pubmed": lambda: self._pubmed(sub)}
        answers = await asyncio.gather(*(calls[s]() for s in sources), return_exceptions=True)
        summary, results = {}, {}
        for source, answer in zip(sources, answers):
            if isinstance(answer, BaseException):
                if isinstance(answer, asyncio.CancelledError):
                    raise answer
                summary[source] = {"error": str(answer)}
            else:
                summary[source] = {"total": answer["total"], "returned": len(answer["results"])}
                results[source] = answer["results"]
        if not results:
            first = next(iter(summary.values()))["error"]
            raise SourceError(first[1:first.index("]")] if first.startswith("[") else "PROVIDER_ERROR",
                              "every source failed: " + "; ".join(f"{s}: {v['error']}" for s, v in summary.items()))
        candidates = merge(results)
        return {"query": query, "sources": summary, "returned": sum(len(r) for r in results.values()),
                "distinct": len(candidates), "candidates": candidates}

    # ---------------------------------------------------------------- lookup

    async def _lookup(self, params: Dict[str, Any]) -> Dict[str, Any]:
        client = self.clients["openalex"]
        if params.get("timeout"):
            client.timeout = params["timeout"]
        expected = params.get("title")
        if any(params.get(k) for k in ("doi", "pmcid", "arxiv")):
            raw = await openalex_raw(client, params)
        elif expected:
            data = await client.get("https://api.openalex.org/works", {"search": expected, "per-page": 1})
            raw = (data.get("results") or [None])[0]
        else:
            raise ValueError("academic/lookup by doi, pmcid, arxiv or title")
        out_dir = run_files.output_dir_of(params)
        if out_dir and raw is not None:                       # OpenAlex's answer, kept with the run
            with open(os.path.join(out_dir, "openalex.json"), "w", encoding="utf-8") as f:
                json.dump(raw, f, ensure_ascii=False, indent=2)
        if not raw or not raw.get("title"):
            return {"found": False, "verified": False, "reason": "not found in OpenAlex", "record": None}
        found = openalex_record(raw)
        wanted_doi = doi_of(params.get("doi")) or (f"10.48550/arxiv.{params['arxiv']}".lower() if params.get("arxiv") else None)
        similarity = title_similarity(expected, found["title"]) if expected else None
        probable = None
        if wanted_doi and found.get("doi"):
            if found["doi"] == wanted_doi and expected and similarity < 0.5:
                # the DOI exists - but not with this title: the record is wrong (a DOI put to another title)
                verified, reason = False, f"DOI matches, but the title differs (similarity {similarity:.2f})"
            elif found["doi"] == wanted_doi:
                verified, reason = True, "DOI matches"
            elif wanted_doi.startswith("10.48550/") and (similarity is None or similarity >= 0.8):
                # OpenAlex lists the preprint under another DOI with the same title: the preprint
                # exists; that DOI is probably its published version - a title is no proof of that
                verified, reason, probable = True, f"preprint found - probably published as {found['doi']}", found["doi"]
            else:
                verified, reason = False, f"DOI mismatch ({found['doi']})"     # another publication: never by title
        elif expected:
            verified, reason = similarity >= 0.8, f"title similarity {similarity:.2f}"
        else:
            verified, reason = True, "found"
        return {"found": True, "verified": verified, "reason": reason,
                "title_similarity": round(similarity, 2) if similarity is not None else None,
                "record": found, **({"probably_published_as": probable} if probable else {})}
