#!/usr/bin/env python3
"""
Agentic RAG: answer a question from documents - with citations, and a check
that the answer is grounded in them.

    python examples/agentic/14_rag.py
    python examples/agentic/14_rag.py "How are failed tasks retried?"
    python examples/agentic/14_rag.py --docs path/to/markdown/docs --model qwen3.5:9b

The documents are Gleitzeit's own docs (docs/**/*.md, one passage per
section). The steps:

1. search terms - the model turns the question into keywords;
2. retrieve - the best passages by keyword score (BM25), a Python task;
3. evidence - per passage, in parallel, the model quotes what answers the
   question (or NONE);
4. answer - from the evidence only, citing it as [1], [2], ...;
5. grounding - a check, as JSON: is every statement supported by the cited
   evidence? Which are not?

Every step is a task of the run: which passages were retrieved, what was
quoted from each, the answer and the check are all in the history - an
answer can be traced back to its sources afterwards.

The grounding check is itself a model: it catches statements without
support, not every misreading. (In a test, a small model turned "these
exceptions fail at once" into "these are retried", cited the right passage -
and the check passed it.) A larger model, or a person reading the cited
passages in the history, catches more. Retrieval is plain
keyword search, to need nothing but the chat model; an embedding search
(e.g. `ollama/embeddings` or a vector store) replaces `retrieve` alone.

Needs: Gleitzeit running (`gleitzeit serve`, on this machine - the worker
reads the docs) and Ollama with the model (`ollama pull qwen3.5:4b`).
"""

import argparse
import os

import gleitzeit as gz

MODEL = "qwen3.5:4b"
QUESTION = "How can a workflow wait until a person approves before it continues?"
DOCS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "docs")
GROUNDING = {"type": "object",
             "properties": {"grounded": {"type": "boolean"},
                            "unsupported": {"type": "array", "items": {"type": "string"}}},
             "required": ["grounded", "unsupported"]}


def ask(prompt, name, **params):
    return gz.ollama(prompt, MODEL, think=False, name=name, timeout=300, retry=2, **params)


@gz.task
def retrieve(docs, question, terms, k=4):
    """The k best passages (sections of the markdown files) for the question and the
    search terms - BM25 over word stems (a term the model repeats weighs more)."""
    import glob
    import math
    import os
    import re

    passages = []
    for path in sorted(glob.glob(os.path.join(docs, "**", "*.md"), recursive=True)):
        if "/archive/" in path or "/design/" in path:
            continue
        text = open(path, encoding="utf-8").read()
        for section in re.split(r"\n(?=## )", text):
            heading = section.strip().splitlines()[0].lstrip("# ").strip() if section.strip() else ""
            if len(section.split()) >= 20:
                passages.append({"source": f"{os.path.relpath(path, docs)} - {heading}", "text": section.strip()[:2500]})

    def words(s):                                 # stems: approve, approval, approved -> approv
        return [w[:6] for w in re.findall(r"[a-z0-9_]+", s.lower()) if len(w) > 2]

    query = words(question + " " + terms["response"])
    docs_words = [words(p["text"]) for p in passages]
    avg = sum(map(len, docs_words)) / max(len(docs_words), 1)
    df = {w: sum(w in set(d) for d in docs_words) for w in set(query)}

    def score(d):
        return sum(query.count(w) * math.log(1 + (len(docs_words) - df[w] + 0.5) / (df[w] + 0.5))
                   * d.count(w) * 2.2 / (d.count(w) + 1.2 * (0.25 + 0.75 * len(d) / avg))
                   for w in set(query) if df[w])

    ranked = sorted(zip(passages, docs_words), key=lambda pd: score(pd[1]), reverse=True)
    return [p for p, _ in ranked[:k]]


@gz.task
def numbered(passages, quotes):
    """The evidence that answers the question, numbered for citing: [1] (source) quote."""
    found = [(p["source"], q["response"].strip()) for p, q in zip(passages, quotes)
             if q and q["response"].strip().upper().rstrip(".") != "NONE"]
    return {"text": "\n\n".join(f"[{i}] ({source})\n{quote}" for i, (source, quote) in enumerate(found, 1)),
            "sources": [source for source, _ in found]}


@gz.task
def result(answer, check, evidence):
    import json
    return {"answer": answer["response"].strip(), "sources": evidence["sources"], **json.loads(check["response"])}


@gz.workflow
def rag(question, docs):
    """Retrieve, extract evidence in parallel, answer with citations, check the grounding."""
    terms = ask(f"Give 6 to 10 search keywords for this question, space separated, nothing else: {question}",
                name="search_terms")
    passages = retrieve(docs, question, terms)

    def evidence(passage):
        return ask(f"Question: {question}\n\nPassage ({passage['source']}):\n{passage['text']}\n\n"
                   "Quote the sentences of the passage that help answer the question, word for word. "
                   "If none do, answer NONE.", name="evidence")

    quotes = gz.map(evidence, passages, join="all_done")
    found = numbered(passages, quotes)
    answer = ask(f"Question: {question}\n\nEvidence:\n{found['text']}\n\nAnswer the question in at most four "
                 "sentences, using only the evidence. Cite it after each statement as [1], [2], ... If the "
                 "evidence does not answer the question, say so.", name="answer")
    check = ask(f"Evidence:\n{found['text']}\n\nAnswer:\n{answer.response}\n\nIs every statement of the answer "
                "supported by the evidence it cites? List the statements that are not. Answer as JSON.",
                name="grounding", format=GROUNDING)
    return result(answer, check, found)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Agentic RAG with citations and a grounding check")
    parser.add_argument("question", nargs="?", default=QUESTION)
    parser.add_argument("--docs", default=DOCS, help="a folder of markdown files (default: Gleitzeit's docs)")
    parser.add_argument("--model", default=MODEL)
    args = parser.parse_args()
    MODEL = args.model

    run = rag.run(args.question, os.path.abspath(args.docs), timeout=900)
    print(run.status, run.workflow_id)
    if not run.ok:
        raise SystemExit(run.errors)
    print("\nRetrieved:", *[f"  {p['source']}" for p in run["retrieve"]], sep="\n")
    print(f"\nAnswer:\n  {run.result['answer']}")
    print("\nCited:", *[f"  [{i}] {s}" for i, s in enumerate(run.result["sources"], 1)], sep="\n")
    print(f"\nGrounded: {run.result['grounded']}"
          + "".join(f"\n  not supported: {s}" for s in run.result["unsupported"]))
