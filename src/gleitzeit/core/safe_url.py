"""A URL as it may be shown (logs, error texts): its credentials masked -
the password and the user of `scheme://user:password@host` (a token is often
given as the user: `https://TOKEN@host`), and query parameters that carry a
secret (`api_key`, `token`, a signed URL's signature). Audit 0.5.6, S8 (the
Redis URL with its password was logged at INFO); adversarial audit A07 (a
token as the user or in the query stayed in the clear)."""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# query parameter names that hold a secret (case-insensitive, by part of the name)
_SECRET_QUERY = re.compile(r"(key|token|secret|password|passwd|pwd|signature|sig|auth|credential|session)",
                           re.IGNORECASE)


def safe_url(url) -> str:
    text = "" if url is None else str(url)
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return text
    netloc = parts.netloc
    if parts.username is not None or parts.password is not None:
        host = parts.hostname or ""
        if port:
            host = f"{host}:{port}"
        if parts.password is not None:
            netloc = f"{parts.username or ''}:***@{host}"
        else:
            netloc = f"***@{host}"               # a user without a password: often the token itself
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        if any(_SECRET_QUERY.search(k) for k, _ in pairs):
            query = urlencode([(k, "***" if _SECRET_QUERY.search(k) else v) for k, v in pairs], safe="*")
    if netloc == parts.netloc and query == parts.query:
        return text
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))
