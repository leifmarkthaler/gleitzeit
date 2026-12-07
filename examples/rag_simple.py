#!/usr/bin/env python3
"""
RAG in a few lines: find the passages that fit a question, answer from them
with citations. The short version of rag.py.

    python examples/rag_simple.py "How are failed tasks retried?"

It embeds every passage on every question - fine for a small folder. For an
index built once, checked quotes, citations and grounding, and a record of
which index and model answered: rag.py (auditable hybrid RAG).

Needs: Gleitzeit running (`gleitzeit serve`, on this machine - its worker reads
the docs) and Ollama: `ollama pull qwen3.5:4b` and `ollama pull nomic-embed-text`.
"""

import os
import sys

import gleitzeit as gz

DOCS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "features")


@gz.task
def passages(folder):
    """The markdown files in `folder`, one passage per section."""
    import glob
    import re
    return [section.strip() for path in sorted(glob.glob(f"{folder}/*.md"))
            for section in re.split(r"\n(?=## )", open(path, encoding="utf-8").read())
            if len(section.split()) >= 20]


@gz.task
def best(texts, vectors, question, k=3):
    """The k passages nearest to the question (the vectors are normalised: dot product = cosine)."""
    q = question["embeddings"][0]
    scores = [sum(a * b for a, b in zip(q, v)) for v in vectors["embeddings"]]
    top = sorted(range(len(texts)), key=scores.__getitem__, reverse=True)[:k]
    return "\n\n".join(f"[{n}] {texts[i]}" for n, i in enumerate(top, 1))


@gz.task
def as_documents(texts):
    """The passages as nomic-embed-text wants them embedded."""
    return ["search_document: " + text for text in texts]


@gz.workflow
def rag(question, folder):
    texts = passages(folder)
    # nomic-embed-text wants to know which is which: a passage or a question
    vectors = gz.embed(as_documents(texts), "nomic-embed-text", name="embed_passages")
    query = gz.embed("search_query: " + question, "nomic-embed-text", name="embed_question")
    evidence = best(texts, vectors, query)
    return gz.ollama(f"Question: {question}\n\nPassages:\n{evidence}\n\nAnswer in at most three sentences, "
                     "using only the passages, and cite them as [1], [2], ...", "qwen3.5:4b",
                     think=False, name="answer")


if __name__ == "__main__":
    question = sys.argv[1] if len(sys.argv) > 1 else "How are failed tasks retried?"
    run = rag.run(question, os.path.abspath(DOCS), timeout=600)
    print(run.result.response if run.ok else run.errors)
