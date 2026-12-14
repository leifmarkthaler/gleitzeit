"""
F15 (M9-2): NCBI answers trouble of its own backend with status 400 ("Error:
External viewer error: Empty Response. Bytes read: ", seen in pedtriage run
workflow-15d2a121 for a PMID that loaded fine minutes earlier). v0.5.8 treated
every such 400 as a parameter error - never retried, `retry=` could not help.

Now a 400 whose body shows a backend failure (or is empty) is tried again,
each attempt in its turn of the shared rate limit, and after the last one it is
a retryable provider error naming the attempts. A genuine parameter error still
fails at once; 429 and 5xx are as before. Mocked NCBI answers - no requests.
"""

import asyncio
import json
from unittest.mock import AsyncMock, Mock, patch

import pytest

from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers import pubmed as pm
from gleitzeit.handlers.pubmed import PubMedHandler

SEEN = "Error: External viewer error: Empty Response. Bytes read: "
SEARCH_OK = {"esearchresult": {"count": "1", "idlist": ["111"], "querytranslation": "x"}}


def task(method, **params):
    return Task(id="t1", workflow_id="w1", name="pm", protocol="pubmed/v1", method=method, params=params)


def run(handler, the_task, replies):
    """Execute against a fake NCBI: (status, body) per request, in order.
    Returns (result, number of requests, number of rate-limit turns taken)."""
    calls, queue = [], list(replies)

    def get(url, params=None):
        calls.append(url)
        status, body = queue.pop(0)
        response = AsyncMock(status=status, text=AsyncMock(
            return_value=body if isinstance(body, str) else json.dumps(body)))
        return AsyncMock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=None))

    session = Mock(get=Mock(side_effect=get))
    turns = AsyncMock()
    with patch("aiohttp.ClientSession") as cls, patch.object(PubMedHandler, "_wait_turn", turns):
        cls.return_value = AsyncMock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=None))
        result = asyncio.run(handler.execute(the_task))
    return result, len(calls), turns.await_count


def retryable(error):
    from gleitzeit.core.stateless_retry_service import RetryContext, StatelessRetryService
    context = RetryContext(task_id="t", workflow_id="w", error_msg=error, error_type="", current_attempt=0)
    return StatelessRetryService(None, {})._is_retryable_error(context)


@pytest.fixture
def handler(monkeypatch, tmp_path):
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    monkeypatch.setattr(pm, "TRANSIENT_BACKOFF", 0.0, raising=False)    # no real waiting in the tests
    return PubMedHandler({"api_key_file": str(tmp_path / "none")})


@pytest.mark.parametrize("body", [SEEN, "", "  \n", "<html>Empty Response</html>"])
def test_a_transient_400_is_tried_again_and_succeeds(handler, body):
    result, requests, turns = run(handler, task("pubmed/search", query="x", with_pmcid=False),
                                  [(400, body), (200, SEARCH_OK)])
    assert result.status == TaskStatus.COMPLETED, result.error
    assert result.result["records"][0]["pmid"] == "111"
    assert requests == 2
    assert turns == 2                           # each attempt waited its turn in the rate limit


def test_an_abstract_with_the_seen_answer_is_tried_again(handler):
    efetch = ('<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>175</PMID><Article>'
              '<ArticleTitle>T</ArticleTitle><Abstract><AbstractText>A</AbstractText></Abstract>'
              '</Article></MedlineCitation></PubmedArticle></PubmedArticleSet>')
    result, requests, _ = run(handler, task("pubmed/abstract", pmids=["175"]), [(400, SEEN), (200, efetch)])
    assert result.status == TaskStatus.COMPLETED, result.error
    assert requests == 2


def test_after_the_last_attempt_it_is_a_retryable_provider_error(handler):
    attempts = getattr(pm, "TRANSIENT_ATTEMPTS", 3)
    result, requests, _ = run(handler, task("pubmed/search", query="x"), [(400, SEEN)] * attempts)
    assert result.status == TaskStatus.FAILED
    assert result.error.startswith("[PROVIDER_UNHEALTHY]"), result.error   # transient by its code (MT-1)
    assert f"{attempts} attempts" in result.error
    assert "400" in result.error                # the status that occurred
    assert "502" not in result.error and "(status " not in result.error   # none that did not
    assert requests == attempts
    assert retryable(result.error)              # the task's `retry` can still help


def test_an_answer_that_is_not_json_names_no_status_it_did_not_get(handler):
    """MT-1: a 200 whose body is not JSON was reported as "(status 502)"."""
    result, requests, _ = run(handler, task("pubmed/search", query="x"), [(200, "<html>maintenance</html>")])
    assert result.status == TaskStatus.FAILED
    assert result.error.startswith("[PROVIDER_UNHEALTHY]"), result.error
    assert "NCBI answered 200" in result.error and "502" not in result.error, result.error
    assert retryable(result.error)


@pytest.mark.parametrize("body", ['{"error":"Invalid uid 12x at position=0"}',
                                  "Error: Invalid query syntax", "Bad Request: unknown parameter retmode"])
def test_a_genuine_parameter_error_fails_at_once(handler, body):
    result, requests, _ = run(handler, task("pubmed/search", query="x"), [(400, body)])
    assert result.status == TaskStatus.FAILED
    assert result.error.startswith("[TASK_PARAMETER_ERROR]"), result.error
    assert requests == 1
    assert not retryable(result.error)


@pytest.mark.parametrize("status,code", [(429, "RATE_LIMIT_EXCEEDED"), (503, "PROVIDER_ERROR")])
def test_429_and_5xx_are_as_before(handler, status, code):
    result, requests, _ = run(handler, task("pubmed/search", query="x"), [(status, SEEN)])
    assert result.status == TaskStatus.FAILED and result.error.startswith(f"[{code}]")
    assert requests == 1                        # retried by the task's `retry`, not here
    assert retryable(result.error)
