"""
PubMed and PubMed Central (type: pubmed) - NCBI's E-utilities as steps:

    - name: search
      type: pubmed                      # method pubmed/search (the default)
      params:
        query: "instrumented spinal surgery revision"
        open_access: true               # only papers in the PMC open-access subset
        limit: 50

    - name: paper
      type: pubmed
      method: pubmed/fulltext
      params:
        pmcid: "PMC1234567"             # the full text kept as paper.xml and paper.json

Methods:

- pubmed/search    a PubMed query -> {count, records: [{pmid, pmcid, doi}], ...};
                   PMC ids looked up (in batches of 200)
- pubmed/summary   PMIDs -> title, journal, year, authors, DOI, PMC id per paper
- pubmed/abstract  PMIDs -> title and abstract (also for papers that are not
                   open access)
- pubmed/fulltext  a PMC id -> the JATS XML as paper.xml and the parsed paper
                   as paper.json (title, abstract, sections, text, license,
                   counts) - files of the run (core/files.py); the result is
                   the metadata. A paper outside the open-access subset fails
                   (not retried).

NCBI's rate limit holds across all workers (in Redis): 3 requests/s without an
API key, 10/s with one. The key - optional - comes from NCBI_API_KEY, the
config's `api_key_file` (default ~/.gleitzeit/ncbi_api_key) or `api_key`;
never from a task, so it is not in the run's record. `tool` (default
"gleitzeit") and an optional `email` identify the requests (NCBI's policy).
"""

import asyncio
import json
import logging
import os
import re
from ..core.user_agent import default_user_agent
from typing import Any, Dict, List, Optional

import aiohttp

from .base import BaseHandler
from .registry import HandlerRegistry
from ..core import files as run_files
from ..core.models import Task, TaskResult, TaskStatus

logger = logging.getLogger(__name__)

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
IDCONV = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"
DEFAULT_KEY_FILE = "~/.gleitzeit/ncbi_api_key"
RATE_WITHOUT_KEY = 2.5           # NCBI allows 3/s - a little below, across all workers
RATE_WITH_KEY = 9.0              # NCBI allows 10/s with an API key
OPEN_ACCESS = "pubmed pmc open access[filter]"
NOT_RETRIED = "[TASK_PARAMETER_ERROR]"
# NCBI sometimes answers trouble of its own backend with status 400 (F15: "Error:
# External viewer error: Empty Response. Bytes read: " - the same PMID loaded a
# minute before). Such a 400 - recognised by its body, not the status - is a
# provider error: tried again here (each attempt waits its turn in the shared
# rate limit), then retryable with the task's `retry`. A 400 for a bad query or
# id has a body that says so and fails at once.
TRANSIENT_400 = ("external viewer error", "empty response")
TRANSIENT_ATTEMPTS = 3           # attempts of one request with a transient 400
TRANSIENT_BACKOFF = 2.0          # seconds before the 2nd attempt, doubled after


def transient_400(body: str) -> bool:
    """A 400 whose body shows a failure of NCBI's backend, not of the request."""
    text = (body or "").strip().lower()
    return not text or any(p in text for p in TRANSIENT_400)


class _Transient400(Exception):
    """NCBI's 400 for a failure of its own (transient_400) - tried again."""


class NcbiError(Exception):
    """An NCBI answer that is a failure; `code` decides whether it is retried."""

    def __init__(self, code: str, message: str):
        super().__init__(f"[{code}] {message}")


@HandlerRegistry.register
class PubMedHandler(BaseHandler):
    """PubMed / PMC through NCBI's E-utilities: search, summaries, abstracts,
    open-access full texts as files of the run."""

    def __init__(self, config: Dict[str, Any] = None):
        super().__init__(config)
        self.tool = self.config.get("tool") or "gleitzeit"
        self.email = self.config.get("email")
        self.timeout = self.config.get("timeout", 60)
        self._redis = None
        self._limiter = {"lock": asyncio.Lock(), "next": 0.0}

    def attach_redis(self, redis) -> None:
        """The worker's Redis - NCBI's rate limit then holds across all workers."""
        self._redis = redis

    @classmethod
    def get_capabilities(cls) -> Dict[str, Any]:
        return {
            'protocol': 'pubmed/v1',
            'task_types': ['pubmed'],
            'methods': {
                'pubmed/search': {
                    'description': 'A PubMed query -> records with PMID, PMC id, DOI',
                    'required': ['query'],
                    'optional': ['open_access', 'limit', 'sort', 'min_date', 'max_date', 'date_type',
                                 'with_pmcid', 'timeout'],
                },
                'pubmed/summary': {
                    'description': 'Title, journal, year, authors, DOI per PMID',
                    'required': ['pmids'],
                    'optional': ['timeout'],
                },
                'pubmed/abstract': {
                    'description': 'Title and abstract per PMID',
                    'required': ['pmids'],
                    'optional': ['timeout'],
                },
                'pubmed/fulltext': {
                    'description': 'An open-access full text from PMC as paper.xml and paper.json',
                    'required': ['pmcid'],
                    'optional': ['timeout'],
                },
            },
        }

    # ---------------------------------------------------------------- the key and the limit

    def _api_key(self) -> Optional[str]:
        if os.environ.get("NCBI_API_KEY"):
            return os.environ["NCBI_API_KEY"].strip()
        path = os.path.expanduser(self.config.get("api_key_file") or DEFAULT_KEY_FILE)
        if os.path.exists(path):
            with open(path) as f:
                return f.read().strip() or None
        return self.config.get("api_key")

    async def _wait_turn(self, keyed: bool) -> None:
        """NCBI's rate limit - shared by all workers (Redis), else per process."""
        rate = RATE_WITH_KEY if keyed else RATE_WITHOUT_KEY
        if self._redis is not None:
            from .http import RATE_LIMIT_PREFIX, _RESERVE_START_LUA
            try:
                wait_us = await self._redis.eval(_RESERVE_START_LUA, 1, RATE_LIMIT_PREFIX + "ncbi",
                                                 int(1_000_000 / rate))
                if wait_us > 0:
                    await asyncio.sleep(wait_us / 1_000_000)
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"Shared NCBI rate limit unavailable ({e}) - limiting per process")
        loop = asyncio.get_running_loop()
        async with self._limiter["lock"]:
            now = loop.time()
            start = max(now, self._limiter["next"])
            self._limiter["next"] = start + 1.0 / rate
        if start > now:
            await asyncio.sleep(start - now)

    async def _get(self, url: str, params: Dict[str, Any], timeout: float, as_json: bool):
        """One NCBI request - the key added here, never into the record. A 400
        that is NCBI's own transient failure (transient_400) is tried again up
        to TRANSIENT_ATTEMPTS times with backoff, within the rate limit."""
        for attempt in range(1, TRANSIENT_ATTEMPTS + 1):
            try:
                return await self._get_once(url, params, timeout, as_json)
            except _Transient400 as e:
                if attempt == TRANSIENT_ATTEMPTS:
                    # PROVIDER_UNHEALTHY: transient by its code (the retry service
                    # retries it whatever the text says) - no status that did not
                    # occur; the text states the real answer, 400
                    raise NcbiError("PROVIDER_UNHEALTHY", f"NCBI answered 400 with a failure of its own, "
                                                          f"{attempt} attempts: {e}")
                delay = TRANSIENT_BACKOFF * 2 ** (attempt - 1)
                logger.warning(f"NCBI transient error (status 400, attempt {attempt}/{TRANSIENT_ATTEMPTS}), "
                               f"again in {delay:g} s: {e}")
                await asyncio.sleep(delay)

    async def _get_once(self, url: str, params: Dict[str, Any], timeout: float, as_json: bool):
        key = self._api_key()
        query = {**params, "tool": self.tool, **({"email": self.email} if self.email else {}),
                 **({"api_key": key} if key else {})}
        await self._wait_turn(bool(key))

        def short(body):                     # an answer that repeats the request must not show the key
            text = _short(body)
            return text.replace(key, "***") if key else text
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout),
                                             headers={"User-Agent": default_user_agent()}) as session:
                async with session.get(url, params=query) as response:
                    body = await response.text()
                    if response.status == 429:
                        raise NcbiError("RATE_LIMIT_EXCEEDED", "NCBI: too many requests (429)")
                    if response.status >= 500:
                        raise NcbiError("PROVIDER_ERROR", f"NCBI (status {response.status}): {short(body)}")
                    if response.status == 400 and transient_400(body):
                        raise _Transient400(short(body) or "(empty answer)")
                    if response.status >= 400:
                        raise NcbiError("TASK_PARAMETER_ERROR", f"NCBI refused the request "
                                                               f"(status {response.status}): {short(body)}")
                    if not as_json:
                        return body
                    try:
                        data = json.loads(body)
                    except ValueError:
                        raise NcbiError("PROVIDER_UNHEALTHY", f"NCBI answered {response.status} with a body "
                                                              f"that is not JSON: {short(body)}")
                    error = data.get("error") if isinstance(data, dict) else None
                    if error:
                        raise NcbiError("TASK_PARAMETER_ERROR", f"NCBI: {short(str(error))}")
                    return data
        except asyncio.TimeoutError:
            raise NcbiError("PROVIDER_TIMEOUT", f"NCBI did not answer within {timeout} s")
        except aiohttp.ClientError as e:
            raise NcbiError("NETWORK_UNREACHABLE", f"NCBI not reachable: {type(e).__name__}")

    # ---------------------------------------------------------------- methods

    async def execute(self, task: Task) -> TaskResult:
        method = {"pubmed/search": self._search, "pubmed/summary": self._summary,
                  "pubmed/abstract": self._abstract, "pubmed/fulltext": self._fulltext}.get(task.method)
        if method is None:
            return self.create_result(task=task, status=TaskStatus.FAILED,
                                      error=f"[METHOD_NOT_SUPPORTED] Unknown method: {task.method}")
        # per request: the task's `timeout` param, else handlers.pubmed.config.timeout (60) - not the
        # task's own timeout (always set, 300 by default: the whole task, not one request)
        timeout = task.params.get("timeout") or self.timeout
        try:
            result = await method(task.params, timeout)
        except NcbiError as e:
            return self.create_result(task=task, status=TaskStatus.FAILED, error=str(e))
        except ValueError as e:
            return self.create_result(task=task, status=TaskStatus.FAILED, error=f"{NOT_RETRIED} {e}")
        return self.create_result(task=task, status=TaskStatus.COMPLETED, result=result)

    async def _search(self, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        query = str(params.get("query") or "").strip()
        if not query:
            raise ValueError("pubmed/search needs a query")
        limit = int(params.get("limit", 20))
        if not 0 < limit <= 10000:
            raise ValueError("limit: 1 to 10000")
        term = f"({query}) AND {OPEN_ACCESS}" if params.get("open_access") else query
        search = {"db": "pubmed", "term": term, "retmode": "json", "retmax": limit}
        if params.get("sort"):
            search["sort"] = params["sort"]
        if params.get("min_date") or params.get("max_date"):
            search.update(datetype=params.get("date_type", "pdat"),
                          mindate=params.get("min_date", "1800"), maxdate=params.get("max_date", "3000"))
        data = (await self._get(f"{EUTILS}/esearch.fcgi", search, timeout, True)).get("esearchresult", {})
        pmids = data.get("idlist", [])
        records = [{"pmid": p, "pmcid": None, "doi": None} for p in pmids]
        if params.get("with_pmcid", True) and pmids:
            found = {}
            for i in range(0, len(pmids), 200):
                answer = await self._get(IDCONV, {"ids": ",".join(pmids[i:i + 200]), "format": "json"}, timeout, True)
                for r in answer.get("records", []):
                    found[str(r.get("pmid", ""))] = r
            for r in records:
                r["pmcid"] = found.get(r["pmid"], {}).get("pmcid")
                r["doi"] = found.get(r["pmid"], {}).get("doi")
        return {"query": query, "term": term, "count": int(data.get("count", 0)), "returned": len(records),
                "query_translation": data.get("querytranslation"), "records": records}

    async def _summary(self, params: Dict[str, Any], timeout: float) -> List[Dict[str, Any]]:
        pmids = _pmids(params.get("pmids"))
        out = []
        for i in range(0, len(pmids), 200):
            data = (await self._get(f"{EUTILS}/esummary.fcgi", {"db": "pubmed", "id": ",".join(pmids[i:i + 200]),
                                                                "retmode": "json"}, timeout, True)).get("result", {})
            for pmid in data.get("uids", []):
                doc = data.get(pmid, {})
                ids = {a.get("idtype"): a.get("value") for a in doc.get("articleids", [])}
                year = re.match(r"\d{4}", doc.get("pubdate", "") or "")
                out.append({"pmid": pmid, "title": doc.get("title"), "journal": doc.get("fulljournalname"),
                            "year": year.group(0) if year else None,
                            "authors": [a.get("name") for a in doc.get("authors", []) if a.get("name")],
                            "doi": ids.get("doi"), "pmcid": ids.get("pmc")})
        return out

    async def _abstract(self, params: Dict[str, Any], timeout: float) -> List[Dict[str, Any]]:
        import xml.etree.ElementTree as ET
        pmids = _pmids(params.get("pmids"))
        out = []
        for i in range(0, len(pmids), 200):
            xml = await self._get(f"{EUTILS}/efetch.fcgi", {"db": "pubmed", "id": ",".join(pmids[i:i + 200]),
                                                            "retmode": "xml"}, timeout, False)
            for article in ET.fromstring(xml).findall(".//PubmedArticle"):
                parts = []
                for t in article.findall(".//Abstract/AbstractText"):
                    label = t.get("Label")
                    parts.append(f"{label}: {_text(t)}" if label else _text(t))
                out.append({"pmid": _text(article.find(".//PMID")),
                            "title": _text(article.find(".//ArticleTitle")),
                            "journal": _text(article.find(".//Journal/Title")),
                            "year": _text(article.find(".//JournalIssue/PubDate/Year")) or None,
                            "abstract": "\n".join(p for p in parts if p)})
        return out

    async def _fulltext(self, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        pmcid = str(params.get("pmcid") or "").strip()
        if not re.fullmatch(r"(PMC)?\d+", pmcid):
            raise ValueError(f"pmcid: a PMC id like PMC1234567, not {pmcid!r}")
        pmcid = pmcid if pmcid.startswith("PMC") else f"PMC{pmcid}"
        xml = await self._get(f"{EUTILS}/efetch.fcgi", {"db": "pmc", "id": pmcid, "retmode": "xml"}, timeout, False)
        paper = parse_jats(xml, pmcid)
        if not paper["text"] and not paper["abstract"]:
            raise ValueError(f"{pmcid}: no full text - not in the open-access subset (PMC gives only "
                             f"open-access papers for download)")
        out_dir = run_files.output_dir_of(params)
        if out_dir:                                      # files of the run (core/files.py)
            with open(os.path.join(out_dir, "paper.xml"), "w", encoding="utf-8") as f:
                f.write(xml)
            with open(os.path.join(out_dir, "paper.json"), "w", encoding="utf-8") as f:
                json.dump(paper, f, ensure_ascii=False, indent=2)
        return {k: paper[k] for k in ("pmcid", "pmid", "doi", "title", "journal", "year", "license", "url")} | {
            "words": len(paper["text"].split()), "sections": len(paper["sections"]),
            "figures": paper["figures"], "tables": paper["tables"], "references": paper["references"],
            "files": ["paper.xml", "paper.json"] if out_dir else []}


# ---------------------------------------------------------------- helpers

def _short(text: str, n: int = 300) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()[:n]


def _text(el) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip() if el is not None else ""


def _pmids(value) -> List[str]:
    if isinstance(value, (str, int)):
        value = str(value).split(",")
    pmids = [str(p).strip() for p in (value or []) if str(p).strip()]
    if not pmids or not all(p.isdigit() for p in pmids):
        raise ValueError("pmids: a list of PubMed ids (digits)")
    return pmids


def parse_jats(xml: str, pmcid: str) -> Dict[str, Any]:
    """A PMC full text (JATS XML) -> metadata, license, abstract, sections, text."""
    import xml.etree.ElementTree as ET
    XLINK = "{http://www.w3.org/1999/xlink}href"
    ALI = "{http://www.niso.org/schemas/ali/1.0/}license_ref"
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        raise NcbiError("PROVIDER_ERROR", f"{pmcid}: the answer is not XML ({e})")
    article = root if root.tag == "article" else root.find(".//article")
    if article is None:
        raise ValueError(f"{pmcid}: no article in PMC's answer - not in the open-access subset, or no such paper")
    meta = article.find("front/article-meta")
    if meta is None:
        raise ValueError(f"{pmcid}: the article has no metadata")
    ids = {a.get("pub-id-type"): (a.text or "").strip() for a in meta.findall("article-id")}
    year = next((y.text for y in meta.findall("pub-date/year") if y.text), None)
    license_el = meta.find("permissions/license")
    license_url = None
    if license_el is not None:
        ali = license_el.find(ALI)
        license_url = (license_el.get(XLINK) or (_text(ali) if ali is not None else None)
                       or next((e.get(XLINK) for e in license_el.iter() if e.get(XLINK)), None))

    def sections(parent, path):
        out = []
        for sec in parent.findall("sec"):
            title = _text(sec.find("title")) if sec.find("title") is not None else None
            paragraphs = [_text(p) for p in sec.findall("p")]
            if paragraphs:
                out.append({"heading": " / ".join([*path, title] if title else path), "text": "\n\n".join(paragraphs)})
            out += sections(sec, [*path, title] if title else path)
        return out

    body = article.find("body")
    parts = []
    if body is not None:
        loose = [_text(p) for p in body.findall("p")]
        if loose:
            parts.append({"heading": "", "text": "\n\n".join(loose)})
        parts += sections(body, [])
    return {"pmcid": pmcid, "pmid": ids.get("pmid"), "doi": ids.get("doi"),
            "title": _text(meta.find("title-group/article-title")),
            "journal": _text(article.find("front/journal-meta/journal-title-group/journal-title")),
            "year": year,
            "license": license_url or (license_el.get("license-type") if license_el is not None else None),
            "keywords": [_text(k) for k in meta.findall(".//kwd")],
            "abstract": _text(meta.find("abstract")),
            "sections": parts,
            "text": "\n\n".join(f"{p['heading']}\n{p['text']}" if p["heading"] else p["text"] for p in parts),
            "references": len(article.findall("back/ref-list/ref")),
            "figures": len(article.findall(".//fig")), "tables": len(article.findall(".//table-wrap")),
            "url": f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"}
