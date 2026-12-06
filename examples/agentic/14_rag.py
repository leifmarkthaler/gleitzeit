#!/usr/bin/env python3
"""
Auditable hybrid RAG: answer questions from documents - with embeddings,
citations that are checked against the sources, and a check that the answer
is grounded in them.

    python examples/agentic/14_rag.py index                      # once: build the index
    python examples/agentic/14_rag.py ask                        # an example question
    python examples/agentic/14_rag.py ask "How are failed tasks retried?"
    python examples/agentic/14_rag.py index --docs path/to/markdown --index my-index.json

Two workflows - index once, ask many times:

index  1. passages - the markdown files, one passage per section (a long
                     section split at paragraphs, never cut off), each with
                     an id and its SHA-256;
       2. embed    - in batches, in parallel (`gz.embed`, one Ollama call per
                     batch, a failed batch is retried on its own);
       3. save     - the index file, with the run that built it, the
                     embedding model and its digest; the run records the
                     file's SHA-256.

ask    1. embed the question;
       2. search   - hybrid: by meaning (cosine of the embeddings) and by
                     words (BM25), the rankings fused; a passage without a
                     word of the question gets no keyword rank;
       3. evidence - per passage, in parallel, the model quotes what answers
                     the question (or NONE);
       4. check    - every quote is looked up in its passage (plain Python,
                     no model): only quotes found there, with their position,
                     become evidence; invented ones are listed;
       5. answer   - from the checked evidence only, citing it as [1], [2], ...;
       6. grounding - a model's check, as JSON: is every statement supported
                     by the cited evidence? Which are not?

Every step is a task of a run, so an answer can be traced back afterwards:
to the quotes it cites, their place in the passages, the index those came
from (its hash), and from the index to the run that built it and the exact
embedding model. The two checks are different: the quote check is certain
(a quote is in the passage or not); the grounding check is itself a model -
it catches statements without support, not every misreading (in a test, a
small model turned "these exceptions fail at once" into "these are retried"
and the check passed it) - a person can follow the citations in the history.
The answer is reported with both checks; acting on them (revise, reject) is
corrective RAG - see docs/design/search.md.

"Agentic" in the narrow sense - the model decides when and what to search -
is gz.agent with search as a tool; here the steps are fixed.

Why hybrid: on questions about these docs, embeddings found the right
passage when the question used other words than the docs ("API keys" ->
"Endpoints and keys"), keyword search when it used the same ones ("approves"
-> signals); together they found both.

The search compares the question with every passage - fine for thousands of
passages. For millions, replace `search` alone with a vector index (usearch,
FAISS, a vector database) and a search engine for the words. The index is a
local file: the workers that read it must be on this machine (shared
storage, e.g. S3, is planned with search as a task - docs/design/search.md).

Needs: Gleitzeit running (`gleitzeit serve`, on this machine - its workers
read the docs and write the index) and Ollama with a chat and an embedding
model: `ollama pull qwen3.5:4b` and `ollama pull nomic-embed-text`.
"""

import argparse
import os

import gleitzeit as gz

MODEL = "qwen3.5:4b"
EMBEDDING_MODEL = "nomic-embed-text"     # wants "search_document: " / "search_query: " in front of texts
OLLAMA = "http://localhost:11434"        # for the embedding model's digest (the index records it)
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
def passages(docs, batch_size=32, max_chars=2000):
    """The markdown files under `docs`, one passage per section - a longer section
    split at paragraphs into parts - each with an id and its SHA-256; in batches."""
    import glob
    import hashlib
    import os
    import re

    def parts(section):
        """The section in pieces of at most max_chars, split at blank lines (a longer
        paragraph stays whole - nothing is cut off)."""
        out, current = [], ""
        for paragraph in re.split(r"\n\s*\n", section):
            if current and len(current) + len(paragraph) + 2 > max_chars:
                out.append(current)
                current = paragraph
            else:
                current = f"{current}\n\n{paragraph}" if current else paragraph
        return out + [current] if current else out

    found = []
    for path in sorted(glob.glob(os.path.join(docs, "**", "*.md"), recursive=True)):
        if "/archive/" in path or "/design/" in path:
            continue
        name = os.path.relpath(path, docs)
        for section in re.split(r"\n(?=## )", open(path, encoding="utf-8").read()):
            section = section.strip()
            if len(section.split()) < 20:
                continue
            heading = section.splitlines()[0].lstrip("# ").strip()
            pieces = parts(section)
            for n, text in enumerate(pieces, 1):
                found.append({"id": f"{name}#{heading}" + (f" ({n}/{len(pieces)})" if len(pieces) > 1 else ""),
                              "source": f"{name} - {heading}", "text": text,
                              "sha256": hashlib.sha256(text.encode()).hexdigest()})
    return [{"passages": found[i:i + batch_size],
             "texts": ["search_document: " + p["text"] for p in found[i:i + batch_size]]}
            for i in range(0, len(found), batch_size)]


def embed_batch(batch):
    return gz.embed(batch["texts"], EMBEDDING_MODEL, name="embed", timeout=300, retry=2)


@gz.task
def save(batches, vectors, path, run, ollama):
    """Write the index - passages, vectors, the run that built it, the embedding
    model and its digest - to `path`; the file's SHA-256 identifies it."""
    import hashlib
    import json
    import os
    import urllib.request

    model = vectors[0]["model"]
    try:                                      # the exact model version, where Ollama says
        tags = json.load(urllib.request.urlopen(f"{ollama}/api/tags", timeout=10))["models"]
        digest = next((m["digest"] for m in tags if m["name"] in (model, model + ":latest")), None)
    except OSError:
        digest = None
    index = {"format": "gleitzeit-index/1", "built_by_run": run, "model": model, "model_digest": digest,
             "passages": [], "vectors": []}
    for batch, embedded in zip(batches, vectors):
        if len(embedded["embeddings"]) != len(batch["passages"]):
            raise ValueError(f"{len(embedded['embeddings'])} vectors for {len(batch['passages'])} passages")
        index["passages"] += batch["passages"]
        index["vectors"] += embedded["embeddings"]
    if not index["passages"]:
        raise ValueError("No passages found - is the docs folder right?")
    index["dimensions"] = len(index["vectors"][0])
    data = json.dumps(index).encode()
    with open(path + ".tmp", "wb") as f:      # replaced in one step: a search reads one version
        f.write(data)
    os.replace(path + ".tmp", path)
    return {"path": path, "passages": len(index["passages"]), "model": model, "model_digest": digest,
            "dimensions": index["dimensions"], "sha256": hashlib.sha256(data).hexdigest()}


@gz.workflow
def index(docs, path):
    """Split the documents into passages, embed them in parallel batches, save the index."""
    batches = passages(docs)
    vectors = gz.map(embed_batch, batches, name="embeddings")
    return save(batches, vectors, path, "${workflow.id}", OLLAMA)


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
    passages, vectors = index["passages"], index["vectors"]
    if index["model"] != query["model"]:
        raise ValueError(f"The index was built with {index['model']}, the question embedded with {query['model']}")
    if not passages or len(vectors) != len(passages):
        raise ValueError(f"A broken index: {len(passages)} passages, {len(vectors)} vectors")
    q = query["embeddings"][0]
    if any(len(v) != len(q) for v in vectors):
        raise ValueError(f"The question's vector has {len(q)} dimensions, the index's do not all match")

    # by meaning: the vectors are normalised, so the dot product is the cosine
    semantic = [sum(a * b for a, b in zip(q, v)) for v in vectors]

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

    # reciprocal rank fusion: 1 / (60 + rank) in each ranking, summed. A passage
    # without a word of the question has no keyword rank (it used to get one, in
    # file order - a small unearned boost for the first files)
    def ranks(scores, matched_only=False):
        ranked = [i for i in range(len(scores)) if scores[i] > 0 or not matched_only]
        return {i: r for r, i in enumerate(sorted(ranked, key=scores.__getitem__, reverse=True), 1)}
    by_meaning, by_words = ranks(semantic), ranks(keyword, matched_only=True)
    fused = [1 / (60 + by_meaning[i]) + (1 / (60 + by_words[i]) if i in by_words else 0)
             for i in range(len(passages))]
    best = sorted(range(len(passages)), key=fused.__getitem__, reverse=True)[:k]
    return {"passages": [dict(passages[i], score=round(fused[i], 4), meaning=by_meaning[i],
                              words=by_words.get(i)) for i in best],
            "index_sha256": hashlib.sha256(data).hexdigest(), "built_by_run": index.get("built_by_run"),
            "model": index["model"], "model_digest": index.get("model_digest")}


@gz.task
def checked(passages, quotes):
    """The evidence, checked without a model: each quote must occur in its passage
    (whitespace, case and quotation marks aside). Found quotes become the numbered
    evidence, with their position in the passage; invented ones and failed
    evidence tasks are listed."""
    import re

    evidence, invented, failed = [], [], []
    for passage, quote in zip(passages, quotes):
        if not quote:                                   # the evidence task failed (join: all_done)
            failed.append(passage["source"])
            continue
        text = quote["response"].strip()
        if text.upper().strip(" .*") == "NONE":
            continue
        # both sides compared without formatting marks and with whitespace collapsed;
        # `where` maps a position in the compared text back to the passage
        MARKS = set("`*\"“”")
        chars, where = [], []
        for i, ch in enumerate(passage["text"]):
            if ch in MARKS:
                continue
            if ch.isspace():
                if chars and chars[-1] == " ":
                    continue
                ch = " "
            chars.append(ch.lower())
            where.append(i)
        clean = "".join(chars)
        original = passage["text"]

        def locate(piece):
            """(start, end) of the piece in the passage - or None."""
            needle = " ".join("".join(ch for ch in piece if ch not in MARKS).lower().split())
            at = clean.find(needle) if needle else -1
            if at < 0:
                return None
            start, end = where[at], where[at + len(needle) - 1] + 1
            while start > 0 and original[start - 1] in MARKS:        # `code`, **bold** - whole
                start -= 1
            while end < len(original) and original[end] in MARKS:
                end += 1
            return start, end

        def keep(found):
            start, end = found
            evidence.append({"source": passage["source"], "passage": passage["id"],
                             "passage_sha256": passage["sha256"], "start": start, "end": end,
                             "quote": passage["text"][start:end]})

        def check(piece):
            """A piece of the quote; "..." in it is a gap - each part must be found."""
            for part in re.split(r"\s*(?:\.\.\.|…)\s*", piece):
                part = part.strip().strip("\"“”'-*•` ").strip()
                if len(part.split()) < 3:
                    continue                            # too short to tell (a heading, "Yes.")
                found = locate(part)
                if found:
                    keep(found)
                else:
                    invented.append({"source": passage["source"], "quote": part})

        # a block of the quote as a whole (a quote may wrap over lines as the passage
        # does); if it is not in the passage, sentence by sentence and line by line
        for block in re.split(r"\n\s*\n", text):
            block = block.strip().strip("\"“”'-*• ").strip()
            found = locate(block) if len(block.split()) >= 3 else None
            if found:
                keep(found)
                continue
            for piece in re.split(r"\n+|(?<=[.!?])[\"”']?\s+(?=[\"“']?[A-Z`])", block):
                check(piece)
    return {"text": "\n\n".join(f"[{i}] ({e['source']})\n{e['quote']}" for i, e in enumerate(evidence, 1)),
            "evidence": evidence, "invented": invented, "failed": failed}


@gz.task
def result(answer, check, evidence, found):
    import json
    return {"answer": answer["response"].strip(), "evidence": evidence["evidence"],
            "invented": evidence["invented"], "failed": evidence["failed"],
            "index_sha256": found["index_sha256"], "built_by_run": found["built_by_run"],
            "model_digest": found["model_digest"], **json.loads(check["response"])}


@gz.workflow
def rag(question, path):
    """Embed the question, search the index, quote evidence in parallel, check the quotes,
    answer with citations, check the grounding."""
    query = gz.embed("search_query: " + question, EMBEDDING_MODEL, name="embed_question", retry=2)
    found = search(path, question, query)

    def evidence(passage):
        return ask(f"Question: {question}\n\nPassage ({passage['source']}):\n{passage['text']}\n\n"
                   "Quote the sentences of the passage that help answer the question, word for word, "
                   "one per line. If none do, answer NONE.", name="evidence")

    quotes = gz.map(evidence, found["passages"], join="all_done")
    cited = checked(found["passages"], quotes)
    answer = ask(f"Question: {question}\n\nEvidence:\n{cited['text']}\n\nAnswer the question in at most four "
                 "sentences, using only the evidence. Cite it after each statement as [1], [2], ... If the "
                 "evidence does not answer the question, say so.", name="answer")
    check = ask(f"Evidence:\n{cited['text']}\n\nAnswer:\n{answer.response}\n\nIs every statement of the answer "
                "supported by the evidence it cites? List the statements that are not. Answer as JSON.",
                name="grounding", format=GROUNDING)
    return result(answer, check, cited, found)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Auditable hybrid RAG: index once, ask with checked citations")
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
        print(f"{r['passages']} passages, {r['dimensions']} dimensions ({r['model']}, "
              f"digest {(r['model_digest'] or 'unknown')[:12]}) -> {r['path']}\nsha256 {r['sha256']}")
        raise SystemExit(0)

    if not os.path.exists(path):
        raise SystemExit(f"No index at {path} - build it first: python {os.path.basename(__file__)} index")
    run = rag.run(args.question, path, timeout=900)
    print(run.status, run.workflow_id)
    if not run.ok:
        raise SystemExit(run.errors)
    r = run.result
    print("\nFound (rank by meaning / by words, - = no word of the question):",
          *[f"  {p['meaning']:>3} / {p['words'] or '-':<3}  {p['source']}" for p in run["search"]["passages"]],
          sep="\n")
    print(f"\nAnswer:\n  {r['answer']}")
    print("\nEvidence (each quote found in its passage):",
          *[f"  [{i}] {e['source']}, characters {e['start']}-{e['end']}" for i, e in enumerate(r["evidence"], 1)],
          sep="\n")
    for q in r["invented"]:
        print(f"  not in the passage, left out: {q['source']}: {q['quote'][:100]}")
    for source in r["failed"]:
        print(f"  evidence task failed: {source}")
    print(f"\nGrounded (a model's check): {r['grounded']}"
          + "".join(f"\n  not supported: {s}" for s in r["unsupported"]))
    print(f"Index: sha256 {r['index_sha256'][:16]}..., built by {r['built_by_run']}, "
          f"model digest {(r['model_digest'] or 'unknown')[:12]}")
