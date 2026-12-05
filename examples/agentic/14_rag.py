#!/usr/bin/env python3
"""
Agentic RAG: answer questions from documents - with embeddings, citations
and a check that the answer is grounded in them.

    python examples/agentic/14_rag.py index                      # once: build the index
    python examples/agentic/14_rag.py ask                        # an example question
    python examples/agentic/14_rag.py ask "How are failed tasks retried?"
    python examples/agentic/14_rag.py index --docs path/to/markdown --index my-index.json

Two workflows - index once, ask many times:

index  1. passages - the markdown files, one passage per section;
       2. embed    - in batches, in parallel (`gz.embed`, one Ollama call per
                     batch, a failed batch is retried on its own);
       3. save     - the index file; the run records its SHA-256.

ask    1. embed the question;
       2. search   - hybrid: by meaning (cosine of the embeddings) and by
                     words (BM25), the rankings fused - each finds what the
                     other misses; with the index's hash and model;
       3. evidence - per passage, in parallel, the model quotes what answers
                     the question (or NONE);
       4. answer   - from the evidence only, citing it as [1], [2], ...;
       5. grounding - a check, as JSON: is every statement supported by the
                     cited evidence? Which are not?

Every step is a task of a run, so an answer can be traced back afterwards:
to the passages it cites, to the index those came from (its hash) and to
the run that built that index. The grounding check is itself a model: it
catches statements without support, not every misreading (in a test, a
small model turned "these exceptions fail at once" into "these are retried"
and the check passed it) - a person can follow the citations in the history.

Why hybrid: on questions about these docs, embeddings found the right
passage when the question used other words than the docs ("API keys" ->
"Endpoints and keys"), keyword search when it used the same ones ("approves"
-> signals); together they found both.

The search compares the question with every passage - fine for thousands of
passages. For millions, replace `search` alone with a vector index (usearch,
FAISS, a vector database) and a search engine for the words.

Needs: Gleitzeit running (`gleitzeit serve`, on this machine - its workers
read the docs and write the index) and Ollama with a chat and an embedding
model: `ollama pull qwen3.5:4b` and `ollama pull nomic-embed-text`.
"""

import argparse
import os

import gleitzeit as gz

MODEL = "qwen3.5:4b"
EMBEDDING_MODEL = "nomic-embed-text"     # wants "search_document: " / "search_query: " in front of texts
QUESTION = "How can a workflow wait until a person approves before it continues?"
HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(HERE, "..", "..", "docs")
INDEX = os.path.join(HERE, "docs-index.json")
GROUNDING = {"type": "object",
             "properties": {"grounded": {"type": "boolean"},
                            "unsupported": {"type": "array", "items": {"type": "string"}}},
             "required": ["grounded", "unsupported"]}


def ask(prompt, name, **params):
    return gz.ollama(prompt, MODEL, think=False, name=name, timeout=300, retry=2, **params)


# ---------------------------------------------------------------- index

@gz.task
def passages(docs, batch_size=32):
    """The markdown files under `docs`, one passage per section, in batches for embedding."""
    import glob
    import os
    import re

    found = []
    for path in sorted(glob.glob(os.path.join(docs, "**", "*.md"), recursive=True)):
        if "/archive/" in path or "/design/" in path:
            continue
        for section in re.split(r"\n(?=## )", open(path, encoding="utf-8").read()):
            section = section.strip()
            if len(section.split()) >= 20:
                heading = section.splitlines()[0].lstrip("# ").strip()
                found.append({"source": f"{os.path.relpath(path, docs)} - {heading}", "text": section[:2500]})
    return [{"passages": found[i:i + batch_size],
             "texts": ["search_document: " + p["text"] for p in found[i:i + batch_size]]}
            for i in range(0, len(found), batch_size)]


def embed_batch(batch):
    return gz.embed(batch["texts"], EMBEDDING_MODEL, name="embed", timeout=300, retry=2)


@gz.task
def save(batches, vectors, path):
    """Write the index (passages and their vectors) to `path`; its SHA-256 identifies it."""
    import hashlib
    import json

    index = {"model": vectors[0]["model"], "passages": [], "vectors": []}
    for batch, embedded in zip(batches, vectors):
        index["passages"] += batch["passages"]
        index["vectors"] += embedded["embeddings"]
    data = json.dumps(index).encode()
    with open(path, "wb") as f:
        f.write(data)
    return {"path": path, "passages": len(index["passages"]), "model": index["model"],
            "dimensions": len(index["vectors"][0]), "sha256": hashlib.sha256(data).hexdigest()}


@gz.workflow
def index(docs, path):
    """Split the documents into passages, embed them in parallel batches, save the index."""
    batches = passages(docs)
    vectors = gz.map(embed_batch, batches, name="embeddings")
    return save(batches, vectors, path)


# ---------------------------------------------------------------- ask

@gz.task
def search(path, question, query, k=4):
    """The k best passages - hybrid: by meaning (cosine of the embeddings) and by
    words (BM25), the two rankings combined by reciprocal rank fusion."""
    import hashlib
    import json
    import math
    import re

    data = open(path, "rb").read()
    index = json.loads(data)
    if index["model"] != query["model"]:
        raise ValueError(f"The index was built with {index['model']}, the question embedded with {query['model']}")
    passages = index["passages"]

    # by meaning: the vectors are normalised, so the dot product is the cosine
    q = query["embeddings"][0]
    semantic = [sum(a * b for a, b in zip(q, v)) for v in index["vectors"]]

    # by words: BM25 over word stems (approve, approval -> approv)
    def words(s):
        return [w[:6] for w in re.findall(r"[a-z0-9_]+", s.lower()) if len(w) > 2]
    terms = set(words(question))
    docs = [words(p["text"]) for p in passages]
    avg = sum(map(len, docs)) / len(docs)
    df = {t: sum(t in set(d) for d in docs) for t in terms}
    keyword = [sum(math.log(1 + (len(docs) - df[t] + 0.5) / (df[t] + 0.5))
                   * d.count(t) * 2.2 / (d.count(t) + 1.2 * (0.25 + 0.75 * len(d) / avg))
                   for t in terms if df[t]) for d in docs]

    # reciprocal rank fusion: 1 / (60 + rank) in each ranking, summed
    def ranks(scores):
        order = sorted(range(len(scores)), key=scores.__getitem__, reverse=True)
        return {i: r for r, i in enumerate(order, 1)}
    by_meaning, by_words = ranks(semantic), ranks(keyword)
    fused = [1 / (60 + by_meaning[i]) + 1 / (60 + by_words[i]) for i in range(len(passages))]
    best = sorted(range(len(passages)), key=fused.__getitem__, reverse=True)[:k]
    return {"passages": [dict(passages[i], score=round(fused[i] * 60 / 2, 3), meaning=by_meaning[i],
                              words=by_words[i]) for i in best],
            "index_sha256": hashlib.sha256(data).hexdigest(), "model": index["model"]}


@gz.task
def numbered(passages, quotes):
    """The evidence that answers the question, numbered for citing: [1] (source) quote."""
    found = [(p["source"], q["response"].strip()) for p, q in zip(passages, quotes)
             if q and q["response"].strip().upper().rstrip(".") != "NONE"]
    return {"text": "\n\n".join(f"[{i}] ({source})\n{quote}" for i, (source, quote) in enumerate(found, 1)),
            "sources": [source for source, _ in found]}


@gz.task
def result(answer, check, evidence, found):
    import json
    return {"answer": answer["response"].strip(), "sources": evidence["sources"],
            "index_sha256": found["index_sha256"], **json.loads(check["response"])}


@gz.workflow
def rag(question, path):
    """Embed the question, search the index, extract evidence in parallel, answer with citations, check."""
    query = gz.embed("search_query: " + question, EMBEDDING_MODEL, name="embed_question", retry=2)
    found = search(path, question, query)

    def evidence(passage):
        return ask(f"Question: {question}\n\nPassage ({passage['source']}):\n{passage['text']}\n\n"
                   "Quote the sentences of the passage that help answer the question, word for word. "
                   "If none do, answer NONE.", name="evidence")

    quotes = gz.map(evidence, found["passages"], join="all_done")
    cited = numbered(found["passages"], quotes)
    answer = ask(f"Question: {question}\n\nEvidence:\n{cited['text']}\n\nAnswer the question in at most four "
                 "sentences, using only the evidence. Cite it after each statement as [1], [2], ... If the "
                 "evidence does not answer the question, say so.", name="answer")
    check = ask(f"Evidence:\n{cited['text']}\n\nAnswer:\n{answer.response}\n\nIs every statement of the answer "
                "supported by the evidence it cites? List the statements that are not. Answer as JSON.",
                name="grounding", format=GROUNDING)
    return result(answer, check, cited, found)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Agentic RAG: index once, ask with citations and a grounding check")
    parser.add_argument("command", choices=["index", "ask"])
    parser.add_argument("question", nargs="?", default=QUESTION)
    parser.add_argument("--docs", default=DOCS, help="a folder of markdown files (default: Gleitzeit's docs)")
    parser.add_argument("--index", default=INDEX, help="the index file (default: docs-index.json next to this file)")
    parser.add_argument("--model", default=MODEL)
    args = parser.parse_args()
    MODEL = args.model
    path = os.path.abspath(args.index)

    if args.command == "index":
        run = index.run(os.path.abspath(args.docs), path, timeout=1800)
        print(run.status, run.workflow_id)
        if not run.ok:
            raise SystemExit(run.errors)
        r = run.result
        print(f"{r['passages']} passages, {r['dimensions']} dimensions ({r['model']}) -> {r['path']}\n"
              f"sha256 {r['sha256']}")
        raise SystemExit(0)

    if not os.path.exists(path):
        raise SystemExit(f"No index at {path} - build it first: python {os.path.basename(__file__)} index")
    run = rag.run(args.question, path, timeout=900)
    print(run.status, run.workflow_id)
    if not run.ok:
        raise SystemExit(run.errors)
    print("\nFound (rank by meaning / by words):",
          *[f"  {p['meaning']:>3} / {p['words']:<3}  {p['source']}" for p in run["search"]["passages"]], sep="\n")
    print(f"\nAnswer:\n  {run.result['answer']}")
    print("\nCited:", *[f"  [{i}] {s}" for i, s in enumerate(run.result["sources"], 1)], sep="\n")
    print(f"\nGrounded: {run.result['grounded']}"
          + "".join(f"\n  not supported: {s}" for s in run.result["unsupported"]))
    print(f"Index: sha256 {run.result['index_sha256'][:16]}...")
