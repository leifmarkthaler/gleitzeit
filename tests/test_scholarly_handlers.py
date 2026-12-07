"""OpenAlex, arXiv, Crossref (handlers/scholarly.py) and the academic search
across them (handlers/academic.py) against mocked sources: one record format,
totals, errors retried or not, merging, a source failing, lookups checked."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock, patch

import pytest

import gleitzeit as gz
from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers import scholarly as sc
from gleitzeit.handlers.academic import AcademicHandler, merge, title_similarity
from gleitzeit.handlers.scholarly import ArxivHandler, CrossrefHandler, OpenAlexHandler

OA_WORK = {"id": "https://openalex.org/W1", "title": "LLM Agents for Interactive Workflow Provenance: Reference Architecture",
           "publication_year": 2025, "doi": "https://doi.org/10.1145/3731599.3767582", "cited_by_count": 3,
           "primary_location": {"source": {"display_name": "SC Workshops"}},
           "authorships": [{"author": {"display_name": "R. Souza"}}],
           "abstract_inverted_index": {"We": [0], "trace": [1], "agents": [2]}, "ids": {}}
ARXIV_FEED = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"
 xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/" xmlns:arxiv="http://arxiv.org/schemas/atom">
<opensearch:totalResults>218</opensearch:totalResults>
<entry><id>http://arxiv.org/abs/2509.13978v2</id><published>2025-09-17T00:00:00Z</published>
<title>LLM Agents for Interactive
 Workflow Provenance</title><summary>We trace agents.</summary>
<author><name>R. Souza</name></author><arxiv:doi>10.1145/3731599.3767582</arxiv:doi>
<category term="cs.AI"/></entry></feed>"""


def fake_sources(routes, calls):
    """aiohttp.ClientSession whose GETs answer from `routes`: (url part) -> (status, body)."""
    def get(url, params=None, headers=None):
        calls.append((url, dict(params or {}), headers))
        status, body = next(v for k, v in routes.items() if k in url)
        raw = body if isinstance(body, (str, bytes)) else json.dumps(body)
        response = AsyncMock(status=status, text=AsyncMock(return_value=raw if isinstance(raw, str) else raw.decode()),
                             read=AsyncMock(return_value=raw.encode() if isinstance(raw, str) else raw))
        return AsyncMock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=None))
    session = Mock(get=Mock(side_effect=get))
    return patch("aiohttp.ClientSession", return_value=AsyncMock(__aenter__=AsyncMock(return_value=session),
                                                                 __aexit__=AsyncMock(return_value=None)))


def run(handler, method, routes, **params):
    calls = []
    with fake_sources(routes, calls), patch.object(sc.SourceClient, "wait_turn", AsyncMock()):
        result = asyncio.run(handler.execute(Task(id="t", workflow_id="w", name="t", protocol=method.split("/")[0] + "/v1",
                                                  method=method, params=params)))
    return result, calls


def test_openalex_search_and_work_in_one_record_format():
    result, calls = run(OpenAlexHandler({}), "openalex/search", {"/works": (200, {"meta": {"count": 37630},
                                                                                 "results": [OA_WORK]})},
                        query="workflow provenance", limit=3, min_year=2020, open_access=True)
    assert result.status == TaskStatus.COMPLETED, result.error
    r = result.result
    assert r["total"] == 37630 and r["results"][0]["doi"] == "10.1145/3731599.3767582"
    assert r["results"][0]["abstract"] == "We trace agents" and r["results"][0]["source"] == "openalex"
    params = calls[0][1]
    assert params == {"search": "workflow provenance", "per-page": 3,
                      "filter": "from_publication_date:2020-01-01,is_oa:true"}          # no mailto unless configured
    assert "gleitzeit" in calls[0][2]["User-Agent"]
    _, calls = run(OpenAlexHandler({"email": "me@example.org"}), "openalex/search",
                   {"/works": (200, {"meta": {}, "results": []})}, query="x")
    assert calls[0][1]["mailto"] == "me@example.org"
    work, calls = run(OpenAlexHandler({}), "openalex/work", {"/works/": (200, OA_WORK)}, arxiv="arXiv:2509.13978v2")
    assert calls[0][0].endswith("/works/doi:10.48550/arXiv.2509.13978") and work.result["year"] == 2025
    missing, _ = run(OpenAlexHandler({}), "openalex/work", {"/works/": (404, "not found")}, doi="10.1/none")
    assert missing.status == TaskStatus.FAILED and missing.error.startswith("[TASK_PARAMETER_ERROR]")
    none, _ = run(OpenAlexHandler({}), "openalex/work", {"/works/": (404, "not found")}, doi="10.1/none", missing="none")
    assert none.status == TaskStatus.COMPLETED and none.result is None


def test_crossref_search_and_work():
    item = {"DOI": "10.1371/journal.pone.0309210", "title": ["Recording provenance of workflow runs with RO-Crate"],
            "issued": {"date-parts": [[2024, 9]]}, "container-title": ["PLOS ONE"],
            "author": [{"given": "Simone", "family": "Leo"}], "abstract": "<jats:p>We record runs.</jats:p>"}
    result, calls = run(CrossrefHandler({}), "crossref/search",
                        {"/works": (200, {"message": {"total-results": 433560, "items": [item]}})}, query="provenance")
    r = result.result["results"][0]
    assert result.result["total"] == 433560 and calls[0][1]["query.bibliographic"] == "provenance"
    assert (r["year"], r["venue"], r["authors"], r["abstract"]) == (2024, "PLOS ONE", ["Simone Leo"], "We record runs.")
    work, calls = run(CrossrefHandler({}), "crossref/work", {"/works/": (200, {"message": item})},
                      doi="https://doi.org/10.1371/JOURNAL.PONE.0309210")
    assert calls[0][0].endswith("/works/10.1371/journal.pone.0309210") and work.result["doi"] == "10.1371/journal.pone.0309210"


def test_arxiv_search_paper_and_pdf(tmp_path):
    from gleitzeit.core import files as run_files
    result, calls = run(ArxivHandler({}), "arxiv/search", {"arxiv.org/api": (200, ARXIV_FEED)}, query="workflow provenance")
    assert calls[0][1]["search_query"] == "all:workflow AND all:provenance"          # every word, not any
    r = result.result
    assert r["total"] == 218 and r["results"][0]["arxiv"] == "2509.13978"
    assert r["results"][0]["title"] == "LLM Agents for Interactive Workflow Provenance"
    assert r["results"][0]["doi"] == "10.48550/arxiv.2509.13978" and r["results"][0]["published_doi"] == "10.1145/3731599.3767582"
    _, calls = run(ArxivHandler({}), "arxiv/search", {"arxiv.org/api": (200, ARXIV_FEED)}, query="ti:provenance AND au:souza")
    assert calls[0][1]["search_query"] == "ti:provenance AND au:souza"               # arXiv's syntax as written
    out = tmp_path / "out"
    out.mkdir()
    pdf, _ = run(ArxivHandler({}), "arxiv/pdf", {"arxiv.org/pdf": (200, b"%PDF-1.5 fake")},
                 id="2509.13978", **{run_files.OUTPUT_PARAM: str(out)})
    assert pdf.result == {"arxiv": "2509.13978", "file": "2509.13978.pdf", "size": 13}
    assert (out / "2509.13978.pdf").read_bytes() == b"%PDF-1.5 fake"
    html, _ = run(ArxivHandler({}), "arxiv/pdf", {"arxiv.org/pdf": (200, b"<html>")},
                  id="2509.13978", **{run_files.OUTPUT_PARAM: str(out)})
    assert html.status == TaskStatus.FAILED and "not a PDF" in html.error


@pytest.mark.parametrize("status,code,retried", [(429, "RATE_LIMIT_EXCEEDED", True), (503, "PROVIDER_ERROR", True),
                                                 (400, "TASK_PARAMETER_ERROR", False)])
def test_source_errors_are_retried_or_not(status, code, retried):
    from gleitzeit.core.stateless_retry_service import RetryContext, StatelessRetryService
    result, _ = run(OpenAlexHandler({}), "openalex/search", {"/works": (status, "nope")}, query="x")
    assert result.status == TaskStatus.FAILED and result.error.startswith(f"[{code}]")
    context = RetryContext(task_id="t", workflow_id="w", error_msg=result.error, error_type="", current_attempt=0)
    assert StatelessRetryService(None, {})._is_retryable_error(context) is retried


def test_each_source_has_its_own_shared_rate_limit():
    redis = AsyncMock()
    redis.eval = AsyncMock(return_value=0)
    asyncio.run(sc.SourceClient("arxiv", {}, redis).wait_turn())
    args = redis.eval.call_args.args
    assert args[2].endswith(":arxiv") and args[3] == 3_000_000                       # one request every 3 s


def test_merge_one_publication_once():
    merged = merge({
        "arxiv": [{"title": "LLM Agents for Interactive Workflow Provenance", "doi": "10.48550/arxiv.2509.13978",
                   "arxiv": "2509.13978", "published_doi": "10.1145/3731599.3767582", "source": "arxiv"}],
        "openalex": [{"title": "LLM agents for interactive workflow provenance", "doi": "10.1145/3731599.3767582",
                      "year": 2025, "source": "openalex"},
                     {"title": "Another", "doi": None, "source": "openalex"}],
        "crossref": [{"title": "Another", "doi": "10.1/another", "source": "crossref"}]})
    assert len(merged) == 2
    one = merged[0]
    assert one["doi"] == "10.1145/3731599.3767582" and one["arxiv"] == "2509.13978" and one["year"] == 2025
    assert one["found_by"] == ["arxiv", "openalex"] and set(one["versions"]) == {"10.48550/arxiv.2509.13978",
                                                                                 "10.1145/3731599.3767582"}
    assert merged[1]["doi"] == "10.1/another" and merged[1]["found_by"] == ["crossref", "openalex"]


def test_academic_search_goes_on_when_a_source_fails():
    routes = {"api.openalex.org": (200, {"meta": {"count": 5}, "results": [OA_WORK]}),
              "export.arxiv.org": (503, "down"), "api.crossref.org": (200, {"message": {"total-results": 0, "items": []}})}
    result, _ = run(AcademicHandler({}), "academic/search", routes, query="provenance",
                    sources=["openalex", "arxiv", "crossref"])
    r = result.result
    assert result.status == TaskStatus.COMPLETED, result.error
    assert r["sources"]["openalex"] == {"total": 5, "returned": 1} and r["sources"]["arxiv"]["error"].startswith("[PROVIDER_ERROR]")
    assert r["distinct"] == 1 and r["candidates"][0]["found_by"] == ["openalex"]
    failed, _ = run(AcademicHandler({}), "academic/search", {"api.openalex.org": (503, "down")}, query="x",
                    sources=["openalex"])
    assert failed.status == TaskStatus.FAILED and failed.error.startswith("[PROVIDER_ERROR] every source failed")
    unknown, _ = run(AcademicHandler({}), "academic/search", {}, query="x", sources=["scopus"])
    assert unknown.status == TaskStatus.FAILED and "not scopus" in unknown.error


@pytest.mark.parametrize("params,verified,reason", [
    ({"doi": "10.1145/3731599.3767582", "title": "LLM Agents for Interactive Workflow Provenance"}, True, "DOI matches"),
    ({"arxiv": "2509.13978", "title": "LLM Agents for Interactive Workflow Provenance"}, True, "preprint found"),
    ({"doi": "10.1/other", "title": "LLM Agents for Interactive Workflow Provenance"}, False, "DOI mismatch"),
    ({"doi": "10.1145/3731599.3767582", "title": "Recording provenance of workflow runs with RO-Crate"}, False,
     "DOI matches, but the title differs"),
    ({"title": "LLM Agents for Interactive Workflow Provenance"}, True, "title similarity 1.00"),
])
def test_lookups_are_checked(params, verified, reason, tmp_path):
    from gleitzeit.core import files as run_files
    out = tmp_path / "out"
    out.mkdir()
    routes = {"/works/": (200, OA_WORK), "/works": (200, {"results": [OA_WORK]})}
    result, _ = run(AcademicHandler({}), "academic/lookup", routes, **params, **{run_files.OUTPUT_PARAM: str(out)})
    assert result.result["verified"] is verified and result.result["reason"].startswith(reason), result.result
    assert json.loads((out / "openalex.json").read_text())["id"] == "https://openalex.org/W1"


def test_title_similarity_is_symmetric_and_knows_subtitles():
    full = "LLM Agents for Interactive Workflow Provenance: Reference Architecture and Evaluation Methodology"
    assert title_similarity("LLM Agents for Interactive Workflow Provenance", full) == 1.0
    assert title_similarity("Provenance", full) < 0.5                      # a short title does not match a long one
    assert title_similarity(full, "LLM agents for interactive workflow provenance: reference architecture and "
                                  "evaluation methodology") == 1.0


def test_the_python_api():
    @gz.workflow
    def wf():
        found = gz.academic.search("provenance", sources=["openalex", "arxiv"], limit=5)
        gz.arxiv.pdf("2509.13978", name="pdf")
        return gz.academic.lookup(doi=found.candidates[0].doi, title=found.candidates[0].title, name="check")

    tasks = {t["name"]: t for t in wf.to_dict()["tasks"]}
    assert tasks["academic"]["method"] == "academic/search" and tasks["academic"]["params"]["limit"] == 5
    assert tasks["pdf"]["params"] == {"id": "2509.13978"} and tasks["pdf"]["type"] == "arxiv"
    assert tasks["check"]["params"]["doi"] == "${academic.candidates.0.doi}" and tasks["check"]["depends_on"] == ["academic"]
    with pytest.raises(AttributeError, match="has no method fulltext"):
        gz.openalex.fulltext


def test_a_tasks_timeout_holds_for_that_task_only():
    """The clients are shared by a worker's tasks: one task's `timeout` must not stay for the next."""
    totals = []
    real = sc.aiohttp.ClientTimeout
    routes = {"/works": (200, {"meta": {"count": 1}, "results": [OA_WORK]})}
    handler, academic = OpenAlexHandler({}), AcademicHandler({})
    with patch.object(sc.aiohttp, "ClientTimeout", side_effect=lambda total: totals.append(total) or real(total=total)):
        run(handler, "openalex/search", routes, query="a", timeout=5)
        run(handler, "openalex/search", routes, query="b")
        run(academic, "academic/search", routes, query="c", sources=["openalex"], timeout=7)
        run(academic, "academic/search", routes, query="d", sources=["openalex"])
    assert totals == [5, 60, 7, 60]
