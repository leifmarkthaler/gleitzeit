"""The User-Agent Gleitzeit's own requests send - HTTP tasks, PubMed, the
scholarly sources. aiohttp's default (`Python/3.x aiohttp/x`) is refused by some
APIs: the medRxiv/bioRxiv API answered it "Request limit exceeded" (HTTP 200,
an empty result) while the same request from curl went through."""

from functools import lru_cache

PROJECT_URL = "https://github.com/leifmarkthaler/gleitzeit"


@lru_cache(maxsize=1)
def default_user_agent() -> str:
    try:
        from importlib.metadata import version
        v = version("gleitzeit")
    except Exception:
        v = "unknown"
    return f"gleitzeit/{v} (+{PROJECT_URL})"
