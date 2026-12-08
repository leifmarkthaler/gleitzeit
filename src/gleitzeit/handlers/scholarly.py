"""
Scholarly sources as steps - OpenAlex (type: openalex), arXiv (type: arxiv),
Crossref (type: crossref); PubMed has its own handler (handlers/pubmed.py),
and `type: academic` (handlers/academic.py) searches them together.

    - name: found
      type: openalex                     # openalex/search is the default method
      params: {query: "workflow provenance", limit: 20}

Every search and lookup returns the same record per publication:
{title, year, venue, authors, doi, pmid, pmcid, arxiv, abstract, cited_by,
url, source}; searches also the source's total number of hits:
{total, results: [...]}.

Each source's rate limit holds across all workers (in Redis): OpenAlex 8
requests/s, Crossref 5/s, arXiv one request every 3 s (as arXiv asks). An
optional `email` in a handler's config puts OpenAlex and Crossref requests in
their "polite pool" - nothing is sent unless it is configured.
"""

import asyncio
import contextvars
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

import aiohttp

from .base import BaseHandler
from .registry import HandlerRegistry
from ..core import files as run_files
from ..core.models import Task, TaskResult, TaskStatus

# A task's own `timeout` (seconds) - per asyncio task, so the clients a worker shares
# between its tasks keep their configured timeout (it used to be set on the client
# and stayed for every later task of the worker).
TASK_TIMEOUT: contextvars.ContextVar = contextvars.ContextVar("gleitzeit_source_timeout", default=None)

logger = logging.getLogger(__name__)

from ..core.user_agent import default_user_agent

USER_AGENT = default_user_agent()
OPENALEX = "https://api.openalex.org"
CROSSREF = "https://api.crossref.org"
ARXIV = "https://export.arxiv.org/api/query"
RATES = {"openalex": 8.0, "crossref": 5.0, "arxiv": 1 / 3.0}
ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom",
        "os": "http://a9.com/-/spec/opensearch/1.1/"}


class SourceError(Exception):
    """A source's answer that is a failure; the code in brackets decides
    whether the task is retried (core/stateless_retry_service.py)."""

    def __init__(self, code: str, message: str):
        super().__init__(f"[{code}] {message}")
        self.code = code


# ---------------------------------------------------------------- shared by the sources

class SourceClient:
    """HTTP for one scholarly source - its rate limit across all workers, its
    errors mapped to retried or not. Used by the source handlers and by
    `type: academic`."""

    _limiters: Dict[str, Dict[str, Any]] = {}

    def __init__(self, name: str, config: Optional[Dict[str, Any]] = None, redis=None):
        self.name = name
        self.config = config or {}
        self.redis = redis
        self.timeout = self.config.get("timeout", 60)

    async def wait_turn(self) -> None:
        rate = float(self.config.get("rate_limit") or RATES[self.name])
        if self.redis is not None:
            from .http import RATE_LIMIT_PREFIX, _RESERVE_START_LUA
            try:
                wait_us = await self.redis.eval(_RESERVE_START_LUA, 1, RATE_LIMIT_PREFIX + self.name,
                                                int(1_000_000 / rate))
                if wait_us > 0:
                    await asyncio.sleep(wait_us / 1_000_000)
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"Shared {self.name} rate limit unavailable ({e}) - limiting per process")
        limiter = self._limiters.setdefault(self.name, {"lock": asyncio.Lock(), "next": 0.0})
        loop = asyncio.get_running_loop()
        async with limiter["lock"]:
            now = loop.time()
            start = max(now, limiter["next"])
            limiter["next"] = start + 1.0 / rate
        if start > now:
            await asyncio.sleep(start - now)

    async def get(self, url: str, params: Optional[Dict[str, Any]] = None, as_json: bool = True,
                  timeout: Optional[float] = None, binary: bool = False, missing_ok: bool = False):
        """One request. `missing_ok`: a 404 is None (a lookup that found nothing), not an error."""
        params = dict(params or {})
        if self.config.get("email") and self.name in ("openalex", "crossref"):
            params["mailto"] = self.config["email"]
        timeout = timeout or TASK_TIMEOUT.get() or self.timeout
        await self.wait_turn()
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.get(url, params=params, headers={"User-Agent": USER_AGENT}) as response:
                    body = await (response.read() if binary else response.text())
                    if response.status == 404 and missing_ok:
                        return None
                    if response.status == 429:
                        raise SourceError("RATE_LIMIT_EXCEEDED", f"{self.name}: too many requests (429)")
                    if response.status >= 500:
                        raise SourceError("PROVIDER_ERROR", f"{self.name} (status {response.status}): {_short(body)}")
                    if response.status >= 400:
                        raise SourceError("TASK_PARAMETER_ERROR", f"{self.name} refused the request "
                                                                  f"(status {response.status}): {_short(body)}")
                    if binary or not as_json:
                        return body
                    try:
                        return json.loads(body)
                    except ValueError:
                        raise SourceError("PROVIDER_ERROR", f"{self.name} (status 502): not JSON: {_short(body)}")
        except asyncio.TimeoutError:
            raise SourceError("PROVIDER_TIMEOUT", f"{self.name} did not answer within {timeout} s")
        except aiohttp.ClientError as e:
            raise SourceError("NETWORK_UNREACHABLE", f"{self.name} not reachable: {type(e).__name__}")


def _short(body, n: int = 300) -> str:
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else (body or "")
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()[:n]


def _limit(params: Dict[str, Any], default: int = 10, most: int = 100) -> int:
    limit = int(params.get("limit", default))
    if not 0 < limit <= most:
        raise ValueError(f"limit: 1 to {most}")
    return limit


def _clip(text: Optional[str], chars) -> Optional[str]:
    if text is None or chars in (None, 0, "full"):
        return text
    return text if len(text) <= int(chars) else text[:int(chars)] + "..."


def doi_of(value: Optional[str]) -> Optional[str]:
    """A DOI as written anywhere (https://doi.org/..., doi:...) -> its plain lower-case form."""
    if not value:
        return None
    doi = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", str(value).strip(), flags=re.I).lower()
    return doi or None


def arxiv_of(value: Optional[str]) -> Optional[str]:
    """An arXiv id as written anywhere (arXiv:2508.02866v2, 10.48550/arXiv.X, .../abs/X) -> 2508.02866."""
    if not value:
        return None
    m = re.search(r"(\d{4}\.\d{4,5})", str(value))
    return m.group(1) if m else None


def record(**fields) -> Dict[str, Any]:
    """The record every source returns, its fields in one order."""
    keys = ("title", "year", "venue", "authors", "doi", "pmid", "pmcid", "arxiv", "abstract", "cited_by", "url", "source")
    return {k: fields.get(k) for k in keys} | {k: v for k, v in fields.items() if k not in keys}


# ---------------------------------------------------------------- OpenAlex

def openalex_record(w: Dict[str, Any], abstract_chars=None) -> Dict[str, Any]:
    inverted = w.get("abstract_inverted_index") or {}
    abstract = " ".join(word for _, word in sorted((i, k) for k, v in inverted.items() for i in v)) or None
    ids = w.get("ids") or {}
    doi = doi_of(w.get("doi"))
    pmcid = ids.get("pmcid")
    return record(title=w.get("title"), year=w.get("publication_year"),
                  venue=((w.get("primary_location") or {}).get("source") or {}).get("display_name"),
                  authors=[a["author"]["display_name"] for a in w.get("authorships", []) if a.get("author")],
                  doi=doi, pmid=(ids.get("pmid") or "").rstrip("/").split("/")[-1] or None,
                  pmcid=("PMC" + pmcid.rstrip("/").split("/")[-1].replace("PMC", "")) if pmcid else None,
                  arxiv=arxiv_of(doi) if doi and doi.startswith("10.48550/") else None,
                  abstract=_clip(abstract, abstract_chars), cited_by=w.get("cited_by_count"),
                  url=w.get("id"), source="openalex",
                  open_access=(w.get("open_access") or {}).get("is_oa"))


async def openalex_search(client: SourceClient, params: Dict[str, Any]) -> Dict[str, Any]:
    query = str(params.get("query") or "").strip()
    if not query:
        raise ValueError("a search needs a query")
    q = {"search": query, "per-page": _limit(params, 10, 200)}
    filters = []
    if params.get("min_year"):
        filters.append(f"from_publication_date:{int(params['min_year'])}-01-01")
    if params.get("max_year"):
        filters.append(f"to_publication_date:{int(params['max_year'])}-12-31")
    if params.get("open_access"):
        filters.append("is_oa:true")
    if filters:
        q["filter"] = ",".join(filters)
    data = await client.get(f"{OPENALEX}/works", q)
    return {"query": query, "total": (data.get("meta") or {}).get("count"),
            "results": [openalex_record(w, params.get("abstract_chars", 400)) for w in data.get("results", [])]}


async def openalex_work(client: SourceClient, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One work by doi, pmcid, arxiv or id - with its full abstract; None if OpenAlex has none."""
    raw = await openalex_raw(client, params)
    return openalex_record(raw) if raw else None


async def openalex_raw(client: SourceClient, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if params.get("doi"):
        key = f"doi:{doi_of(params['doi'])}"
    elif params.get("arxiv"):
        key = f"doi:10.48550/arXiv.{arxiv_of(params['arxiv'])}"
    elif params.get("pmcid"):
        key = f"pmcid:{params['pmcid']}"
    elif params.get("id"):
        key = str(params["id"]).rstrip("/").split("/")[-1]
    else:
        raise ValueError("a work by doi, pmcid, arxiv or id")
    return await client.get(f"{OPENALEX}/works/{key}", missing_ok=True)


# ---------------------------------------------------------------- Crossref

def crossref_record(w: Dict[str, Any], abstract_chars=None) -> Dict[str, Any]:
    year = ((w.get("issued") or {}).get("date-parts") or [[None]])[0][0]
    abstract = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", w.get("abstract") or "")).strip() or None
    authors = [" ".join(p for p in (a.get("given"), a.get("family")) if p) for a in w.get("author", [])]
    return record(title=(w.get("title") or [None])[0], year=year, venue=(w.get("container-title") or [None])[0],
                  authors=[a for a in authors if a], doi=doi_of(w.get("DOI")),
                  abstract=_clip(abstract, abstract_chars), cited_by=w.get("is-referenced-by-count"),
                  url=w.get("URL"), source="crossref", type=w.get("type"))


async def crossref_search(client: SourceClient, params: Dict[str, Any]) -> Dict[str, Any]:
    query = str(params.get("query") or "").strip()
    if not query:
        raise ValueError("a search needs a query")
    q = {"query.bibliographic": query, "rows": _limit(params, 10, 100)}
    filters = []
    if params.get("min_year"):
        filters.append(f"from-pub-date:{int(params['min_year'])}")
    if params.get("max_year"):
        filters.append(f"until-pub-date:{int(params['max_year'])}")
    if filters:
        q["filter"] = ",".join(filters)
    data = (await client.get(f"{CROSSREF}/works", q)).get("message", {})
    return {"query": query, "total": data.get("total-results"),
            "results": [crossref_record(w, params.get("abstract_chars", 400)) for w in data.get("items", [])]}


async def crossref_work(client: SourceClient, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    doi = doi_of(params.get("doi"))
    if not doi:
        raise ValueError("a work by doi")
    data = await client.get(f"{CROSSREF}/works/{doi}", missing_ok=True)
    return crossref_record(data["message"]) if data else None


# ---------------------------------------------------------------- arXiv

def arxiv_record(e, abstract_chars=None) -> Dict[str, Any]:
    text = lambda tag: " ".join((e.findtext(tag, "", ATOM) or "").split())     # noqa: E731
    arxiv = arxiv_of(e.findtext("a:id", "", ATOM))
    published_doi = doi_of(e.findtext("arxiv:doi", None, ATOM))
    return record(title=text("a:title"), year=int(text("a:published")[:4]) if text("a:published") else None,
                  venue=text("arxiv:journal_ref") or "arXiv",
                  authors=[" ".join((a.findtext("a:name", "", ATOM) or "").split()) for a in e.findall("a:author", ATOM)],
                  doi=f"10.48550/arxiv.{arxiv}" if arxiv else None, arxiv=arxiv,
                  abstract=_clip(text("a:summary"), abstract_chars), url=f"https://arxiv.org/abs/{arxiv}",
                  source="arxiv", published_doi=published_doi,
                  categories=[c.get("term") for c in e.findall("a:category", ATOM)])


def _arxiv_feed(text: str):
    import xml.etree.ElementTree as ET
    try:
        return ET.fromstring(text)
    except ET.ParseError as e:
        raise SourceError("PROVIDER_ERROR", f"arxiv (status 502): not XML ({e})")


async def arxiv_search(client: SourceClient, params: Dict[str, Any]) -> Dict[str, Any]:
    query = str(params.get("query") or "").strip()
    if not query:
        raise ValueError("a search needs a query")
    # plain words: every one of them (arXiv's own syntax - ti:, au:, AND - as written)
    search = query if re.search(r"\b(AND|OR|ANDNOT)\b|\w+:", query) else " AND ".join(f"all:{w}" for w in query.split())
    q = {"search_query": search, "max_results": _limit(params, 10, 100)}
    if params.get("sort") in ("relevance", "lastUpdatedDate", "submittedDate"):
        q["sortBy"] = params["sort"]
    feed = _arxiv_feed(await client.get(ARXIV, q, as_json=False))
    total = feed.findtext("os:totalResults", None, ATOM)
    return {"query": query, "total": int(total) if total else None,
            "results": [arxiv_record(e, params.get("abstract_chars", 400)) for e in feed.findall("a:entry", ATOM)]}


async def arxiv_paper(client: SourceClient, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    arxiv = arxiv_of(params.get("id") or params.get("arxiv"))
    if not arxiv:
        raise ValueError("an arXiv id like 2508.02866")
    feed = _arxiv_feed(await client.get(ARXIV, {"id_list": arxiv}, as_json=False))
    entries = [e for e in feed.findall("a:entry", ATOM) if e.findtext("a:title", "", ATOM).strip() != "Error"]
    return arxiv_record(entries[0]) if entries else None


# ---------------------------------------------------------------- the handlers

class _SourceHandler(BaseHandler):
    SOURCE = ""
    METHODS: Dict[str, Any] = {}

    def __init__(self, config: Dict[str, Any] = None):
        super().__init__(config)
        self.client = SourceClient(self.SOURCE, self.config)

    def attach_redis(self, redis) -> None:
        """The worker's Redis - the source's rate limit then holds across all workers."""
        self.client.redis = redis

    async def execute(self, task: Task) -> TaskResult:
        method = self.METHODS.get(task.method)
        if method is None:
            return self.create_result(task=task, status=TaskStatus.FAILED,
                                      error=f"[METHOD_NOT_SUPPORTED] Unknown method: {task.method}")
        token = TASK_TIMEOUT.set(task.params.get("timeout") or None)
        try:
            result = await method(self, task)
        except SourceError as e:
            return self.create_result(task=task, status=TaskStatus.FAILED, error=str(e))
        except ValueError as e:
            return self.create_result(task=task, status=TaskStatus.FAILED, error=f"[TASK_PARAMETER_ERROR] {e}")
        finally:
            TASK_TIMEOUT.reset(token)
        return self.create_result(task=task, status=TaskStatus.COMPLETED, result=result)

    async def _found(self, task: Task, work, what: str):
        if work is None and task.params.get("missing", "fail") != "none":
            raise ValueError(f"{self.SOURCE} has no {what} {json.dumps({k: v for k, v in task.params.items() if k in ('doi', 'pmcid', 'arxiv', 'id')})}")
        return work


_SEARCH_OPTIONAL = ["limit", "min_year", "max_year", "abstract_chars", "timeout"]


@HandlerRegistry.register
class OpenAlexHandler(_SourceHandler):
    """OpenAlex: openalex/search, openalex/work (by doi, pmcid, arxiv or id)."""
    SOURCE = "openalex"

    @classmethod
    def get_capabilities(cls) -> Dict[str, Any]:
        return {"protocol": "openalex/v1", "task_types": ["openalex"], "methods": {
            "openalex/search": {"description": "Works matching a query", "required": ["query"],
                                "optional": _SEARCH_OPTIONAL + ["open_access"]},
            "openalex/work": {"description": "One work, with its full abstract", "required": [],
                              "optional": ["doi", "pmcid", "arxiv", "id", "missing", "timeout"]}}}

    async def _search(self, task):
        return await openalex_search(self.client, task.params)

    async def _work(self, task):
        return await self._found(task, await openalex_work(self.client, task.params), "work")

    METHODS = {"openalex/search": _search, "openalex/work": _work}


@HandlerRegistry.register
class CrossrefHandler(_SourceHandler):
    """Crossref: crossref/search, crossref/work (by DOI)."""
    SOURCE = "crossref"

    @classmethod
    def get_capabilities(cls) -> Dict[str, Any]:
        return {"protocol": "crossref/v1", "task_types": ["crossref"], "methods": {
            "crossref/search": {"description": "Works matching a query (bibliographic)", "required": ["query"],
                                "optional": _SEARCH_OPTIONAL},
            "crossref/work": {"description": "One work by DOI", "required": ["doi"], "optional": ["missing", "timeout"]}}}

    async def _search(self, task):
        return await crossref_search(self.client, task.params)

    async def _work(self, task):
        return await self._found(task, await crossref_work(self.client, task.params), "work")

    METHODS = {"crossref/search": _search, "crossref/work": _work}


@HandlerRegistry.register
class ArxivHandler(_SourceHandler):
    """arXiv: arxiv/search, arxiv/paper (by id), arxiv/pdf (the PDF as a file of the run)."""
    SOURCE = "arxiv"

    @classmethod
    def get_capabilities(cls) -> Dict[str, Any]:
        return {"protocol": "arxiv/v1", "task_types": ["arxiv"], "methods": {
            "arxiv/search": {"description": "Preprints matching a query", "required": ["query"],
                             "optional": ["limit", "sort", "abstract_chars", "timeout"]},
            "arxiv/paper": {"description": "One preprint by its arXiv id", "required": ["id"],
                            "optional": ["missing", "timeout"]},
            "arxiv/pdf": {"description": "A preprint's PDF, kept as a file of the run", "required": ["id"],
                          "optional": ["save_as", "timeout"]}}}

    async def _search(self, task):
        return await arxiv_search(self.client, task.params)

    async def _paper(self, task):
        return await self._found(task, await arxiv_paper(self.client, task.params), "paper")

    async def _pdf(self, task):
        arxiv = arxiv_of(task.params.get("id"))
        if not arxiv:
            raise ValueError("an arXiv id like 2508.02866")
        out_dir = run_files.output_dir_of(task.params)
        if not out_dir:
            raise ValueError("arxiv/pdf keeps the PDF as a file of the run - run it through a worker")
        from .http import save_as_name
        name = save_as_name(task.params.get("save_as") or f"{arxiv}.pdf")
        data = await self.client.get(f"https://arxiv.org/pdf/{arxiv}", binary=True, timeout=task.params.get("timeout", 120))
        if not data.startswith(b"%PDF"):
            raise SourceError("PROVIDER_ERROR", f"arxiv (status 502): {arxiv} - the answer is not a PDF")
        with open(os.path.join(out_dir, name), "wb") as f:
            f.write(data)
        return {"arxiv": arxiv, "file": name, "size": len(data)}

    METHODS = {"arxiv/search": _search, "arxiv/paper": _paper, "arxiv/pdf": _pdf}
