"""A URL as it may be shown: the password of `redis://user:password@host` and
`https://user:password@host` replaced (audit 0.5.6, S8 - the Redis URL with
its password was logged at INFO)."""

from urllib.parse import urlsplit, urlunsplit


def safe_url(url) -> str:
    text = "" if url is None else str(url)
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if parts.password is None:
        return text
    user = parts.username or ""
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    netloc = f"{user}:***@{host}" if user else f":***@{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
