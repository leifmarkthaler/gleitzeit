"""
Tests for HTTP Handler
"""

import asyncio
import pytest
from conftest import TEST_DB
import pytest_asyncio
import aiohttp
from unittest.mock import AsyncMock, MagicMock, patch
import json

from gleitzeit.handlers.http import HttpHandler, HttpMethod
from gleitzeit.core.models import Task, TaskResult, TaskStatus
from gleitzeit.core.errors import GleitzeitError, ErrorCode


class TestHttpHandler:
    """Test HTTP handler functionality"""

    @pytest_asyncio.fixture
    async def handler(self):
        """Create HTTP handler instance"""
        handler = HttpHandler()
        yield handler
        # Cleanup
        if handler._session:
            await handler._session.close()

    @pytest.fixture
    def mock_response(self):
        """Create mock HTTP response"""
        response = AsyncMock()
        response.status = 200
        response.headers = {'Content-Type': 'application/json'}
        response.url = 'https://api.example.com/test'
        response.json = AsyncMock(return_value={'success': True, 'data': 'test'})
        response.text = AsyncMock(return_value='{"success": true}')
        response.read = AsyncMock(return_value=b'binary data')
        return response

    def create_task(self, method='http/get', **params):
        """Helper to create test tasks"""
        return Task(
            id='test-task-1',
            workflow_id='test-workflow-1',
            name='test_http_task',
            type='http',
            protocol='http/v1',
            method=method,
            params=params,
            config={}
        )

    @pytest.mark.asyncio
    async def test_capabilities(self):
        """Test handler capabilities"""
        caps = HttpHandler.get_capabilities()

        assert caps['protocol'] == 'http/v1'
        assert 'http' in caps['task_types']
        assert 'http/get' in caps['methods']
        assert 'http/post' in caps['methods']
        assert 'http/put' in caps['methods']
        assert 'http/delete' in caps['methods']

        # Check method definitions
        get_method = caps['methods']['http/get']
        assert 'url' in get_method['required']
        assert 'headers' in get_method['optional']

    @pytest.mark.asyncio
    async def test_get_request(self, handler, mock_response):
        """Test simple GET request"""
        task = self.create_task(
            method='http/get',
            url='https://api.example.com/users/123',
            headers={'Accept': 'application/json'}
        )

        with patch.object(handler, '_session') as mock_session:
            mock_session.request.return_value.__aenter__.return_value = mock_response

            result = await handler.execute(task)

            # Verify request was made
            mock_session.request.assert_called_once()
            call_args = mock_session.request.call_args

            assert call_args[0][0] == 'GET'
            assert call_args[0][1] == 'https://api.example.com/users/123'
            assert 'headers' in call_args[1]
            assert call_args[1]['headers']['Accept'] == 'application/json'

            # Verify result
            assert result.status == TaskStatus.COMPLETED
            assert result.result == {'success': True, 'data': 'test'}
            assert result.metadata['status_code'] == 200

    @pytest.mark.asyncio
    async def test_post_with_json(self, handler, mock_response):
        """Test POST request with JSON body"""
        task = self.create_task(
            method='http/post',
            url='https://api.example.com/users',
            json={'name': 'John', 'email': 'john@example.com'}
        )

        with patch.object(handler, '_session') as mock_session:
            mock_session.request.return_value.__aenter__.return_value = mock_response

            result = await handler.execute(task)

            # Verify request
            mock_session.request.assert_called_once()
            call_args = mock_session.request.call_args

            assert call_args[0][0] == 'POST'
            assert 'json' in call_args[1]
            assert call_args[1]['json'] == {'name': 'John', 'email': 'john@example.com'}
            assert call_args[1]['headers']['Content-Type'] == 'application/json'

            assert result.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_bearer_auth(self, handler, mock_response):
        """Test Bearer token authentication"""
        task = self.create_task(
            method='http/get',
            url='https://api.example.com/protected',
            auth={
                'type': 'bearer',
                'token': 'secret-token-123'
            }
        )

        with patch.object(handler, '_session') as mock_session:
            mock_session.request.return_value.__aenter__.return_value = mock_response

            result = await handler.execute(task)

            # Verify auth header
            call_args = mock_session.request.call_args
            assert 'headers' in call_args[1]
            assert call_args[1]['headers']['Authorization'] == 'Bearer secret-token-123'

            assert result.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_basic_auth(self, handler, mock_response):
        """Test Basic authentication"""
        task = self.create_task(
            method='http/get',
            url='https://api.example.com/protected',
            auth={
                'type': 'basic',
                'username': 'user',
                'password': 'pass'
            }
        )

        with patch.object(handler, '_session') as mock_session:
            mock_session.request.return_value.__aenter__.return_value = mock_response

            result = await handler.execute(task)

            # Verify auth
            call_args = mock_session.request.call_args
            assert 'auth' in call_args[1]
            assert isinstance(call_args[1]['auth'], aiohttp.BasicAuth)

            assert result.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_api_key_auth(self, handler, mock_response):
        """Test API key authentication"""
        task = self.create_task(
            method='http/get',
            url='https://api.example.com/protected',
            auth={
                'type': 'api_key',
                'key': 'my-api-key',
                'header_name': 'X-Custom-Key'
            }
        )

        with patch.object(handler, '_session') as mock_session:
            # with an API key the handler follows redirects itself: request() is awaited
            mock_response.headers = {'Content-Type': 'application/json'}
            mock_session.request = AsyncMock(return_value=mock_response)

            result = await handler.execute(task)

            # Verify custom header
            call_args = mock_session.request.call_args
            assert call_args[1]['headers']['X-Custom-Key'] == 'my-api-key'

            assert result.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_expected_status_validation(self, handler):
        """Test response status validation"""
        task = self.create_task(
            method='http/get',
            url='https://api.example.com/test',
            expected_status=[200, 201]
        )

        # Mock 404 response
        mock_response = AsyncMock()
        mock_response.status = 404
        mock_response.text = AsyncMock(return_value='Not found')

        with patch.object(handler, '_session') as mock_session:
            mock_session.request.return_value.__aenter__.return_value = mock_response

            result = await handler.execute(task)

            # Should fail due to unexpected status
            assert result.status == TaskStatus.FAILED
            assert 'HTTP 404 from' in result.error and 'not an expected status' in result.error
            assert result.metadata['error_code'] == ErrorCode.PROVIDER_ERROR.value

    @pytest.mark.asyncio
    async def test_timeout_handling(self, handler):
        """Test request timeout handling"""
        task = self.create_task(
            method='http/get',
            url='https://api.example.com/slow',
            timeout=1  # 1 second timeout
        )

        with patch.object(handler, '_session') as mock_session:
            # Simulate timeout
            mock_session.request.side_effect = asyncio.TimeoutError()

            result = await handler.execute(task)

            assert result.status == TaskStatus.FAILED
            assert 'timed out' in result.error

    @pytest.mark.asyncio
    async def test_rate_limiting(self, handler, mock_response):
        """Test rate limiting functionality"""
        # Create tasks with rate limiting
        task1 = self.create_task(
            method='http/get',
            url='https://api.example.com/test',
            rate_limit=2,  # 2 requests per second
            rate_limit_key='test_api'
        )

        task2 = self.create_task(
            method='http/get',
            url='https://api.example.com/test',
            rate_limit=2,
            rate_limit_key='test_api'
        )

        with patch.object(handler, '_session') as mock_session:
            mock_session.request.return_value.__aenter__.return_value = mock_response

            # Execute two requests
            start_time = asyncio.get_event_loop().time()

            await asyncio.gather(
                handler.execute(task1),
                handler.execute(task2)
            )

            elapsed = asyncio.get_event_loop().time() - start_time

            # Should take at least 0.5 seconds due to rate limiting (2/sec = 0.5s delay)
            assert elapsed >= 0.4  # Allow some tolerance

    @pytest.mark.asyncio
    async def test_rate_limit_is_requests_per_second(self, handler, mock_response):
        """rate_limit: N starts at most N requests per second (it let N*N start)."""
        tasks = [self.create_task(method='http/get', url='https://api.example.com/x', rate_limit=3,
                                  rate_limit_key='per_second') for _ in range(6)]
        with patch.object(handler, '_session') as mock_session:
            mock_session.request.return_value.__aenter__.return_value = mock_response
            start = asyncio.get_event_loop().time()
            await asyncio.gather(*(handler.execute(t) for t in tasks))
            elapsed = asyncio.get_event_loop().time() - start
        assert elapsed >= 5 / 3 - 0.05            # starts at 0, 1/3, ..., 5/3 s

    @pytest.mark.asyncio
    async def test_json_path_extraction(self, handler):
        """Test JSONPath extraction from response"""
        task = self.create_task(
            method='http/get',
            url='https://api.example.com/data',
            extract_path='$.users[0].name'
        )

        # Mock response with nested JSON
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.headers = {'Content-Type': 'application/json'}
        mock_response.json = AsyncMock(return_value={
            'users': [
                {'id': 1, 'name': 'Alice'},
                {'id': 2, 'name': 'Bob'}
            ]
        })

        # Skip JSONPath for this test (would need jsonpath_ng installed)
        with patch.object(handler, '_parse_response') as mock_parse:
            mock_parse.return_value = 'Alice'

            with patch.object(handler, '_session') as mock_session:
                mock_session.request.return_value.__aenter__.return_value = mock_response

                result = await handler.execute(task)

                assert result.status == TaskStatus.COMPLETED
                assert result.result == 'Alice'

    @pytest.mark.asyncio
    async def test_session_initialization(self, handler):
        """Test that session is initialized on first request"""
        assert handler._session is None

        task = self.create_task(
            method='http/get',
            url='https://api.example.com/test'
        )

        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.json = AsyncMock(return_value={'test': 'data'})
        mock_response.headers = {}
        mock_response.url = 'https://api.example.com/test'

        with patch('aiohttp.ClientSession') as mock_session_class:
            mock_session = AsyncMock()
            mock_session.request.return_value.__aenter__.return_value = mock_response
            mock_session_class.return_value = mock_session

            await handler.execute(task)

            # Session should be created
            mock_session_class.assert_called_once()
            assert handler._session is not None

    @pytest.mark.asyncio
    async def test_cleanup(self, handler):
        """Test handler cleanup"""
        # Initialize session
        await handler.initialize_session()
        assert handler._session is not None

        # Mock close method
        mock_close = AsyncMock()
        handler._session.close = mock_close

        # Cleanup
        await handler.cleanup()

        # Session should be closed
        mock_close.assert_called_once()
        # Session should be None after cleanup
        assert handler._session is None

    @pytest.mark.asyncio
    async def test_different_response_types(self, handler):
        """Test different response type parsing"""

        # Test JSON response
        task_json = self.create_task(
            method='http/get',
            url='https://api.example.com/json',
            response_type='json'
        )

        # Test text response
        task_text = self.create_task(
            method='http/get',
            url='https://api.example.com/text',
            response_type='text'
        )

        # Test binary response
        task_binary = self.create_task(
            method='http/get',
            url='https://api.example.com/binary',
            response_type='binary'
        )

        with patch.object(handler, '_session') as mock_session:
            # JSON response
            mock_json_response = AsyncMock()
            mock_json_response.status = 200
            mock_json_response.headers = {'Content-Type': 'application/json'}
            mock_json_response.json = AsyncMock(return_value={'data': 'json'})
            mock_json_response.url = 'test'

            # Text response
            mock_text_response = AsyncMock()
            mock_text_response.status = 200
            mock_text_response.headers = {'Content-Type': 'text/plain'}
            mock_text_response.text = AsyncMock(return_value='plain text')
            mock_text_response.url = 'test'

            # Binary response
            mock_binary_response = AsyncMock()
            mock_binary_response.status = 200
            mock_binary_response.headers = {'Content-Type': 'application/octet-stream'}
            mock_binary_response.read = AsyncMock(return_value=b'\x89PNG\r\n')
            mock_binary_response.url = 'test'

            # Test each type
            mock_session.request.return_value.__aenter__.return_value = mock_json_response
            result_json = await handler.execute(task_json)
            assert result_json.result == {'data': 'json'}

            mock_session.request.return_value.__aenter__.return_value = mock_text_response
            result_text = await handler.execute(task_text)
            assert result_text.result == 'plain text'

            mock_session.request.return_value.__aenter__.return_value = mock_binary_response
            result_binary = await handler.execute(task_binary)
            # bytes are no storable result: base64 (save_as keeps binary data as a file instead)
            assert result_binary.result == {'base64': 'iVBORw0K', 'size': 6, 'content_type': 'application/octet-stream'}


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

# ---------------------------------------------------------------- a rate limit shared by all workers

def _rate_task(key, rate=4):
    return Task(id="t", name="call", protocol="http/v1", method="http/get",
                params={"url": "https://api.example.com/x", "rate_limit": rate, "rate_limit_key": key})


@pytest_asyncio.fixture
async def shared_redis():
    import redis.asyncio as aioredis
    from conftest import REDIS_URL
    r = aioredis.from_url(REDIS_URL, db=TEST_DB)                      # a running `serve` uses database 0
    await r.flushdb()
    yield r
    await r.flushdb()
    await r.aclose()


@pytest.mark.redis
async def test_the_rate_limit_holds_across_worker_processes(shared_redis):
    """Two handlers - two worker processes - with one limit: 4/s together.
    It was per process: with N workers the API saw N times the limit."""
    first, second = HttpHandler(), HttpHandler()
    first.attach_redis(shared_redis)
    second.attach_redis(shared_redis)
    loop = asyncio.get_running_loop()
    starts = []

    async def call(handler):
        await handler._apply_rate_limit(_rate_task("shared-api"))
        starts.append(loop.time())
    t0 = loop.time()
    await asyncio.gather(*(call(first if i % 2 else second) for i in range(8)))
    # each start has its own slot, 1/4 s after the one before: the k-th start is
    # never earlier than k/4 s (a late wake-up only delays - so no lower bound on
    # a single gap: one late, the next on time, and that gap is short; it was
    # asserted and failed under parallel load)
    for k, start in enumerate(sorted(starts)):
        assert start - t0 >= k * 0.24, (k, start - t0)
    assert await shared_redis.exists("gleitzeit:ratelimit:shared-api")


@pytest.mark.redis
async def test_different_keys_do_not_wait_for_each_other(shared_redis):
    handler = HttpHandler()
    handler.attach_redis(shared_redis)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    await asyncio.gather(*(handler._apply_rate_limit(_rate_task(f"api-{i}", rate=1)) for i in range(5)))
    assert loop.time() - t0 < 2.0               # waiting for each other (1/s): at least 4 s


async def test_without_redis_the_limit_is_per_process():
    class Broken:
        async def eval(self, *args):
            raise ConnectionError("Redis is down")
    handler = HttpHandler()
    handler.attach_redis(Broken())
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    for _ in range(3):
        await handler._apply_rate_limit(_rate_task("down", rate=5))
    assert loop.time() - t0 >= 2 * 0.19                         # still limited - in this process
    assert handler._shared_limit_failed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type,body,response_type,expected", [
    ("", b"", "auto", ""),                                        # an empty body of no type (e.g. a 401)
    ("application/octet-stream", b"plain words", "auto", "plain words"),
    ("image/png", b"\x89PNG\r\n\x1a\n\xff", "auto", {"base64": "iVBORw0KGgr/", "size": 9, "content_type": "image/png"}),
    ("application/octet-stream", b"abc", "binary", {"base64": "YWJj", "size": 3, "content_type": "application/octet-stream"}),
])
async def test_a_body_that_is_not_json_or_text_is_still_a_storable_result(content_type, body, response_type, expected):
    """Bytes are no result (it is stored as JSON): text when they are text, else base64."""
    import json
    from unittest.mock import AsyncMock, MagicMock
    from gleitzeit.core.models import Task
    from gleitzeit.handlers.http import HttpHandler
    response = MagicMock()
    response.headers = {"Content-Type": content_type} if content_type else {}
    response.read = AsyncMock(return_value=body)
    task = Task(id="t", workflow_id="w", name="t", protocol="http/v1", method="http/get",
                params={"url": "http://x", "response_type": response_type})
    result = await HttpHandler({})._parse_response(response, task)
    assert result == expected
    json.dumps(result)



# --------------------------------------------------------------------------- other hosts, redirects, body sizes

@pytest.mark.asyncio
async def test_an_api_key_is_not_sent_to_another_origin_and_bodies_are_capped():
    """An `api_key` header went on to wherever a redirect pointed (aiohttp drops
    only `Authorization`); cookies were shared by every run; a body was read
    whole, however large."""
    from aiohttp import web
    seen = {}

    async def elsewhere(request):
        seen["elsewhere"] = request.headers.get("X-Key")
        seen["cookie"] = request.headers.get("Cookie")
        return web.json_response({"ok": True})

    async def big(request):
        return web.Response(body=b"x" * (2 * 1024 * 1024), content_type="application/octet-stream")

    other = web.Application()
    other.router.add_get("/", elsewhere)
    other_runner = web.AppRunner(other)
    await other_runner.setup()
    other_site = web.TCPSite(other_runner, "127.0.0.1", 0)
    await other_site.start()
    other_port = other_site._server.sockets[0].getsockname()[1]

    async def start(request):
        seen["start"] = request.headers.get("X-Key")
        raise web.HTTPFound(f"http://127.0.0.1:{other_port}/", headers={"Set-Cookie": "session=abc"})

    async def same(request):
        seen["same"] = request.headers.get("X-Key")
        raise web.HTTPFound("/ok")

    async def ok(request):
        seen["ok"] = request.headers.get("X-Key")
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_get("/start", start)
    app.router.add_get("/same", same)
    app.router.add_get("/ok", ok)
    app.router.add_get("/big", big)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    def task(path, **params):
        return Task(id="t", workflow_id="w", name="t", type="http", protocol="http/v1", method="http/get",
                    params={"url": f"http://127.0.0.1:{port}{path}", **params}, config={})
    auth = {"auth": {"type": "api_key", "key": "secret", "header_name": "X-Key"}}
    handler = HttpHandler(config={"max_response_mb": 1})
    try:
        crossed = await handler.execute(task("/start", **auth))
        kept = await handler.execute(task("/same", **auth))
        capped = await handler.execute(task("/big"))
    finally:
        if handler._session:
            await handler._session.close()
        await runner.cleanup()
        await other_runner.cleanup()
    assert crossed.status == TaskStatus.COMPLETED and seen["start"] == "secret"
    assert seen["elsewhere"] is None                                # not sent to another origin
    assert seen["cookie"] is None                                   # no cookie carried along
    assert kept.status == TaskStatus.COMPLETED and seen["same"] == seen["ok"] == "secret"   # same origin: kept
    assert capped.status == TaskStatus.FAILED and "max_response_mb" in capped.error


@pytest.mark.asyncio
async def test_hosts_http_tasks_may_call_are_configurable():
    """S5 / SSRF: off by default (a local server is reachable); with
    handlers.http allow_hosts / deny_hosts / deny_private a task - or a
    redirect it follows, or a name that resolves inward - is refused."""
    from aiohttp import web

    async def ok(request):
        return web.json_response({"ok": True})

    async def away(request):
        raise web.HTTPFound(f"http://localhost:{request.url.port}/ok")      # another host name

    app = web.Application()
    app.router.add_get("/ok", ok)
    app.router.add_get("/away", away)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    async def call(config, url):
        handler = HttpHandler(config=config)
        try:
            return await handler.execute(Task(id="t", workflow_id="w", name="t", type="http", protocol="http/v1",
                                              method="http/get", params={"url": url}, config={}))
        finally:
            if handler._session:
                await handler._session.close()
    try:
        assert (await call({}, f"http://127.0.0.1:{port}/ok")).status == TaskStatus.COMPLETED   # default: open
        private = await call({"deny_private": True}, f"http://127.0.0.1:{port}/ok")
        by_name = await call({"deny_private": True}, f"http://localhost:{port}/ok")          # resolved inward
        allowed = await call({"allow_hosts": ["127.0.0.1"]}, f"http://127.0.0.1:{port}/ok")
        redirected = await call({"allow_hosts": ["127.0.0.1"]}, f"http://127.0.0.1:{port}/away")
        denied = await call({"deny_hosts": ["127.*"]}, f"http://127.0.0.1:{port}/ok")
    finally:
        await runner.cleanup()
    assert private.status == TaskStatus.FAILED and "not public" in private.error
    assert by_name.status == TaskStatus.FAILED and "public address" in by_name.error
    assert allowed.status == TaskStatus.COMPLETED
    assert redirected.status == TaskStatus.FAILED and "not in handlers.http allow_hosts" in redirected.error
    assert denied.status == TaskStatus.FAILED and "deny_hosts" in denied.error
