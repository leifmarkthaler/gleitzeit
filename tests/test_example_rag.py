"""examples/rag.py - its plain-Python steps (search, the quote check,
passages), without a server: a task's `.fn` is the plain function."""

import hashlib
import importlib.util
import json
import os

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location(
    "rag_example", os.path.join(HERE, "..", "examples", "rag.py"))
rag = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rag)


def passage(i, text):
    return {"id": f"p{i}", "source": f"doc{i}.md - S", "text": text, "sha256": hashlib.sha256(text.encode()).hexdigest()}


def write_index(tmp_path, passages, vectors, model="m"):
    path = tmp_path / "index.json"
    path.write_text(json.dumps({"format": "gleitzeit-index/1", "model": model, "built_by_run": "workflow-1",
                                "model_digest": "abc", "passages": passages, "vectors": vectors}))
    return str(path)


def query(vector, model="m"):
    return {"model": model, "embeddings": [vector]}


# ---------------------------------------------------------------- search

def test_a_passage_without_a_word_of_the_question_gets_no_keyword_rank(tmp_path):
    # three passages, none shares a word with the question; by meaning the LAST one is
    # nearest - it used to lose to the first ones, which got keyword ranks in file order
    ps = [passage(i, f"alpha beta gamma delta epsilon {i}") for i in range(3)]
    path = write_index(tmp_path, ps, [[1, 0], [0.9, 0.1], [0, 1]])
    found = rag.search.fn(path, "zzz qqq", query([0, 1]), k=3)
    assert [p["id"] for p in found["passages"]] == ["p2", "p1", "p0"]
    assert all(p["words"] is None for p in found["passages"])
    assert found["built_by_run"] == "workflow-1" and found["model_digest"] == "abc"


def test_words_and_meaning_are_fused(tmp_path):
    ps = [passage(0, "retries happen with backoff after errors"), passage(1, "unrelated text about cats here"),
          passage(2, "something else entirely written here")]
    path = write_index(tmp_path, ps, [[0, 1], [0.2, 0.98], [1, 0]])
    found = rag.search.fn(path, "how do retries work", query([1, 0]), k=3)
    by_id = {p["id"]: p for p in found["passages"]}
    assert by_id["p0"]["words"] == 1 and by_id["p1"]["words"] is None
    assert found["passages"][0]["id"] in ("p0", "p2")           # best by words / best by meaning


@pytest.mark.parametrize("passages,vectors,q,message", [
    ([], [], [1, 0], "broken index"),
    ([passage(0, "a b c")], [], [1, 0], "broken index"),
    ([passage(0, "a b c")], [[1, 0, 0]], [1, 0], "dimensions"),
])
def test_a_broken_index_is_refused(tmp_path, passages, vectors, q, message):
    with pytest.raises(ValueError, match=message):
        rag.search.fn(write_index(tmp_path, passages, vectors), "q", query(q))


def test_another_embedding_model_is_refused(tmp_path):
    path = write_index(tmp_path, [passage(0, "a b c")], [[1, 0]], model="m")
    with pytest.raises(ValueError, match="built with m"):
        rag.search.fn(path, "q", query([1, 0], model="other"))


# ---------------------------------------------------------------- the quote check

TEXT = ("Signals let a run wait for something outside it.\n\nA signal task waits until a signal "
        "arrives - e.g. a person approving a step. Without a waiting task, the signal is kept.")


def test_a_quote_found_in_its_passage_becomes_evidence_with_its_position():
    quotes = [{"response": 'A signal task waits until a signal\n   arrives - e.g. a person approving a step.'}]
    out = rag.checked.fn([passage(0, TEXT)], quotes)
    assert out["invented"] == [] and out["failed"] == []
    [e] = out["evidence"]
    assert TEXT[e["start"]:e["end"]] == e["quote"] and e["quote"].startswith("A signal task waits")
    assert e["passage"] == "p0" and e["passage_sha256"] == passage(0, TEXT)["sha256"]
    assert out["text"].startswith("[1] (doc0.md - S)\nA signal task")


def test_an_invented_quote_is_left_out_and_listed():
    quotes = [{"response": "Signals let a run wait for something outside it. Signals are retried three times."}]
    out = rag.checked.fn([passage(0, TEXT)], quotes)
    assert [e["quote"] for e in out["evidence"]] == ["Signals let a run wait for something outside it."]
    assert out["invented"] == [{"source": "doc0.md - S", "quote": "Signals are retried three times."}]
    assert "retried" not in out["text"]


def test_none_and_a_failed_evidence_task():
    out = rag.checked.fn([passage(0, TEXT), passage(1, TEXT)], [{"response": "NONE."}, None])
    assert out == {"text": "", "evidence": [], "invented": [], "failed": ["doc1.md - S"]}


def test_quotation_marks_and_case_do_not_matter():
    out = rag.checked.fn([passage(0, TEXT)], [{"response": '"without a waiting task, the signal is kept."'}])
    assert len(out["evidence"]) == 1 and out["invented"] == []


# ---------------------------------------------------------------- passages

def test_a_long_section_is_split_at_paragraphs_not_cut_off(tmp_path):
    paragraphs = [f"Paragraph {i} " + "word " * 60 for i in range(8)]
    (tmp_path / "a.md").write_text("# Title\n\n" + "\n\n".join(paragraphs))
    batches = rag.passages.fn(str(tmp_path), max_chars=800)
    found = [p for b in batches for p in b["passages"]]
    assert len(found) > 1 and all(len(p["text"]) <= 800 for p in found)
    joined = "\n\n".join(p["text"] for p in found)
    assert all(par.strip() in joined for par in paragraphs)            # nothing lost
    assert found[0]["id"].endswith(f"(1/{len(found)})")
    assert all(p["sha256"] == hashlib.sha256(p["text"].encode()).hexdigest() for p in found)


# the two quotes a real run rejected (formatting marks in the passage, an ellipsis)
SIGNALS = ("# Signals\n\nA signal task lets a run wait for something that happens outside it - a\n"
           "person approving a step, another workflow finishing - or tell other runs that\nsomething happened. "
           "The run is `waiting` until the signal arrives;\n`approval` then completes with the payload.\n\n"
           "`send_signal(workflow_id, name, payload=None, sender=None)` delivers a signal\n"
           "to a running workflow - for a `signal/wait` task (or `gz.approval`).")


def test_formatting_marks_in_the_passage_do_not_matter():
    quote = ("`send_signal(workflow_id, name, payload=None, sender=None)` delivers a signal to a running "
             "workflow - for a `signal/wait` task (or `gz.approval`).")
    out = rag.checked.fn([passage(0, SIGNALS)], [{"response": quote}])
    [e] = out["evidence"]
    assert out["invented"] == [] and e["quote"].startswith("`send_signal(") and e["quote"].endswith("`gz.approval`).")
    assert SIGNALS[e["start"]:e["end"]] == e["quote"]


def test_an_ellipsis_is_a_gap_each_part_is_checked():
    quote = ("A signal task lets a run wait for something that happens outside it - a person approving a step...\n"
             "The run is `waiting` until the signal arrives; `approval` then completes with the payload.")
    out = rag.checked.fn([passage(0, SIGNALS)], [{"response": quote}])
    assert out["invented"] == [] and len(out["evidence"]) == 2
    assert out["evidence"][0]["quote"].endswith("approving a step")


# ---------------------------------------------------------------- save (0.3.3)

def batch(*texts):
    return {"passages": [passage(i, t) for i, t in enumerate(texts)], "texts": list(texts)}


def embedded(*vectors, model="m", digest="d1"):
    return {"model": model, "model_digest": digest, "embeddings": [list(v) for v in vectors]}


def test_an_empty_docs_folder_says_so(tmp_path):
    """save read vectors[0] before its own check - an IndexError instead of the message."""
    with pytest.raises(ValueError, match="No passages found"):
        rag.save.fn([], [], str(tmp_path / "i.json"), "workflow-1")


@pytest.mark.parametrize("vectors,message", [
    ([embedded([1, 0])], "1 embedding results for 2 batches"),                       # zip used to cut it short
    ([embedded([1, 0]), embedded()], "batch 1: 0 vectors for 1 passages"),
    ([embedded([1, 0]), None], "batch 1: 0 vectors"),
    ([embedded([1, 0]), embedded([0, 1], digest="d2")], "different models or versions"),
    ([embedded([1, 0]), embedded([0, 1], model="other")], "different models or versions"),
    ([embedded([1, 0]), embedded([0, 1, 0])], "different sizes"),
])
def test_save_refuses_what_does_not_fit_together(tmp_path, vectors, message):
    with pytest.raises(ValueError, match=message):
        rag.save.fn([batch("a b c"), batch("d e f")], vectors, str(tmp_path / "i.json"), "workflow-1")


@pytest.fixture(autouse=True)
def output_dir(tmp_path, monkeypatch):
    """A task's output folder - the worker provides it as a global."""
    folder = tmp_path / "output"
    folder.mkdir()
    monkeypatch.setattr(rag, "output_dir", str(folder), raising=False)
    return folder


def test_save_records_the_digest_the_embedding_reported_and_leaves_no_temporary_file(tmp_path, output_dir):
    path = tmp_path / "i.json"
    out = rag.save.fn([batch("a b c"), batch("d e f")], [embedded([1, 0]), embedded([0, 1])], str(path), "workflow-1")
    index = json.loads(path.read_text())
    assert out["model_digest"] == index["model_digest"] == "d1" and index["built_by_run"] == "workflow-1"
    assert index["dimensions"] == 2 and len(index["passages"]) == len(index["vectors"]) == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == ["i.json", "output"]
    # the same bytes kept as a file of the run: the SHA-256 an ask records finds it after a rebuild
    copy = (output_dir / "index.json").read_bytes()
    assert copy == path.read_bytes() and hashlib.sha256(copy).hexdigest() == out["sha256"]


@pytest.mark.parametrize("response", ["[1-2-3]", "[1,,2]", "[2 3]"])
def test_a_malformed_citation_is_reported_not_a_crash(response):
    out = rag.citations.fn({"response": f"An answer {response}."}, {"evidence": [{}, {}, {}]})
    assert out["valid"] is False and f"not a citation: {response}" in out["problems"]


# ---------------------------------------------------------------- search: the model's version (0.3.3)

def test_a_changed_model_version_is_refused(tmp_path):
    path = write_index(tmp_path, [passage(0, "a b c")], [[1, 0]])                   # model_digest "abc"
    with pytest.raises(ValueError, match="has changed since the index was built"):
        rag.search.fn(path, "q", {"model": "m", "model_digest": "xyz", "embeddings": [[1, 0]]})
    same = rag.search.fn(path, "q", {"model": "m", "model_digest": "abc", "embeddings": [[1, 0]]})
    assert same["model_check"] == "same version"
    assert rag.search.fn(path, "q", query([1, 0]))["model_check"] == "version unknown - same name only"


# ---------------------------------------------------------------- the citation check (0.3.3)

def evidence_of(n):
    return {"evidence": [{"source": f"s{i}"} for i in range(n)]}


@pytest.mark.parametrize("text,valid,cited", [
    ("A [1]. B [2].", True, [1, 2]),
    ("A [1, 2] and [3-4].", True, [1, 2, 3, 4]),
    ("See [the docs](http://x) and [2].", True, [2]),                               # a link is no citation
    ("A [5].", False, [5]),                                                          # no such evidence
    ("A [1a].", False, []),
    ("A [3-1].", False, []),
    ("No citations at all.", False, []),
])
def test_citations_are_checked_against_the_evidence(text, valid, cited):
    out = rag.citations.fn({"response": text}, evidence_of(4))
    assert out["valid"] is valid and out["cited"] == cited, out


def test_no_evidence_and_no_citation_is_valid():
    out = rag.citations.fn({"response": "The evidence does not answer the question."}, evidence_of(0))
    assert out["valid"] and out["problems"] == []
