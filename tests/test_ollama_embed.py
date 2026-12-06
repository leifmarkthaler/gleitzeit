"""Batch embeddings: `ollama/embeddings` with `input` (a text or a list of
texts) is one call to Ollama's /api/embed; `prompt` keeps the old single-text
call. gz.embed builds the task."""

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest

import gleitzeit as gz
from gleitzeit.api.routes.workflows import _check_workflow
from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.handlers.ollama import OllamaHandler


def task(**params):
    return Task(id="t1", workflow_id="w1", name="embed", protocol="ollama/v1",
                method="ollama/embeddings", params={"model": "nomic-embed-text", **params})


TAGS = {"models": [{"name": "nomic-embed-text:latest", "model": "nomic-embed-text:latest",
                   "digest": "0a109f42"}]}


def run(params, reply, status=200, tags=TAGS, tags_status=200):
    """Execute an embeddings task against a mocked Ollama; (result, the POST calls).
    `tags`: what /api/tags answers (the model's digest), or an exception it raises."""
    response = AsyncMock()
    response.status = status
    response.json = AsyncMock(return_value=reply)
    response.text = AsyncMock(return_value=str(reply))
    post_cm = AsyncMock()
    post_cm.__aenter__ = AsyncMock(return_value=response)
    post_cm.__aexit__ = AsyncMock(return_value=None)
    session = AsyncMock()
    session.post = Mock(return_value=post_cm)
    tags_response = AsyncMock()
    tags_response.status = tags_status
    tags_response.json = AsyncMock(return_value=tags)
    get_cm = AsyncMock()
    get_cm.__aenter__ = AsyncMock(side_effect=tags) if isinstance(tags, Exception) else AsyncMock(return_value=tags_response)
    get_cm.__aexit__ = AsyncMock(return_value=None)
    session.get = Mock(return_value=get_cm)
    session_cm = AsyncMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=None)
    handler = OllamaHandler({"base_url": "http://ollama:11434", "timeout": 30})
    with patch("aiohttp.ClientSession", return_value=session_cm):
        result = asyncio.run(handler.execute(task(**params)))
    return result, session.post.call_args_list


def test_a_list_of_texts_is_one_call_to_api_embed():
    result, calls = run({"input": ["a", "b", "c"]},
                        {"model": "nomic-embed-text", "embeddings": [[0.1, 0.2], [0.3, 0.4], [0.5, 0.6]]})
    assert result.status == TaskStatus.COMPLETED
    assert result.result == {"embeddings": [[0.1, 0.2], [0.3, 0.4], [0.5, 0.6]],
                             "model": "nomic-embed-text", "model_digest": "0a109f42", "dimensions": 2}
    assert len(calls) == 1
    assert calls[0].args[0] == "http://ollama:11434/api/embed"
    assert calls[0].kwargs["json"] == {"model": "nomic-embed-text", "input": ["a", "b", "c"]}


def test_one_text_as_input_and_settings_passed_on():
    result, calls = run({"input": "a", "truncate": True, "keep_alive": "5m"},
                        {"model": "nomic-embed-text", "embeddings": [[1.0, 0.0, 0.0]]})
    assert result.result["embeddings"] == [[1.0, 0.0, 0.0]] and result.result["dimensions"] == 3
    assert calls[0].kwargs["json"] == {"model": "nomic-embed-text", "input": "a",
                                       "truncate": True, "keep_alive": "5m"}


def test_prompt_keeps_the_single_text_call():
    result, calls = run({"prompt": "a"}, {"embedding": [0.1, 0.2]})
    assert result.status == TaskStatus.COMPLETED
    assert result.result == {"embedding": [0.1, 0.2], "model": "nomic-embed-text"}
    assert calls[0].args[0] == "http://ollama:11434/api/embeddings"


@pytest.mark.parametrize("params,message", [
    ({}, "needs either `input`"),
    ({"input": ["a"], "prompt": "a"}, "needs either `input`"),
    ({"input": []}, "non-empty list of texts"),
    ({"input": ["a", 3]}, "non-empty list of texts"),
])
def test_wrong_parameters_fail_without_a_call(params, message):
    result, calls = run(params, {})
    assert result.status == TaskStatus.FAILED and message in result.error
    assert calls == []


def test_fewer_vectors_than_texts_is_an_error():
    result, _ = run({"input": ["a", "b"]}, {"embeddings": [[0.1]]})
    assert result.status == TaskStatus.FAILED
    assert "returned 1 embeddings for 2 texts" in result.error


def test_an_ollama_error_carries_its_status():
    result, _ = run({"input": ["a"]}, {"error": "model not found"}, status=404)
    assert result.status == TaskStatus.FAILED and "status 404" in result.error


def test_gz_embed_builds_the_task():
    @gz.task
    def passages():
        return ["a", "b"]

    @gz.workflow
    def index():
        return gz.embed(passages(), "nomic-embed-text", name="vectors", truncate=True)

    t = index.to_dict()["tasks"][1]
    assert t == {"name": "vectors", "type": "ollama", "method": "ollama/embeddings", "depends_on": ["passages"],
                 "params": {"input": "${passages}", "model": "nomic-embed-text", "truncate": True}}

    @gz.workflow
    def nothing():
        return gz.embed([], "nomic-embed-text")

    with pytest.raises(gz.DefinitionError, match="at least one text"):
        nothing.to_dict()


def test_submit_accepts_input_and_flags_a_typo():
    def check(params):
        return asyncio.run(_check_workflow({"name": "w", "tasks": [
            {"name": "e", "type": "ollama", "method": "ollama/embeddings", "params": params}]}))[1]
    assert check({"model": "m", "input": ["a", "b"]}) == []
    assert any("inputs" in e for e in check({"model": "m", "inputs": ["a"]}))


@pytest.mark.parametrize("tags,tags_status", [
    ({"models": [{"name": "other:latest", "digest": "x"}]}, 200),     # not there
    ({}, 500),                                                        # Ollama says no
    (RuntimeError("tags down"), 200),                                 # the request fails
])
def test_an_unknown_digest_is_none_and_the_embedding_still_succeeds(tags, tags_status):
    result, _ = run({"input": ["a"]}, {"model": "nomic-embed-text", "embeddings": [[1.0]]},
                    tags=tags, tags_status=tags_status)
    assert result.status == TaskStatus.COMPLETED
    assert result.result["model_digest"] is None and result.result["embeddings"] == [[1.0]]


def test_the_digest_of_a_tagged_model():
    tags = {"models": [{"name": "bge-m3:567m", "model": "bge-m3:567m", "digest": "d1"},
                       {"name": "bge-m3:latest", "model": "bge-m3:latest", "digest": "d2"}]}
    result, _ = run({"input": ["a"], "model": "bge-m3:567m"}, {"model": "bge-m3:567m", "embeddings": [[1.0]]},
                    tags=tags)
    assert result.result["model_digest"] == "d1"
