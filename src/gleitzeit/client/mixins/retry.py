"""
Retry and error handling mixin for Gleitzeit client.

Provides retry logic with exponential backoff, error classification,
and rate limit handling.
"""

import logging
import asyncio
from contextlib import contextmanager
from typing import Any, Optional, Dict

import aiohttp

logger = logging.getLogger(__name__)

# Methods that change nothing on the server: retried on a timeout or 5xx.
# Any other request is a write and is sent at most once (see _request).
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class OutcomeUnknownError(aiohttp.ClientError):
    """A write was sent once and its outcome is unknown: no answer (timeout,
    connection lost) or a server error (5xx) after it was sent - it may have
    taken effect. It is not sent again automatically (a retry could submit,
    replay or signal twice); check before repeating it. `checks` are the
    commands that show what happened; `run_id` the run a submit created, if any."""

    def __init__(self, method: str, endpoint: str, api_url: str, reason: str, status: Optional[int] = None):
        self.method, self.endpoint, self.api_url, self.reason, self.status = method, endpoint, api_url, reason, status
        self.operation = f"{method} {endpoint}"
        self.run_id: Optional[str] = None
        self.checks: list = []
        super().__init__(self.operation)

    def __str__(self) -> str:
        text = (f"outcome unknown: {self.operation} was sent once and not answered ({self.reason}) - "
                f"it may have taken effect. It was not sent again; do not repeat it before checking")
        if self.run_id:
            text += f" (run id {self.run_id})"
        return text + "".join(f"\n   {c}" for c in self.checks) if self.checks else text + "."



@contextmanager
def _check_run(client, workflow_id: str):
    """An unknown outcome of a write to one run: its status shows what happened."""
    try:
        yield
    except OutcomeUnknownError as e:
        e.checks = [f"gleitzeit workflow status {workflow_id} --api-url {client.api_url}"]
        raise


@contextmanager
def _check_replay(client, source: str, source_run: Optional[str] = None):
    """An unknown outcome of a replay: the server chooses the new run's id, so
    the new run is found by listing (and by the source run's lineage)."""
    try:
        yield
    except OutcomeUnknownError as e:
        e.checks = [f"replay of {source}: a new run may exist",
                    f"gleitzeit workflow list --api-url {client.api_url}"]
        if source_run:
            e.checks.append(f"its replays: GET {client.api_url}/workflows/{source_run}/lineage "
                            f"(client.get_lineage('{source_run}'))")
        raise


def _slow_read(timeout: Optional[float]) -> Dict[str, Any]:
    """Request options of an expensive read (report, history verify, diff):
    never retried - an abandoned request keeps the server computing, so a retry
    would double the load - and an own timeout if one is given."""
    options: Dict[str, Any] = {"retry": False}
    if timeout:
        options["timeout"] = aiohttp.ClientTimeout(total=timeout)
    return options


def _readable(error_text: str) -> str:
    """The server's `detail` as text: its message and errors (validation),
    instead of the raw JSON body with escaped quotes."""
    import json
    try:
        detail = json.loads(error_text).get("detail")
    except (ValueError, AttributeError):
        return error_text
    if isinstance(detail, dict):
        parts = [str(detail.get("message") or "")] + [str(e) for e in detail.get("errors") or []]
        # a refused protected replay: each name with its reason; the workers that refused it
        refused = detail.get("refused")
        if isinstance(refused, dict):
            parts += [f"{name}: {why}" for name, why in refused.items()]
        if isinstance(detail.get("workers"), list):
            parts.append("workers: " + ", ".join(map(str, detail["workers"])))
        return " - ".join(p for p in parts if p) or error_text
    return str(detail) if detail is not None else error_text

class RetryMixin:
    """
    Retry and error handling mixin.

    Provides:
    - Exponential backoff with jitter
    - Rate limit handling
    - Error classification
    - Circuit breaker pattern (future)
    """

    async def _request_bytes(self, method: str, endpoint: str, json_data: Optional[Dict] = None, **kwargs) -> bytes:
        """As _request, the response body as bytes (not parsed)."""
        return await self._request(method, endpoint, json_data=json_data, _raw=True, **kwargs)

    async def _request(
        self,
        method: str,
        endpoint: str,
        json_data: Optional[Dict] = None,
        **kwargs
    ) -> Any:
        """
        Make HTTP request with retry logic.

        Args:
            method: HTTP method
            endpoint: API endpoint
            json_data: JSON payload
            **kwargs: Additional request parameters

        Returns:
            Response data

        Raises:
            AuthenticationError: On 401 responses
            AuthorizationError: On 403 responses
            aiohttp.ClientResponseError: On other HTTP errors
        """
        await self.ensure_connected()
        raw = kwargs.pop("_raw", False)          # the body's bytes as they are (exports)
        # A request is a read or a write by its effect, not by its HTTP verb or
        # the number of attempts: GET and HEAD are reads, and so is a POST that
        # only reads (an export, a batch lookup) - it says read_only=True.
        # A read is retried on a timeout or 5xx (max_retries attempts; an
        # expensive read says retry=False) and its errors are ordinary errors.
        # A write (anything else) is sent at most once: no retry, no 429
        # wait-and-resend, no redirect followed (aiohttp would send it again to
        # the new address), and a lost answer is an unknown outcome.
        read_only = kwargs.pop("read_only", False)
        write = method.upper() not in SAFE_METHODS and not read_only
        retry = kwargs.pop("retry", None)
        if retry is None:
            retry = not write
        if write:
            retry = False
        if write and not retry:
            kwargs.setdefault("allow_redirects", False)
        attempts = self.retry_config["max_retries"] if retry else 1

        url = f"{self.api_url}{endpoint}"
        last_exception = None

        for attempt in range(attempts):
            try:
                async with self._session.request(
                    method,
                    url,
                    json=json_data,
                    headers=self._get_headers(),
                    **kwargs
                ) as resp:
                    # Handle authentication errors
                    if resp.status == 401:
                        from .auth import AuthenticationError
                        raise AuthenticationError(
                            "API token missing or wrong - `gleitzeit token` prints it; pass it as "
                            "GleitzeitClient(api_key=...) or set GLEITZEIT_API_TOKEN")

                    elif resp.status == 403:
                        from .auth import AuthorizationError
                        raise AuthorizationError("Authorization failed")

                    # Handle rate limiting (a request that is sent once: reported -
                    # the server refused it, nothing happened)
                    elif resp.status == 429 and attempts == 1:
                        raise aiohttp.ClientResponseError(
                            request_info=resp.request_info, history=resp.history, status=429,
                            message=f"Client error: rate limited - the server did not process {method} {endpoint}; "
                                    f"not sent again (Retry-After: {resp.headers.get('Retry-After', '-')} s)")
                    elif resp.status == 429:
                        retry_after = int(resp.headers.get("Retry-After", "60"))
                        logger.warning(f"Rate limited, retry after {retry_after} seconds")
                        await asyncio.sleep(retry_after)
                        continue

                    # A redirect not followed (a write sent once): refused here, nothing happened
                    elif 300 <= resp.status < 400 and write and attempts == 1:
                        raise aiohttp.ClientResponseError(
                            request_info=resp.request_info, history=resp.history, status=resp.status,
                            message=f"Client error: the server redirected {method} {endpoint} to "
                                    f"{resp.headers.get('Location', '?')} - a write is not sent again to another "
                                    f"address; use that address as the API URL")

                    # Retry on server errors
                    elif resp.status >= 500:
                        error_text = await resp.text()
                        raise aiohttp.ClientResponseError(
                            request_info=resp.request_info,
                            history=resp.history,
                            status=resp.status,
                            message=f"Server error: {error_text}"
                        )

                    # Don't retry client errors (except rate limits)
                    elif resp.status >= 400:
                        error_text = await resp.text()
                        raise aiohttp.ClientResponseError(
                            request_info=resp.request_info,
                            history=resp.history,
                            status=resp.status,
                            message=f"Client error: {_readable(error_text)}"
                        )

                    # Success - parse response
                    if raw:
                        return await resp.read()
                    if resp.content_type == 'application/json':
                        return await resp.json()
                    return await resp.text()

            except Exception as e:
                # Check if it's an auth error (don't retry these)
                if e.__class__.__name__ in ['AuthenticationError', 'AuthorizationError']:
                    raise  # Don't retry auth errors

                # A 3xx/4xx answer won't change on retry (it is a ClientError too)
                if isinstance(e, aiohttp.ClientResponseError) and e.status < 500:
                    raise

                # Handle client/timeout errors with retry
                if not isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError)):
                    raise  # Don't retry unexpected errors
                last_exception = e

                if write and attempts == 1:
                    if isinstance(e, aiohttp.ClientConnectorError):
                        raise            # no connection: the request was not sent
                    if isinstance(e, aiohttp.ClientResponseError):
                        raise OutcomeUnknownError(method, endpoint, self.api_url,
                                                  f"server error {e.status}", status=e.status) from e
                    reason = ("no answer within the timeout" if isinstance(e, asyncio.TimeoutError)
                              else f"{type(e).__name__}: {e}")
                    raise OutcomeUnknownError(method, endpoint, self.api_url, reason) from e

                if attempt < attempts - 1:
                    delay = await self._calculate_retry_delay(attempt)
                    logger.warning(
                        f"Request to {endpoint} failed (attempt {attempt + 1}/{self.retry_config['max_retries']}), "
                        f"retrying in {delay:.2f}s: {e}"
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.error(f"Request to {endpoint} failed after {attempts} attempt(s)")
                    raise

        if last_exception:
            raise last_exception

    async def _request_with_timeout(
        self,
        method: str,
        endpoint: str,
        timeout: Optional[float] = None,
        **kwargs
    ) -> Any:
        """
        Make request with custom timeout.

        Args:
            method: HTTP method
            endpoint: API endpoint
            timeout: Custom timeout in seconds
            **kwargs: Additional parameters

        Returns:
            Response data
        """
        if timeout:
            timeout_obj = aiohttp.ClientTimeout(total=timeout)
            kwargs['timeout'] = timeout_obj

        return await self._request(method, endpoint, **kwargs)