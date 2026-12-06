"""
The API token: one shared secret that every API request must carry.

Where it comes from (first match wins):
1. the environment variable GLEITZEIT_API_TOKEN
2. `auth.token` in gleitzeit.yaml
3. the token file (GLEITZEIT_TOKEN_FILE, default ~/.gleitzeit/api_token),
   created with a random token by `gleitzeit serve` on first start (mode 0600)

`gleitzeit serve`, the API, the UI, the Python client and the CLI all find it the
same way, so on one machine nothing has to be configured. Requests send it as
`X-API-Key: <token>` or `Authorization: Bearer <token>`.
"""

import hmac
import os
import secrets
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

TOKEN_ENV = "GLEITZEIT_API_TOKEN"
TOKEN_FILE_ENV = "GLEITZEIT_TOKEN_FILE"


def token_file() -> Path:
    return Path(os.environ.get(TOKEN_FILE_ENV) or Path.home() / ".gleitzeit" / "api_token")


def _from_config(config: Optional[Dict[str, Any]]) -> Optional[str]:
    if config is None:
        try:
            from .config_manager import load_config
            config = load_config()
        except Exception:
            return None
    token = ((config or {}).get("auth") or {}).get("token")
    return str(token).strip() or None if token else None


def load_token(config: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """The configured token, or None if there is none yet."""
    return find_token(config)[0]


def find_token(config: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], str]:
    """(token, where it came from)"""
    env = os.environ.get(TOKEN_ENV, "").strip()
    if env:
        return env, f"${TOKEN_ENV}"
    configured = _from_config(config)
    if configured:
        return configured, "auth.token in gleitzeit.yaml"
    path = token_file()
    try:
        text = path.read_text().strip()
        if text:
            return text, str(path)
    except OSError:
        pass
    return None, str(path)


def ensure_token(config: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """The token, creating the token file with a random one if none is configured.

    Returns (token, where it came from). The file appears with its token in
    one step - written to a temporary file, then linked to its name, which
    fails if another process got there first - so processes starting at the
    same time end up with the same token. (It used to be created empty and
    written after: a process starting at that moment read it empty and
    failed with "exists but is empty".)
    """
    token, source = find_token(config)
    if token:
        return token, source

    path = token_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    new = secrets.token_urlsafe(32)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(new + "\n")
        try:
            os.link(tmp, path)                      # fails if the token file exists
            return new, f"{path} (new)"
        except FileExistsError:
            pass
    finally:
        tmp.unlink(missing_ok=True)

    token = path.read_text().strip()
    if token:
        return token, str(path)
    raise RuntimeError(f"Token file {path} exists but is empty - delete it or set {TOKEN_ENV}")


def token_matches(given: Optional[str], expected: Optional[str]) -> bool:
    """Constant-time comparison; False if either side is missing."""
    if not given or not expected:
        return False
    return hmac.compare_digest(given.encode(), expected.encode())


def token_from_headers(headers) -> Optional[str]:
    """The token a request carries: X-API-Key or Authorization: Bearer."""
    key = headers.get("x-api-key")
    if key:
        return key.strip()
    auth = headers.get("authorization") or ""
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return None
