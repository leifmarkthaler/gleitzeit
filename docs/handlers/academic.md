# Scholarly sources and academic search

Four sources as task types - `openalex`, `arxiv`, `crossref` and
[`pubmed`](pubmed.md) - and `academic`, which searches them together and
checks publications. Every search and every lookup is a step of the run, with
its query and its answer.

```yaml
name: discover
tasks:
  - name: found
    type: academic                       # academic/search is the default method
    params:
      query: "provenance of LLM agent workflows"
      sources: [openalex, pubmed, arxiv, crossref]       # the default: all four
      limit: 10                          # per source

  - name: checked
    type: academic
    method: academic/lookup
    depends_on: [found]
    params:
      doi: "${found.candidates.0.doi}"
      title: "${found.candidates.0.title}"
```

## One record format

Every source returns a publication as the same record:

`{title, year, venue, authors, doi, pmid, pmcid, arxiv, abstract, cited_by, url, source}`

(arXiv adds `published_doi` and `categories`, Crossref `type`, OpenAlex
`open_access`). DOIs are plain and lower-case (`10.1145/3731599.3767582`);
an arXiv preprint's DOI is `10.48550/arxiv.<id>`. A search returns
`{query, total, results: [...]}` - `total` the number of hits in the source,
`results` the first `limit` of them. Abstracts in search results are cut at
`abstract_chars` (400; `full` for all of it); a lookup gives the whole abstract.

## Methods

| Method | Parameters | Result |
|---|---|---|
| `openalex/search` (default) | `query`; `limit` (10, at most 200), `min_year`, `max_year`, `open_access`, `abstract_chars` | `{query, total, results}` |
| `openalex/work` | one of `doi`, `pmcid`, `arxiv`, `id`; `missing` (`fail` / `none`) | a record with the full abstract |
| `arxiv/search` (default) | `query`; `limit` (10, at most 100), `sort` (`relevance`, `lastUpdatedDate`, `submittedDate`), `abstract_chars` | `{query, total, results}` - plain words: every one of them; arXiv's own syntax (`ti:`, `au:`, `AND`) as written |
| `arxiv/paper` | `id` (`2508.02866`, `arXiv:2508.02866v2`, ...); `missing` | a record |
| `arxiv/pdf` | `id`; `save_as` (`<id>.pdf`) | `{arxiv, file, size}` - the PDF kept as a [file of the run](../features/files.md) |
| `crossref/search` (default) | `query`; `limit` (10, at most 100), `min_year`, `max_year`, `abstract_chars` | `{query, total, results}` |
| `crossref/work` | `doi`; `missing` | a record |
| `academic/search` (default) | `query`; `sources` (all four), `limit` per source (10), `open_access`, `min_year`, `max_year`, `abstract_chars` | `{query, sources, returned, distinct, candidates}` |
| `academic/lookup` | one of `doi`, `pmcid`, `arxiv` - or only `title`; `title` (the title it should have) | `{found, verified, reason, title_similarity, record, probably_published_as}` |

All take `timeout` - seconds per request, default 60 (`arxiv/pdf` 120). A
work that is not there fails `openalex/work`, `arxiv/paper` and
`crossref/work` (`missing: none` - the result is `null` instead);
`academic/lookup` does not fail - it reports `{found: false, verified: false,
reason: "not found in OpenAlex", record: null}`.

### academic/search

One query to each source in `sources`, in parallel; the results merged:
every publication once - by DOI, else by title (a preprint and its published
version too). Each candidate is a record plus `found_by` (the sources that had
it) and `versions` (all its DOIs; the published one is `doi`).
`sources` says per source `{total, returned}` - or `{error}`: a source that
fails is recorded and the others count; only when every source fails does the
task fail.

### academic/lookup

One publication in OpenAlex - by `doi`, `pmcid` or `arxiv`, else by `title`
- checked:

- **verified** when OpenAlex has the DOI it was looked up by - and a title
  given with it fits (similarity at least 0.5): the DOI right but the title
  another publication's is `DOI matches, but the title differs`, not verified
  (a model put a DOI to the wrong title);
- a **different DOI** is `DOI mismatch` - another publication, never verified
  by its title;
- looked up by **title only**: verified when the titles are alike (at least
  0.8);
- an **arXiv preprint** OpenAlex lists under another DOI with the same title is
  found (`preprint found`), that DOI is `probably_published_as` - a matching
  title is no proof of it.

Title similarity is Jaccard - the words both share over all words of both
(symmetric: a short title does not match a long one) - also of the main
titles before a colon, as reference lists often leave a subtitle out.
OpenAlex's answer is kept as a file of the run (`openalex.json`).

## Rate limits and the polite pool

Each source's limit holds across **all workers** (in Redis): OpenAlex 8
requests per second, Crossref 5, arXiv one request every three seconds (as
arXiv asks), PubMed 3 (10 with an API key - [pubmed](pubmed.md)).
`academic` uses the same limits.

OpenAlex and Crossref serve requests with a contact address faster ("polite
pool"). Gleitzeit sends none unless you configure one:

```yaml
handlers:
  openalex:
    config:
      email: you@example.org       # optional
  crossref:
    config:
      email: you@example.org
  academic:
    config:
      email: you@example.org       # for OpenAlex and Crossref in academic/search
      pubmed: {api_key_file: ~/.gleitzeit/ncbi_api_key}
```

## Errors and retries

A source busy (429) or failing (5xx), a timeout, no network, an arXiv answer
that is no PDF - retried with the task's `retry`. A query or id the source
refuses (4xx), a work that is not there - fail at once
(`[TASK_PARAMETER_ERROR]`).

## In Python

```python
import gleitzeit as gz

@gz.workflow
def discover(question):
    found = gz.academic.search(question, sources=["openalex", "arxiv"], limit=5)
    gz.arxiv.pdf("2509.13978", name="pdf")                 # kept as a file of the run
    return gz.academic.lookup(doi=found.candidates[0].doi, title=found.candidates[0].title, name="check")

run = discover.run("provenance of LLM agent workflows")
print(run.result["verified"], run.result["reason"])
```

`gz.openalex.search` / `.work`, `gz.arxiv.search` / `.paper` / `.pdf`,
`gz.crossref.search` / `.work`, `gz.academic.search` / `.lookup` - the
parameters by name (a search's query, a paper's id or a work's DOI also as
the first argument), with `name=`, `timeout=`, `retry=` and the join options
of every task. As tools of an agent (`gz.agent`): a function with a docstring
that adds such a task - [the literature search](../../examples/literature_search.py).
