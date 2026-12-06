# Design: search as a task

Status: **proposal** - for review, nothing built yet. Planned for 0.4.0.
Agent memory (0.5.0) builds on it: recall is a search, a memory store is a
search endpoint that can also be written to.

## Why

Gleitzeit orchestrates models (`ollama`, `openai`), programs (`shell`) and
services (`http`). Retrieval - the step that decides which evidence a model
sees - is today plain code in a Python task (examples/agentic/14_rag.py). That
works, but:

- every workflow writes its own search code, with its own result shape;
- what was found is recorded only as whatever the code returned - no common
  record of the query, the scores, the index version, the content seen;
- connection details and keys sit in the task code.

The goal is not a vector database. Gleitzeit **orchestrates** search: one task
type with named endpoints (like `openai`), one result shape, and a record that
says exactly which evidence a model was given - from which index, in which
version. Chunking, embedding documents and building indexes stay outside the
core (examples show how).

What makes it Gleitzeit's: the evidence is part of the run. A search task's
result is recorded like any other - query, documents, their content hashes,
scores, ranks, the index version. A replay reuses it: the model gets the same
evidence again, even if the knowledge base has changed since (replay from the
search task to search again).

## 1. The task

```yaml
- name: evidence
  type: search
  params:
    query: "${question}"
    endpoint: docs              # configured in gleitzeit.yaml; default: the configured default
    top_k: 5
    filters: {source: "features/"}    # optional - provider-specific, passed on
```

```python
evidence = gz.search(question, endpoint="docs", top_k=5)
answer = gz.ollama(f"Answer {question} from this evidence, cite [1], [2]:\n\n{evidence.context}",
                   "qwen3.5:4b", name="answer")
```

Methods: `search/query` (the default) and `search/info` (an endpoint's
provider, index version, size - for checks and the UI).

Parameters of `search/query`: `query` (text) or `vector` (a list of numbers,
e.g. from `gz.embed`) or both (hybrid); `endpoint`, `top_k` (default 5, at
most 100), `filters`, `mode` (`vector` | `keyword` | `hybrid` - where the
provider offers several), `max_chars` (per result, default 4000).

As an agent tool - no new mechanism, a function with a docstring:

```python
def knowledge_base(query):
    """Search the team's documentation."""
    return gz.search(query, endpoint="docs", name="kb")

gz.agent(decide, tools=[knowledge_base, calculator], question=...)
```

## 2. The result

The same shape for every provider:

```json
{
  "query": "How are failed tasks retried?",
  "endpoint": "docs",
  "provider": "file",
  "mode": "hybrid",
  "config": {"top_k": 4, "filters": null, "embedding": {"model": "nomic-embed-text", "dimensions": 768}},
  "index": {"version": "sha256:2d88e39f...", "size": 240},
  "results": [
    {"rank": 1, "id": "features/retries.md#what-is-retried", "score": 0.0325,
     "source": "features/retries.md - What is retried", "text": "...",
     "sha256": "9f2c...", "version": null, "metadata": {}}
  ],
  "context": "[1] (features/retries.md - What is retried)\n...\n\n[2] ...",
  "took_ms": 41
}
```

- `sha256`: of `text` as returned - what the model was given. Computed by the
  handler, whatever the provider supplies.
- `version`: the document's version where the provider has one (Qdrant: the
  point's version; OpenSearch: `_seq_no`); `index.version`: the whole
  index's, where there is one (a file: its hash).
- `context`: the results numbered for a prompt - `[1] (source) text` - so a
  prompt can cite them; the numbers are the ranks.
- Large results go to blobs like any large result (core/blobs.py).

## 3. Endpoints and providers

```yaml
handlers:
  search:
    config:
      default: docs
      endpoints:
        docs:                                 # a local index file
          provider: file
          path: ~/indexes/docs-index.json
          mode: hybrid                        # vector + keyword, fused by rank
          embedding: {via: ollama, model: nomic-embed-text, prefix: "search_query: "}
        knowledge:                            # a shared, changing store
          provider: qdrant
          base_url: http://qdrant:6333
          collection: papers
          api_key_env: QDRANT_API_KEY
          text_field: text                    # payload fields
          source_field: title
          embedding: {via: openai, endpoint: vllm, model: bge-m3}
        both:
          provider: hybrid                    # several endpoints, fused by rank
          endpoints: [docs, knowledge]
```

Keys come from the worker's environment or a file - never from a task (as
for `openai`).

**The query's embedding is part of the search task** (`embedding:` of the
endpoint): one task, and the model is recorded in the result. An index built
with another model is refused (the file and the endpoint name their model).
A task can pass a `vector` instead (from its own `gz.embed` task).

| Provider | What | Index version | Dependencies |
|---|---|---|---|
| `file` | a local index file (format below): vector (cosine), keyword (BM25), hybrid | the file's SHA-256 | none; **usearch** optional (`gleitzeit[usearch]`) for large indexes |
| `qdrant` | a Qdrant collection (REST) - vector search, filters | per point (`version`) | none (HTTP) |
| `opensearch` | an OpenSearch / Elasticsearch index (REST) - BM25, k-NN, both | per document (`_seq_no`) | none (HTTP) |
| `http` | any REST search service: request template, response mapping | if the service says | none |
| `hybrid` | several endpoints, fused by reciprocal rank (1/(60 + rank), summed) | each endpoint's | - |
| later: `searxng` (web), `pgvector` (extra: a Postgres driver) | | | |

**Why Qdrant and usearch both.** usearch is a library: an index inside the
process that loads it - fast, no server, and a fixed file is perfectly
versioned (its hash). It is the engine behind `file` for large indexes
(plain Python below a few thousand passages - it measures in milliseconds).
Qdrant is a server: every worker on every machine can query it, it changes
while others search, it filters. A shared, growing knowledge base needs the
server; a fixed corpus is best as a file.

**The `file` format** (what 14_rag.py writes today, made explicit):
`{"format": "gleitzeit-index/1", "model": ..., "dimensions": ...,
"passages": [{"id", "source", "text", "metadata"}], "vectors": [[...]]}`; with
usearch, the vectors in a `.usearch` file next to it (its hash part of the
version). A small writer (`gleitzeit.search.write_index(path, passages,
vectors, model)`) - no chunking, no embedding in the core.

**`http` request templates** use `{query}`, `{top_k}`, `{vector}` - not
`${...}`, which is Gleitzeit's - and values are put in as JSON, never pasted
into text.

## 4. Audit and replay

Lessons from examples/agentic/14_rag.py (and a review of it):

- **Two different checks.** A *quote check* - is each quoted piece of
  evidence in its passage? - is certain and needs no model; a *grounding
  check* by a model catches unsupported statements, not every misreading.
  Keep them apart. The quote check belongs with search: results carry
  `text` and `sha256`, so a checking step can give each quote its passage id,
  hash and character offsets. A helper for it (`gz.check_quotes`) is a
  candidate for 0.4.0.
- **Lineage of an index.** An index records the run that built it, the
  embedding model and its digest (since 0.3.3 reported by the embedding task
  itself, from the Ollama it used - `model_digest`), and a hash per passage - so an answer
  leads to the exact text, the index, the run that built it and the model.
  The `file` format takes `built_by_run` and `model_digest`.
- **Shared index storage.** A local file needs the workers on one machine.
  The `file` provider should also read an index from S3 - content-addressed
  and immutable, like the archive - so workers on several machines share it,
  and the object's address is its version.

- The search task's record holds query, endpoint, provider, configuration,
  embedding model, index version, and per result id, source, score, rank,
  content hash, version - and the text the model was given.
- **Replay reuses the evidence.** A replay reuses completed tasks, so the
  model gets the same evidence, also if the store changed since. To search
  again: replay from the search task (`from_task`). This is the point for
  scientific and clinical work: "which evidence did the system use" has an
  exact answer, and the run can be re-done with that evidence.
- **Changed since?** `search/info` gives an endpoint's current index version;
  a check task (or the UI) can compare it with the recorded one.
- Diff between two runs' searches (which documents came and went) - with the
  run diff (control-flow.md: not built).

## 5. Errors

- Provider errors carry their HTTP status: 429 and 5xx are retried, other
  4xx fail at once (the retry rules, features/retries.md); a circuit breaker
  per endpoint, as for `openai`.
- Unknown endpoint, no endpoint configured, an index built with another
  embedding model, `top_k` out of range: the task fails at once
  (`TASK_PARAMETER_ERROR`), with what is configured.
- No results is a result (`results: []`), not an error - a workflow decides
  (`gz.when`: corrective RAG).

## 6. Examples (all local)

- **14_rag.py** on `gz.search` - the index workflow writes the `file` format;
  ask is `gz.search` + evidence + answer + grounding.
- **Corrective RAG** - grounding fails or nothing found: rewrite the query,
  search again (`gz.when` / `gz.loop`).
- **Agentic RAG** - `gz.agent` with search as a tool: the model decides what
  to look up, round by round.
- Multi-query and hybrid across endpoints are shown in the docs
  (`gz.map` + the `hybrid` provider).

## 7. Testing

- Unit: each provider against a mocked service (request built, response
  mapped, errors and statuses), the result shape, rank fusion, the index
  file's checks (model, format).
- End to end, no Docker: the `file` provider, with and without usearch.
- End to end with Docker (opt-in markers): Qdrant (small) and OpenSearch
  (about 1 GB of memory - its own run, not next to Ollama on a 16 GB machine).
- Replay: a search reused with the store changed in between.

## Order

1. Handler, result shape, `file` provider (Python; usearch optional), `hybrid`,
   `gz.search`, docs, tests - no new services needed.
2. 14_rag.py on it; corrective and agentic RAG examples.
3. `qdrant` (+ Docker tests).
4. `opensearch` (+ Docker tests); `http`.
5. Later: `searxng`, `pgvector`, reranking (a model call over the results -
   first as a pattern; `gz.rerank` once a real reranking model is in use).
6. The `file` provider reading from S3 (content-addressed), with or after 3.

## Open questions - with suggested answers

1. **Embed the query inside the search task, or always as its own `gz.embed`
   task?** Inside (one task; the model recorded with the results); `vector=`
   for those who embed themselves.
2. **`write_index` in the core?** Yes, only the file format - no chunking, no
   embedding. Without it, everyone reinvents the format the `file` provider
   reads.
3. **The full text of results in the record?** Yes - it is the evidence. Cut
   at `max_chars`; large results go to blobs.
4. **Search an index while it is being rewritten?** A file is replaced
   atomically (written next to it, renamed); a search reads one version.
5. **Name:** `search` (task type and `gz.search`) - not `retrieve`.
6. **Writable stores** (for memory, 0.5.0): `search/upsert` on `file` and
   `qdrant` - designed for now, built with memory.
