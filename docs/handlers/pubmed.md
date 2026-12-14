# PubMed handler (`type: pubmed`)

PubMed and PubMed Central through NCBI's
[E-utilities](https://www.ncbi.nlm.nih.gov/books/NBK25501/): searches,
summaries, abstracts, and open-access full texts as
[files of the run](../features/files.md).

```yaml
name: papers
tasks:
  - name: search
    type: pubmed                         # pubmed/search is the default method
    params:
      query: "instrumented spinal surgery revision"
      open_access: true                  # only the PMC open-access subset
      limit: 20

  - name: text
    type: pubmed
    method: pubmed/fulltext
    depends_on: [search]
    params:
      pmcid: "${search.records.0.pmcid}"  # kept as paper.xml and paper.json
```

## Methods and parameters

| Method | Required | Optional | Result |
|---|---|---|---|
| `pubmed/search` (default) | `query` | `open_access`, `limit` (20, at most 10000), `sort` (`relevance`, `pub_date`, ...), `min_date` / `max_date` (`2020`, `2020/06/01`) with `date_type` (`pdat`), `with_pmcid` (true) | `{query, term, count, returned, query_translation, records: [{pmid, pmcid, doi}]}` |
| `pubmed/summary` | `pmids` | - | `[{pmid, title, journal, year, authors, doi, pmcid}]` |
| `pubmed/abstract` | `pmids` | - | `[{pmid, title, journal, year, abstract}]` - also for papers that are not open access |
| `pubmed/fulltext` | `pmcid` | - | `{pmcid, pmid, doi, title, journal, year, license, url, words, sections, figures, tables, references, files}` |

All take `timeout` - seconds per request, default `handlers.pubmed.config.timeout`
(60). The task's own `timeout` is for the whole task.

- `query` is PubMed's own syntax - fields and filters as on the website
  (`spine[ti] AND 2020:2025[dp]`). `count` is the number of hits,
  `returned` how many came back (`limit`); `query_translation` how PubMed
  read the query.
- `open_access: true` adds `pubmed pmc open access[filter]`: papers whose full
  text may be downloaded and machine-read - each under its own license
  (`license` in the full text's result).
- `records` have the PMC id (`pmcid`, looked up in batches of 200) - `null`
  for a paper not in PMC; `with_pmcid: false` skips the lookup.
- `pmids`: a list of PubMed ids, or one id, or ids separated by commas.
- `pubmed/fulltext` keeps the full text as two files of the run: `paper.xml`
  (the JATS XML as PMC sent it) and `paper.json` - `{pmcid, pmid, doi, title,
  journal, year, license, keywords, abstract, sections: [{heading, text}],
  text, references, figures, tables, url}`. Tasks after it read them with
  `files: ["text/paper.json"]`. A paper outside the open-access subset fails
  (not retried) - PMC gives only open-access papers for download.

## API key and rate limit

NCBI allows 3 requests per second without an API key, 10 with one. The
handler keeps below that across **all workers** (the limit is held in Redis)
- a map over 500 papers does not get the machine blocked.

The key is optional ([get one](https://account.ncbi.nlm.nih.gov/settings/),
free). The worker reads it from, in this order:

1. the environment variable `NCBI_API_KEY`
2. the file `api_key_file` in the handler's configuration (default
   `~/.gleitzeit/ncbi_api_key`)
3. `api_key` in the configuration

```bash
umask 077; read -s KEY && printf '%s' "$KEY" > ~/.gleitzeit/ncbi_api_key; unset KEY
```

It is never part of a task, so it is not in the run's record; an error that
repeats NCBI's answer shows it as `***`.

```yaml
handlers:
  pubmed:
    config:
      timeout: 60
      tool: gleitzeit                    # identifies the requests (NCBI's policy)
      email: you@example.org             # optional - NCBI may contact you about problems
      api_key_file: ~/.gleitzeit/ncbi_api_key
```

## Errors and retries

- NCBI busy (429) or failing (5xx), a timeout, no network - retried with the
  task's `retry`.
- NCBI's own trouble answered as **400** (since 0.5.9): a 400 whose body shows
  a failure of NCBI's backend - "External viewer error", "Empty Response", or
  an empty body - is not a bad request. The handler tries the request again,
  up to 3 attempts with backoff (2 s, then 4 s), each waiting its turn in the
  shared rate limit; if all fail it is a provider error
  (`[PROVIDER_ERROR] NCBI (status 502): a failure of NCBI's own, answered as
  400, 3 attempts: ...`), which the task's `retry` retries. The rule decides
  by the body, not the status alone.
- A query or id NCBI refuses (any other 4xx), `pmids` that are not ids, a
  paper outside the open-access subset - fail at once
  (`[TASK_PARAMETER_ERROR]`), retrying would not change it.

OpenAlex and Crossref (`academic`, `openalex`, `crossref`) keep their rule: a
4xx is a parameter error. No transient 400 is known from them; the PubMed
source of `academic/search` goes through this handler and gets the rule above.

## In Python

```python
import gleitzeit as gz

@gz.task
def words(text):
    import json
    with open(input_files[0], encoding="utf-8") as f:
        return len(json.load(f)["text"].split())

def one(record):
    paper = gz.pubmed.fulltext(record.pmcid, name="text")
    return words(paper, files=[paper["paper.json"]], name="words")

@gz.workflow
def papers(query):
    found = gz.pubmed.search(query, open_access=True, limit=5)
    return gz.map(one, found.records, join="all_done")

print(papers.run("instrumented spinal surgery revision").result)
```

`gz.pubmed.search(query, open_access=, limit=, sort=, min_date=, max_date=)`,
`gz.pubmed.fulltext(pmcid)`, `gz.pubmed.summary(pmids)`,
`gz.pubmed.abstract(pmids)` - each with `name=`, `timeout=`, `retry=` and
the join options of every task.
