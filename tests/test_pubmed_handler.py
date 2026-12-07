"""The PubMed handler (handlers/pubmed.py) against a mocked NCBI: the requests
it sends, the API key (used when there is one, never in a result), NCBI's
rate limit, errors that are retried or not, the full text as files."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock, patch

import pytest

import gleitzeit as gz
from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers import pubmed as pm
from gleitzeit.handlers.pubmed import PubMedHandler, parse_jats

JATS = """<?xml version="1.0"?><pmc-articleset><article>
<front><journal-meta><journal-title-group><journal-title>Spine J</journal-title></journal-title-group></journal-meta>
<article-meta><article-id pub-id-type="pmid">111</article-id><article-id pub-id-type="doi">10.1/x</article-id>
<title-group><article-title>Revision after fusion</article-title></title-group>
<pub-date><year>2025</year></pub-date>
<permissions><license xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="https://creativecommons.org/licenses/by/4.0/"/></permissions>
<abstract><p>We studied revisions.</p></abstract></article-meta></front>
<body><sec><title>Results</title><p>Revision rate was 12%.</p></sec></body>
<back><ref-list><ref/><ref/></ref-list></back></article></pmc-articleset>"""


def task(method, **params):
    return Task(id="t1", workflow_id="w1", name="pm", protocol="pubmed/v1", method=method, params=params)


def run(handler, the_task, replies):
    """Execute against a fake NCBI: `replies` - (status, body) per request, in
    order. Returns (result, [(url, params) of each request])."""
    calls, queue = [], list(replies)

    def get(url, params=None):
        calls.append((url, dict(params or {})))
        status, body = queue.pop(0)
        response = AsyncMock(status=status, text=AsyncMock(return_value=body if isinstance(body, str) else json.dumps(body)))
        return AsyncMock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=None))

    session = Mock(get=Mock(side_effect=get))
    with patch("aiohttp.ClientSession") as cls, patch.object(PubMedHandler, "_wait_turn", AsyncMock()):
        cls.return_value = AsyncMock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=None))
        result = asyncio.run(handler.execute(the_task))
    return result, calls


@pytest.fixture
def no_key(monkeypatch, tmp_path):
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    return PubMedHandler({"api_key_file": str(tmp_path / "none")})


def test_a_search_with_open_access_and_pmc_ids(no_key):
    result, calls = run(no_key, task("pubmed/search", query="spine revision", open_access=True, limit=2), [
        (200, {"esearchresult": {"count": "40", "idlist": ["111", "222"], "querytranslation": "spine[All]"}}),
        (200, {"records": [{"pmid": 111, "pmcid": "PMC9", "doi": "10.1/x"}, {"pmid": 222}]})])
    assert result.status == TaskStatus.COMPLETED, result.error
    assert result.result["records"] == [{"pmid": "111", "pmcid": "PMC9", "doi": "10.1/x"},
                                        {"pmid": "222", "pmcid": None, "doi": None}]
    assert result.result["count"] == 40 and result.result["returned"] == 2
    url, params = calls[0]
    assert url.endswith("/esearch.fcgi") and params["term"] == "(spine revision) AND pubmed pmc open access[filter]"
    assert params["retmax"] == 2 and params["tool"] == "gleitzeit" and "api_key" not in params
    assert calls[1][1]["ids"] == "111,222"


def test_the_api_key_is_used_but_never_shown(monkeypatch, tmp_path):
    key_file = tmp_path / "ncbi_api_key"
    key_file.write_text("secret-ncbi-key\n")
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    handler = PubMedHandler({"api_key_file": str(key_file)})
    result, calls = run(handler, task("pubmed/search", query="x", with_pmcid=False),
                        [(200, {"esearchresult": {"count": "0", "idlist": []}})])
    assert calls[0][1]["api_key"] == "secret-ncbi-key"
    assert "secret-ncbi-key" not in json.dumps(result.result)
    failed, _ = run(handler, task("pubmed/search", query="x"), [(400, "bad request for api_key=secret-ncbi-key")])
    assert failed.status == TaskStatus.FAILED and "secret-ncbi-key" not in failed.error and "***" in failed.error
    monkeypatch.setenv("NCBI_API_KEY", "from-env")                        # the environment first
    _, calls = run(handler, task("pubmed/search", query="x", with_pmcid=False),
                   [(200, {"esearchresult": {"count": "0", "idlist": []}})])
    assert calls[0][1]["api_key"] == "from-env"


def test_the_rate_limit_is_higher_with_a_key(no_key):
    loop = asyncio.new_event_loop()
    try:
        async def three(keyed):
            start = loop.time()
            for _ in range(3):
                await no_key._wait_turn(keyed)
            return loop.time() - start
        slow = loop.run_until_complete(three(False))
        no_key._limiter = {"lock": asyncio.Lock(), "next": 0.0}
        fast = loop.run_until_complete(three(True))
    finally:
        loop.close()
    assert slow >= 2 / pm.RATE_WITHOUT_KEY - 0.05 and fast < slow / 2


@pytest.mark.parametrize("status,code,retried", [(429, "RATE_LIMIT_EXCEEDED", True), (503, "PROVIDER_ERROR", True),
                                                 (400, "TASK_PARAMETER_ERROR", False)])
def test_errors_are_retried_or_not(no_key, status, code, retried):
    from gleitzeit.core.stateless_retry_service import RetryContext, StatelessRetryService
    result, _ = run(no_key, task("pubmed/search", query="x"), [(status, "nope")])
    assert result.status == TaskStatus.FAILED and result.error.startswith(f"[{code}]")
    service = StatelessRetryService(None, {})
    context = RetryContext(task_id="t", workflow_id="w", error_msg=result.error, error_type="",
                           current_attempt=0)
    assert service._is_retryable_error(context) is retried


def test_summary_and_abstract(no_key):
    result, calls = run(no_key, task("pubmed/summary", pmids=["111"]), [(200, {"result": {"uids": ["111"], "111": {
        "title": "T", "fulljournalname": "Spine J", "pubdate": "2025 Mar", "authors": [{"name": "Lee A"}],
        "articleids": [{"idtype": "doi", "value": "10.1/x"}, {"idtype": "pmc", "value": "PMC9"}]}}})])
    assert result.result == [{"pmid": "111", "title": "T", "journal": "Spine J", "year": "2025",
                              "authors": ["Lee A"], "doi": "10.1/x", "pmcid": "PMC9"}]
    xml = ("<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>111</PMID><Article><Journal><Title>Spine J</Title>"
           "<JournalIssue><PubDate><Year>2025</Year></PubDate></JournalIssue></Journal><ArticleTitle>T</ArticleTitle>"
           "<Abstract><AbstractText Label=\"METHODS\">We looked.</AbstractText><AbstractText>Found it.</AbstractText>"
           "</Abstract></Article></MedlineCitation></PubmedArticle></PubmedArticleSet>")
    result, _ = run(no_key, task("pubmed/abstract", pmids="111"), [(200, xml)])
    assert result.result == [{"pmid": "111", "title": "T", "journal": "Spine J", "year": "2025",
                              "abstract": "METHODS: We looked.\nFound it."}]
    bad, _ = run(no_key, task("pubmed/summary", pmids=["abc"]), [])
    assert bad.status == TaskStatus.FAILED and "pmids" in bad.error


def test_the_full_text_as_files(no_key, tmp_path):
    from gleitzeit.core import files as run_files
    out = tmp_path / "out"
    out.mkdir()
    result, calls = run(no_key, task("pubmed/fulltext", pmcid="9", **{run_files.OUTPUT_PARAM: str(out)}), [(200, JATS)])
    assert result.status == TaskStatus.COMPLETED, result.error
    assert calls[0][1] == {"db": "pmc", "id": "PMC9", "retmode": "xml", "tool": "gleitzeit"}
    r = result.result
    assert (r["pmcid"], r["pmid"], r["doi"], r["year"], r["references"]) == ("PMC9", "111", "10.1/x", "2025", 2)
    assert r["license"] == "https://creativecommons.org/licenses/by/4.0/" and r["files"] == ["paper.xml", "paper.json"]
    paper = json.loads((out / "paper.json").read_text())
    assert paper["text"] == "Results\nRevision rate was 12%." and paper["abstract"] == "We studied revisions."
    assert (out / "paper.xml").read_text() == JATS


def test_a_paper_outside_the_open_access_subset_fails_at_once(no_key):
    result, _ = run(no_key, task("pubmed/fulltext", pmcid="PMC1"), [(200, "<pmc-articleset><error/></pmc-articleset>")])
    assert result.status == TaskStatus.FAILED and result.error.startswith("[TASK_PARAMETER_ERROR]")
    assert "open-access" in result.error
    bad, _ = run(no_key, task("pubmed/fulltext", pmcid="../x"), [])
    assert bad.status == TaskStatus.FAILED and "PMC id" in bad.error


def test_the_python_api():
    @gz.workflow
    def papers():
        found = gz.pubmed.search("spine", open_access=True, limit=5)
        return gz.pubmed.fulltext(found.records[0].pmcid, name="text")

    tasks = {t["name"]: t for t in papers.to_dict()["tasks"]}
    assert tasks["search"]["type"] == "pubmed" and tasks["search"]["method"] == "pubmed/search"
    assert tasks["search"]["params"] == {"query": "spine", "open_access": True, "limit": 5}
    assert tasks["text"]["params"]["pmcid"] == "${search.records.0.pmcid}" and tasks["text"]["depends_on"] == ["search"]


def test_parse_jats_needs_an_article():
    with pytest.raises(ValueError):
        parse_jats("<pmc-articleset/>", "PMC1")


def test_a_request_waits_the_configured_time_not_the_whole_tasks_timeout():
    """The task's own timeout (300 by default, always set) is for the whole task; a request
    waits `timeout` from the params, else handlers.pubmed.config.timeout (60)."""
    import asyncio
    from unittest.mock import AsyncMock
    from gleitzeit.core.models import Task
    from gleitzeit.handlers.pubmed import PubMedHandler
    for params, config, expected in (({}, {}, 60), ({"timeout": 9}, {}, 9), ({}, {"timeout": 20}, 20)):
        handler = PubMedHandler(config)
        handler._search = AsyncMock(return_value={})
        task = Task(id="t", workflow_id="w", name="t", protocol="pubmed/v1", method="pubmed/search",
                    params={"query": "x", **params}, timeout=300)
        asyncio.run(handler.execute(task))
        assert handler._search.call_args.args[1] == expected
