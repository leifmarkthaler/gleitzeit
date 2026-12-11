"""
HTTP/External API Handler Gleitzeit

Provides HTTP client capabilities for external API integration.
"""

import asyncio
import os
import aiohttp
import json
import time
import logging
from ..core.user_agent import default_user_agent
from typing import Dict, Any, Optional, List
from enum import Enum
from dataclasses import dataclass

from .base import BaseHandler
from .registry import HandlerRegistry
from ..core import files as run_files
from ..core.models import Task, TaskResult, TaskStatus
from ..core.errors import GleitzeitError, ErrorCode
from ..core.safe_url import safe_url

logger = logging.getLogger(__name__)

# A rate limit shared by every worker, on every machine: the next free start
# time per key, reserved atomically in Redis - on Redis's clock, so machines
# whose clocks differ agree. Returns how long the caller waits (microseconds).
_RESERVE_START_LUA = """
local interval = tonumber(ARGV[1])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000000 + tonumber(t[2])
local start = math.max(now, tonumber(redis.call('GET', KEYS[1]) or '0'))
redis.call('SET', KEYS[1], start + interval, 'PX', math.ceil((start + interval - now) / 1000) + 1000)
return start - now
"""
RATE_LIMIT_PREFIX = "gleitzeit:ratelimit:"


def save_as_name(value: Any) -> str:
    """A file name for save_as: relative, inside the output folder (a/b.xml is
    fine, ../x or /etc/x are not)."""
    name = str(value or "").strip().replace("\\", "/")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or name.startswith("/") or ".." in parts:
        raise GleitzeitError(f"save_as must be a file name inside the output folder, not {value!r}",
                             code=ErrorCode.TASK_PARAMETER_ERROR)
    return "/".join(parts)


class HttpMethod(str, Enum):
    """HTTP methods"""
    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    DELETE = "DELETE"
    PATCH = "PATCH"
    HEAD = "HEAD"


# Every method takes the same parameters (the handler reads them for all)
_HTTP_OPTIONAL = ['headers', 'params', 'json', 'data', 'timeout', 'auth', 'expected_status',
                  'extract_path', 'response_type', 'verify_ssl', 'rate_limit', 'rate_limit_key', 'save_as',
                  'files', 'body_file', 'file_field']




class _HostPolicy:
    """Which hosts HTTP tasks may call - handlers.http.config (off by default):

        allow_hosts: [api.example.org, "*.example.org"]   # only these (globs)
        deny_hosts: [internal.example.org]                # never these
        deny_private: true     # no loopback, private, link-local or metadata addresses

    A URL from upstream data or a model, or a redirect, otherwise reaches
    127.0.0.1, Redis or 169.254.169.254 from the worker (audit 0.5.6, S5)."""

    def __init__(self, config: Dict[str, Any]):
        self.allow = [str(h).lower() for h in (config.get('allow_hosts') or [])]
        self.deny = [str(h).lower() for h in (config.get('deny_hosts') or [])]
        self.deny_private = bool(config.get('deny_private'))

    @property
    def active(self) -> bool:
        return bool(self.allow or self.deny or self.deny_private)

    def check_host(self, host: Optional[str]) -> None:
        import fnmatch
        host = (host or "").lower().rstrip(".")
        if any(fnmatch.fnmatchcase(host, h) for h in self.deny):
            raise GleitzeitError(f"Host {host} is in handlers.http deny_hosts", code=ErrorCode.FORBIDDEN)
        if self.allow and not any(fnmatch.fnmatchcase(host, h) for h in self.allow):
            raise GleitzeitError(f"Host {host} is not in handlers.http allow_hosts", code=ErrorCode.FORBIDDEN)
        if self.deny_private:
            import ipaddress
            try:
                address = ipaddress.ip_address(host.strip("[]"))
            except ValueError:
                return                                   # a name: its addresses are checked when resolved
            if not _public(address):
                raise GleitzeitError(f"Address {host} is not public (handlers.http deny_private)",
                                     code=ErrorCode.FORBIDDEN)

    async def check_resolves(self, host: Optional[str], port: Optional[int]) -> None:
        """deny_private: a name must resolve to a public address - refused here
        with a clear message (the resolver refuses it again where the
        connection is made: a name changed between the two lookups)."""
        import ipaddress
        import socket
        if not self.deny_private or not host:
            return
        try:
            ipaddress.ip_address(host.strip("[]"))
            return                                       # a literal: check_host decided
        except ValueError:
            pass
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, port or 0, type=socket.SOCK_STREAM)
        except OSError:
            return                                       # not resolvable: the request says so
        if not any(_public(ipaddress.ip_address(i[4][0])) for i in infos):
            raise GleitzeitError(f"{host} resolves to no public address (handlers.http deny_private)",
                                 code=ErrorCode.FORBIDDEN)


def _public(address) -> bool:
    mapped = getattr(address, "ipv4_mapped", None)
    address = mapped or address
    return not (address.is_private or address.is_loopback or address.is_link_local or address.is_multicast
                or address.is_reserved or address.is_unspecified)


class _PublicResolver(aiohttp.ThreadedResolver):
    """Resolves names to public addresses only (deny_private): a name that
    points inward - or is made to, between two lookups - is refused where the
    connection is made."""

    async def resolve(self, host, port=0, family=0):
        import ipaddress
        results = await super().resolve(host, port, family)
        public = [r for r in results if _public(ipaddress.ip_address(r["host"]))]
        if not public:
            raise OSError(f"{host} resolves to no public address (handlers.http deny_private)")
        return public

class _Redirected:
    """`async with` for a request whose redirects the handler follows itself."""

    def __init__(self, handler, method, url, kwargs, secret_header):
        self._args = (method, url, kwargs, secret_header)
        self._handler = handler
        self._response = None

    async def __aenter__(self) -> aiohttp.ClientResponse:
        self._response = await self._handler._follow(*self._args)
        return self._response

    async def __aexit__(self, *exc):
        if self._response is not None:
            self._response.release()

@HandlerRegistry.register
class HttpHandler(BaseHandler):
    """
    HTTP/REST API handler for external service calls.

    Features:
    - Multiple HTTP methods
    - JSON/form data support
    - Authentication (bearer, basic, api_key)
    - Response validation
    - Automatic retries via Gleitzeit retry system
    """

    def __init__(self, config: Dict[str, Any] = None):
        super().__init__(config)
        self._session: Optional[aiohttp.ClientSession] = None
        self._rate_limiters: Dict[str, Dict[str, Any]] = {}       # key -> {lock, next start}
        self._redis = None                 # set by the worker: rate limits shared by all workers
        self._shared_limit_failed = False

    def attach_redis(self, redis) -> None:
        """The worker's Redis - `rate_limit` then holds across all workers and
        machines (without it: per worker process)."""
        self._redis = redis

    @classmethod
    def get_capabilities(cls) -> Dict[str, Any]:
        """Return handler capabilities"""
        return {
            'protocol': 'http/v1',
            'task_types': ['http', 'rest', 'api'],  # backward compatibility
            'methods': {
                'http/get': {
                    'description': 'HTTP GET request',
                    'required': ['url'],
                    'optional': _HTTP_OPTIONAL
                },
                'http/post': {
                    'description': 'HTTP POST request',
                    'required': ['url'],
                    'optional': _HTTP_OPTIONAL
                },
                'http/put': {
                    'description': 'HTTP PUT request',
                    'required': ['url'],
                    'optional': _HTTP_OPTIONAL
                },
                'http/delete': {
                    'description': 'HTTP DELETE request',
                    'required': ['url'],
                    'optional': _HTTP_OPTIONAL
                },
                'http/patch': {
                    'description': 'HTTP PATCH request',
                    'required': ['url'],
                    'optional': _HTTP_OPTIONAL
                }
            }
        }

    async def initialize_session(self):
        """Initialize HTTP session if not exists"""
        if not self._session:
            self._policy = _HostPolicy(self.config or {})
            connector = aiohttp.TCPConnector(
                limit=100,
                limit_per_host=30,
                ttl_dns_cache=300,
                **({"resolver": _PublicResolver()} if self._policy.deny_private else {}),
            )

            # a User-Agent of Gleitzeit's own (handlers.http.config.user_agent);
            # a task's own `headers` win - aiohttp merges them over these
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=aiohttp.ClientTimeout(total=60),
                headers={"User-Agent": self.config.get("user_agent") or default_user_agent()},
                # one session serves every run: cookies one site set must not go
                # with another run's requests (audit 0.5.6, S5)
                cookie_jar=aiohttp.DummyCookieJar(),
            )
            logger.info("HTTP session initialized")

    async def execute(self, task: Task) -> TaskResult:
        """Execute HTTP request"""
        start_time = asyncio.get_event_loop().time()

        try:
            # Record metrics if available
            if self.metrics:
                metric_start = await self.metrics.record_task_start()

            # Validate task
            await self.validate(task)

            # Initialize session if needed
            await self.initialize_session()

            # Extract method from task.method
            http_method = task.method.split('/')[-1].upper()

            # Build request from task params
            request_kwargs = await self._build_request(task, http_method)

            # Apply rate limiting if configured
            await self._apply_rate_limit(task)

            # Execute request
            async with self._open(http_method, task.params['url'], request_kwargs,
                                  self._secret_header(task)) as response:
                await self._read_capped(response)

                # Validate response if configured
                await self._validate_response(response, task)

                # A server error is a (retryable) failure, not a result - unless the
                # task explicitly accepts it via expected_status.
                if response.status >= 500 and 'expected_status' not in task.params:
                    body = (await response.text())[:500]
                    if self.metrics:
                        await self.metrics.record_task_end(metric_start, success=False)
                    return self.create_result(
                        task=task,
                        status=TaskStatus.FAILED,
                        error=f"HTTP {response.status} from {safe_url(response.url)}: {body}",
                        metadata={'status_code': response.status, 'url': str(response.url)},
                        duration_seconds=asyncio.get_event_loop().time() - start_time
                    )

                # The body as a file of the run (save_as) - or parsed into the result
                if task.params.get('save_as'):
                    result = await self._save_response(response, task)
                else:
                    result = await self._parse_response(response, task)

                # Record success metrics
                if self.metrics:
                    await self.metrics.record_task_end(metric_start, success=True)

                return self.create_result(
                    task=task,
                    status=TaskStatus.COMPLETED,
                    result=result,
                    metadata={
                        'status_code': response.status,
                        'headers': dict(response.headers),
                        'url': str(response.url)
                    },
                    duration_seconds=asyncio.get_event_loop().time() - start_time
                )

        except asyncio.TimeoutError:
            # Record failure metrics
            if self.metrics:
                await self.metrics.record_task_end(metric_start, success=False)

            timeout = task.params.get('timeout', 30)
            return self.create_result(
                task=task,
                status=TaskStatus.FAILED,
                error=f"HTTP request timed out after {timeout}s",
                duration_seconds=asyncio.get_event_loop().time() - start_time
            )

        except aiohttp.ClientError as e:
            # Record failure metrics
            if self.metrics:
                await self.metrics.record_task_end(metric_start, success=False, error=e)

            return self.create_result(
                task=task,
                status=TaskStatus.FAILED,
                error=f"HTTP client error: {str(e)}",
                duration_seconds=asyncio.get_event_loop().time() - start_time
            )

        except GleitzeitError as e:
            # Record failure metrics
            if self.metrics:
                await self.metrics.record_task_end(metric_start, success=False, error=e)

            return self.create_result(
                task=task,
                status=TaskStatus.FAILED,
                error=str(e),
                metadata={'error_code': e.code.value, 'error_data': e.data},
                duration_seconds=asyncio.get_event_loop().time() - start_time
            )

        except Exception as e:
            # Record failure metrics
            if self.metrics:
                await self.metrics.record_task_end(metric_start, success=False, error=e)

            logger.error(f"HTTP request failed: {e}", exc_info=True)

            return self.create_result(
                task=task,
                status=TaskStatus.FAILED,
                error=f"Unexpected error: {str(e)}",
                duration_seconds=asyncio.get_event_loop().time() - start_time
            )

    async def _build_request(self, task: Task, method: str) -> Dict[str, Any]:
        """Build request kwargs from task params"""
        params = task.params
        kwargs = {}

        # Headers
        if 'headers' in params:
            kwargs['headers'] = params['headers']

        # Query parameters (for GET)
        if 'params' in params:
            # Query strings only carry text: true -> "true", null -> "" (aiohttp
            # rejects bool/None values outright)
            def _query_value(v):
                if isinstance(v, bool):
                    return "true" if v else "false"
                return "" if v is None else v
            kwargs['params'] = {k: _query_value(v) for k, v in params['params'].items()}

        # Files of the run (core/files.py): one as the body, or several as a form
        inputs = params.get(run_files.INPUT_RECORDS) or []
        in_dir = run_files.input_dir_of(params)
        body = [r for r in inputs if r.get('for') == run_files.BODY_FILE_PARAM]
        parts = [r for r in inputs if r.get('for') == run_files.FILES_PARAM]
        if (body or parts) and not in_dir:
            raise GleitzeitError("the task's files are not there - run it through a worker",
                                 code=ErrorCode.TASK_PARAMETER_ERROR)
        if body:
            with open(os.path.join(in_dir, body[0]['path']), 'rb') as f:
                kwargs['data'] = f.read()
            headers = dict(kwargs.get('headers') or {})
            if not any(k.lower() == 'content-type' for k in headers):
                headers['Content-Type'] = body[0].get('mime') or 'application/octet-stream'
            kwargs['headers'] = headers
            return await self._finish_request(kwargs, params)
        if parts:
            form = aiohttp.FormData()
            for key, value in (params.get('data') or {}).items():
                form.add_field(str(key), value if isinstance(value, str) else json.dumps(value))
            field = params.get('file_field') or 'file'
            for r in parts:
                with open(os.path.join(in_dir, r['path']), 'rb') as f:
                    form.add_field(field, f.read(), filename=r['name'].rsplit('/', 1)[-1],
                                   content_type=r.get('mime') or 'application/octet-stream')
            kwargs['data'] = form
            return await self._finish_request(kwargs, params)

        # JSON body
        if 'json' in params:
            kwargs['json'] = params['json']
            if 'headers' not in kwargs:
                kwargs['headers'] = {}
            kwargs['headers']['Content-Type'] = 'application/json'

        # Form data
        elif 'data' in params:
            kwargs['data'] = params['data']

        return await self._finish_request(kwargs, params)

    async def _finish_request(self, kwargs: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
        """Timeout, authentication and TLS - for every kind of body."""
        # Timeout
        timeout = params.get('timeout', 30)
        kwargs['timeout'] = aiohttp.ClientTimeout(total=timeout)

        # Authentication
        if 'auth' in params:
            await self._add_auth(kwargs, params['auth'])

        # SSL verification
        kwargs['ssl'] = params.get('verify_ssl', True)

        return kwargs

    async def _add_auth(self, kwargs: Dict, auth_config: Dict):
        """Add authentication to request"""
        auth_type = auth_config.get('type', 'bearer')

        if 'headers' not in kwargs:
            kwargs['headers'] = {}

        if auth_type == 'bearer':
            token = auth_config.get('token')
            if not token:
                raise GleitzeitError(
                    "Bearer token not provided",
                    code=ErrorCode.TASK_PARAMETER_ERROR,
                    data={'auth_type': 'bearer'}
                )
            kwargs['headers']['Authorization'] = f"Bearer {token}"

        elif auth_type == 'basic':
            username = auth_config.get('username')
            password = auth_config.get('password')
            if not username or not password:
                raise GleitzeitError(
                    "Username or password not provided",
                    code=ErrorCode.TASK_PARAMETER_ERROR,
                    data={'auth_type': 'basic'}
                )
            auth = aiohttp.BasicAuth(username, password)
            kwargs['auth'] = auth

        elif auth_type == 'api_key':
            key = auth_config.get('key')
            header_name = auth_config.get('header_name', 'X-API-Key')
            if not key:
                raise GleitzeitError(
                    "API key not provided",
                    code=ErrorCode.TASK_PARAMETER_ERROR,
                    data={'auth_type': 'api_key'}
                )
            kwargs['headers'][header_name] = key

        else:
            raise GleitzeitError(
                f"Unsupported auth type: {auth_type}",
                code=ErrorCode.TASK_PARAMETER_ERROR,
                data={'auth_type': auth_type}
            )

    async def _apply_rate_limit(self, task: Task):
        """Apply rate limiting if configured"""
        params = task.params

        if 'rate_limit' not in params:
            return

        rate_limit = params['rate_limit']  # requests per second - across all workers
        rate_limit_key = params.get('rate_limit_key', params['url'])
        if not isinstance(rate_limit, (int, float)) or isinstance(rate_limit, bool) or rate_limit <= 0:
            raise GleitzeitError("rate_limit must be a number > 0 (requests per second)",
                                 code=ErrorCode.TASK_PARAMETER_ERROR, data={'rate_limit': rate_limit})

        if self._redis is not None:
            try:
                wait_us = await self._redis.eval(_RESERVE_START_LUA, 1, RATE_LIMIT_PREFIX + str(rate_limit_key),
                                                 int(1_000_000 / rate_limit))
                if wait_us > 0:
                    await asyncio.sleep(wait_us / 1_000_000)
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:                  # Redis unreachable: limit this process at least
                if not self._shared_limit_failed:
                    logger.warning(f"Shared rate limit unavailable ({e}) - limiting per worker process")
                    self._shared_limit_failed = True

        # Per process (no Redis): requests to one key start at least 1/rate_limit seconds apart: each
        # reserves the next free start time. (A semaphore of rate_limit slots,
        # each held 1/rate_limit s, let rate_limit**2 requests start per second.)
        limiter = self._rate_limiters.setdefault(rate_limit_key, {"lock": asyncio.Lock(), "next": 0.0})
        loop = asyncio.get_running_loop()
        async with limiter["lock"]:
            now = loop.time()
            start = max(now, limiter["next"])
            limiter["next"] = start + 1.0 / rate_limit
        if start > now:
            await asyncio.sleep(start - now)

    REDIRECTS = (301, 302, 303, 307, 308)

    def _secret_header(self, task: Task) -> Optional[str]:
        """The header an `api_key` auth sends - not to be sent to another origin."""
        auth = task.params.get('auth') or {}
        if isinstance(auth, dict) and auth.get('type') == 'api_key':
            return auth.get('header_name', 'X-API-Key')
        return None

    def _open(self, method: str, url: str, kwargs: Dict[str, Any], secret_header: Optional[str]):
        """The response, as an async context manager - redirects followed. With an
        API key in a header of its own they are followed here, and the key is
        not sent on to another origin: aiohttp drops `Authorization` there, not
        a header it does not know (audit 0.5.6, S5)."""
        policy = getattr(self, '_policy', None)
        if policy is not None and policy.active:        # every host, redirects too, is checked
            return _Redirected(self, method, url, kwargs, secret_header)
        if not secret_header or kwargs.get('allow_redirects') is False:
            return self._session.request(method, url, **kwargs)
        return _Redirected(self, method, url, kwargs, secret_header)

    async def _follow(self, method: str, url: str, kwargs: Dict[str, Any],
                      secret_header: Optional[str]) -> aiohttp.ClientResponse:
        from yarl import URL
        follow = kwargs.get('allow_redirects', True) is not False
        kwargs = {k: v for k, v in kwargs.items() if k != 'allow_redirects'}
        kwargs['headers'] = dict(kwargs.get('headers') or {})
        current = URL(url)
        policy = getattr(self, '_policy', None)
        for _ in range(10):
            if policy is not None and policy.active:
                policy.check_host(current.host)
                await policy.check_resolves(current.host, current.port)
            response = await self._session.request(method, current, allow_redirects=False, **kwargs)
            if not follow:
                return response
            location = response.headers.get('Location')
            if response.status not in self.REDIRECTS or not location:
                return response
            response.release()
            target = current.join(URL(location))
            if secret_header and (target.scheme, target.host, target.port) != \
                    (current.scheme, current.host, current.port):
                kwargs['headers'].pop(secret_header, None)
            if response.status == 303 or (response.status in (301, 302) and method not in ('GET', 'HEAD')):
                method = 'GET'
                kwargs.pop('data', None)
                kwargs.pop('json', None)
            current = target
        raise GleitzeitError(f"More than 10 redirects from {safe_url(url)}", code=ErrorCode.PROVIDER_ERROR)

    async def _read_capped(self, response: aiohttp.ClientResponse) -> None:
        """Read the body - at most handlers.http max_response_mb (default 100):
        it was read whole into memory, whatever its size (audit 0.5.6, S5). The
        bytes are kept as the response's body, so text() / json() / read() use them."""
        if not isinstance(response, aiohttp.ClientResponse):
            return                                   # a stand-in (tests)
        limit = int(float(self.config.get('max_response_mb') or 100) * 1024 * 1024)
        declared = response.content_length
        if declared is not None and declared > limit:
            raise GleitzeitError(f"Response of {declared} bytes is above handlers.http max_response_mb "
                                 f"({limit // 1048576} MB)", code=ErrorCode.TASK_RESULT_INVALID)
        chunks, size = [], 0
        async for chunk in response.content.iter_chunked(65536):
            size += len(chunk)
            if size > limit:
                raise GleitzeitError(f"Response larger than handlers.http max_response_mb "
                                     f"({limit // 1048576} MB)", code=ErrorCode.TASK_RESULT_INVALID)
            chunks.append(chunk)
        response._body = b"".join(chunks)          # aiohttp's own cache of the read body

    async def _validate_response(self, response: aiohttp.ClientResponse, task: Task):
        """Validate response against expected criteria"""
        params = task.params

        # Check expected status codes
        if 'expected_status' in params:
            expected = params['expected_status']
            if not isinstance(expected, list):
                expected = [expected]

            if response.status not in expected:
                content = await response.text()
                raise GleitzeitError(
                    # "HTTP <status>": the retry rules decide by it (4xx is not retried)
                    f"HTTP {response.status} from {safe_url(params.get('url'))}: not an expected status {expected}",
                    code=ErrorCode.PROVIDER_ERROR,
                    data={
                        'expected': expected,
                        'actual': response.status,
                        'response': content[:500]  # First 500 chars
                    }
                )

    async def _save_response(self, response: aiohttp.ClientResponse, task: Task) -> Dict[str, Any]:
        """`save_as: name`: the body goes into the task's output folder - a file
        of the run (core/files.py), seen in the UI - instead of into the result,
        which then says what was saved."""
        name = save_as_name(task.params['save_as'])
        out_dir = run_files.output_dir_of(task.params)
        if not out_dir:
            raise GleitzeitError("save_as needs the task's output folder - run the task through a worker",
                                 code=ErrorCode.TASK_PARAMETER_ERROR)
        body = await response.read()
        path = os.path.join(out_dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(body)
        return {'file': name, 'size': len(body), 'content_type': response.headers.get('Content-Type', ''),
                'status': response.status, 'url': str(response.url)}

    async def _parse_response(self, response: aiohttp.ClientResponse, task: Task) -> Any:
        """Parse response based on configuration"""
        params = task.params
        response_type = params.get('response_type', 'auto')

        # Auto-detect based on content-type
        if response_type == 'auto':
            content_type = response.headers.get('Content-Type', '')
            if 'application/json' in content_type:
                response_type = 'json'
            elif 'text/' in content_type:
                response_type = 'text'
            else:
                response_type = 'binary'

        # Parse based on type
        if response_type == 'json':
            data = await response.json()

            # Extract specific path if configured
            if 'extract_path' in params:
                import jsonpath_ng
                path = jsonpath_ng.parse(params['extract_path'])
                matches = path.find(data)
                if matches:
                    return matches[0].value
                else:
                    raise GleitzeitError(
                        f"JSONPath '{params['extract_path']}' not found",
                        code=ErrorCode.TASK_RESULT_INVALID,
                        data={'path': params['extract_path'], 'response': data}
                    )

            return data

        elif response_type == 'text':
            return await response.text()

        elif response_type == 'binary':
            # a result is stored as JSON - bytes are not: text if they are text (an empty
            # body too), else base64 (save_as keeps binary data as a file instead)
            body = await response.read()
            if params.get('response_type', 'auto') == 'auto':
                try:
                    return body.decode('utf-8')
                except UnicodeDecodeError:
                    pass
            import base64
            return {'base64': base64.b64encode(body).decode('ascii'), 'size': len(body),
                    'content_type': response.headers.get('Content-Type', '')}

        else:
            raise GleitzeitError(
                f"Unknown response type: {response_type}",
                code=ErrorCode.TASK_PARAMETER_ERROR,
                data={'response_type': response_type}
            )

    def create_result(
        self,
        task: Task,
        status: TaskStatus,
        result: Any = None,
        error: str = None,
        metadata: Dict = None,
        duration_seconds: float = None
    ) -> TaskResult:
        """Create a TaskResult with appropriate data"""
        return TaskResult(
            task_id=task.id,
            status=status,
            result=result,
            error=error,
            metadata=metadata or {},
            duration_seconds=duration_seconds,
            handler_id=self.handler_id,
            handler_class=self.__class__.__name__
        )

    async def cleanup(self):
        """Cleanup resources"""
        if self._session:
            await self._session.close()
            logger.info("HTTP session closed")
            self._session = None