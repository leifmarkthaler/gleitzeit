"""
Test Ollama handler functionality.
"""

import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch, Mock
import json

from gleitzeit.handlers.ollama import OllamaHandler
from gleitzeit.core.models import Task, TaskStatus
from gleitzeit.core.errors import GleitzeitError, ErrorCode


@pytest.fixture
def ollama_handler():
    """Create Ollama handler instance"""
    config = {
        'base_url': 'http://localhost:11434',
        'timeout': 30,
        'default_model': 'llama2'
    }
    return OllamaHandler(config)


@pytest.fixture
def sample_task():
    """Create sample task for testing"""
    return Task(
        id='test-task-1',
        workflow_id='test-workflow-1',
        name='test-ollama-task',
        protocol='ollama/v1',
        method='ollama/generate',
        params={
            'prompt': 'Hello, how are you?',
            'model': 'llama2'
        }
    )


class TestOllamaHandler:
    """Test Ollama handler functionality"""

    def test_capabilities(self):
        """Test handler capabilities"""
        caps = OllamaHandler.get_capabilities()

        assert caps['protocol'] == 'ollama/v1'
        assert 'ollama' in caps['task_types']
        assert 'llm' in caps['task_types']

        # Check methods
        assert 'ollama/generate' in caps['methods']
        assert 'ollama/chat' in caps['methods']
        assert 'ollama/embeddings' in caps['methods']
        assert 'ollama/list_models' in caps['methods']
        assert 'ollama/pull_model' in caps['methods']

    @pytest.mark.asyncio
    async def test_generate_success(self, ollama_handler, sample_task):
        """Test successful text generation"""
        mock_response = {
            'response': 'I am doing well, thank you!',
            'model': 'llama2',
            'created_at': '2024-01-01T00:00:00Z',
            'total_duration': 1000000000,
            'eval_count': 10
        }

        with patch('aiohttp.ClientSession') as mock_session_class:
            # Set up the mock response
            mock_resp = AsyncMock()
            mock_resp.status = 200
            mock_resp.json = AsyncMock(return_value=mock_response)

            # Set up the mock post context manager
            mock_post_cm = AsyncMock()
            mock_post_cm.__aenter__ = AsyncMock(return_value=mock_resp)
            mock_post_cm.__aexit__ = AsyncMock(return_value=None)

            # Set up the mock session
            mock_session = AsyncMock()
            mock_session.post = Mock(return_value=mock_post_cm)

            # Set up the ClientSession context manager
            mock_session_cm = AsyncMock()
            mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_cm.__aexit__ = AsyncMock(return_value=None)
            mock_session_class.return_value = mock_session_cm

            result = await ollama_handler.execute(sample_task)

            assert result.status == TaskStatus.COMPLETED
            assert result.result['response'] == 'I am doing well, thank you!'
            assert result.result['model'] == 'llama2'
            assert result.error is None

    @pytest.mark.asyncio
    async def test_chat_completion(self, ollama_handler):
        """Test chat completion"""
        task = Task(
            id='test-task-2',
            workflow_id='test-workflow-1',
            name='test-chat',
            protocol='ollama/v1',
            method='ollama/chat',
            params={
                'messages': [
                    {'role': 'user', 'content': 'Hello!'},
                    {'role': 'assistant', 'content': 'Hi there!'},
                    {'role': 'user', 'content': 'How are you?'}
                ],
                'model': 'llama2'
            }
        )

        mock_response = {
            'message': {
                'role': 'assistant',
                'content': 'I am doing great, thanks for asking!'
            },
            'model': 'llama2',
            'created_at': '2024-01-01T00:00:00Z',
            'total_duration': 2000000000
        }

        with patch('aiohttp.ClientSession') as mock_session_class:
            # Set up the mock response
            mock_resp = AsyncMock()
            mock_resp.status = 200
            mock_resp.json = AsyncMock(return_value=mock_response)

            # Set up the mock post context manager
            mock_post_cm = AsyncMock()
            mock_post_cm.__aenter__ = AsyncMock(return_value=mock_resp)
            mock_post_cm.__aexit__ = AsyncMock(return_value=None)

            # Set up the mock session
            mock_session = AsyncMock()
            mock_session.post = Mock(return_value=mock_post_cm)

            # Set up the ClientSession context manager
            mock_session_cm = AsyncMock()
            mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_cm.__aexit__ = AsyncMock(return_value=None)
            mock_session_class.return_value = mock_session_cm

            result = await ollama_handler.execute(task)

            assert result.status == TaskStatus.COMPLETED
            assert result.result['message']['role'] == 'assistant'
            assert result.result['message']['content'] == 'I am doing great, thanks for asking!'

    @pytest.mark.asyncio
    async def test_embeddings(self, ollama_handler):
        """Test embedding generation"""
        task = Task(
            id='test-task-3',
            workflow_id='test-workflow-1',
            name='test-embeddings',
            protocol='ollama/v1',
            method='ollama/embeddings',
            params={
                'prompt': 'Generate embeddings for this text',
                'model': 'llama2'
            }
        )

        mock_response = {
            'embedding': [0.1, 0.2, 0.3, 0.4, 0.5],
            'model': 'llama2'
        }

        with patch('aiohttp.ClientSession') as mock_session_class:
            # Set up the mock response
            mock_resp = AsyncMock()
            mock_resp.status = 200
            mock_resp.json = AsyncMock(return_value=mock_response)

            # Set up the mock post context manager
            mock_post_cm = AsyncMock()
            mock_post_cm.__aenter__ = AsyncMock(return_value=mock_resp)
            mock_post_cm.__aexit__ = AsyncMock(return_value=None)

            # Set up the mock session
            mock_session = AsyncMock()
            mock_session.post = Mock(return_value=mock_post_cm)

            # Set up the ClientSession context manager
            mock_session_cm = AsyncMock()
            mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_cm.__aexit__ = AsyncMock(return_value=None)
            mock_session_class.return_value = mock_session_cm

            result = await ollama_handler.execute(task)

            assert result.status == TaskStatus.COMPLETED
            assert result.result['embedding'] == [0.1, 0.2, 0.3, 0.4, 0.5]
            assert result.result['model'] == 'llama2'

    @pytest.mark.asyncio
    async def test_list_models(self, ollama_handler):
        """Test listing available models"""
        task = Task(
            id='test-task-4',
            workflow_id='test-workflow-1',
            name='test-list-models',
            protocol='ollama/v1',
            method='ollama/list_models',
            params={}
        )

        mock_response = {
            'models': [
                {
                    'name': 'llama2:latest',
                    'modified_at': '2024-01-01T00:00:00Z',
                    'size': 3825819519
                },
                {
                    'name': 'codellama:latest',
                    'modified_at': '2024-01-01T00:00:00Z',
                    'size': 4825819519
                }
            ]
        }

        with patch('aiohttp.ClientSession') as mock_session_class:
            # Set up the mock response
            mock_resp = AsyncMock()
            mock_resp.status = 200
            mock_resp.json = AsyncMock(return_value=mock_response)

            # Set up the mock get context manager
            mock_get_cm = AsyncMock()
            mock_get_cm.__aenter__ = AsyncMock(return_value=mock_resp)
            mock_get_cm.__aexit__ = AsyncMock(return_value=None)

            # Set up the mock session
            mock_session = AsyncMock()
            mock_session.get = Mock(return_value=mock_get_cm)

            # Set up the ClientSession context manager
            mock_session_cm = AsyncMock()
            mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_cm.__aexit__ = AsyncMock(return_value=None)
            mock_session_class.return_value = mock_session_cm

            result = await ollama_handler.execute(task)

            assert result.status == TaskStatus.COMPLETED
            assert len(result.result) == 2
            assert result.result[0]['name'] == 'llama2:latest'
            assert result.result[1]['name'] == 'codellama:latest'

    @pytest.mark.asyncio
    async def test_api_error_handling(self, ollama_handler, sample_task):
        """Test API error handling"""
        with patch('aiohttp.ClientSession') as mock_session_class:
            # Set up the mock response
            mock_resp = AsyncMock()
            mock_resp.status = 500
            mock_resp.text = AsyncMock(return_value='Internal Server Error')

            # Set up the mock post context manager
            mock_post_cm = AsyncMock()
            mock_post_cm.__aenter__ = AsyncMock(return_value=mock_resp)
            mock_post_cm.__aexit__ = AsyncMock(return_value=None)

            # Set up the mock session
            mock_session = AsyncMock()
            mock_session.post = Mock(return_value=mock_post_cm)

            # Set up the ClientSession context manager
            mock_session_cm = AsyncMock()
            mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_cm.__aexit__ = AsyncMock(return_value=None)
            mock_session_class.return_value = mock_session_cm

            result = await ollama_handler.execute(sample_task)

            assert result.status == TaskStatus.FAILED
            assert 'Ollama API error' in result.error
            assert result.metadata['error_code'] == ErrorCode.PROVIDER_ERROR.value

    @pytest.mark.asyncio
    async def test_connection_error(self, ollama_handler, sample_task):
        """Test connection error handling"""
        import aiohttp

        with patch('aiohttp.ClientSession') as mock_session_class:
            # Set up to raise ClientError when entering the post context manager
            mock_post_cm = AsyncMock()
            mock_post_cm.__aenter__.side_effect = aiohttp.ClientError('Connection refused')
            mock_post_cm.__aexit__ = AsyncMock(return_value=None)

            # Set up the mock session
            mock_session = AsyncMock()
            mock_session.post = Mock(return_value=mock_post_cm)

            # Set up the ClientSession context manager
            mock_session_cm = AsyncMock()
            mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_cm.__aexit__ = AsyncMock(return_value=None)
            mock_session_class.return_value = mock_session_cm

            result = await ollama_handler.execute(sample_task)

            assert result.status == TaskStatus.FAILED
            assert 'Failed to connect to Ollama server' in result.error

    @pytest.mark.asyncio
    async def test_timeout_handling(self, ollama_handler, sample_task):
        """Test timeout handling"""
        sample_task.timeout = 0.001  # Very short timeout

        with patch('aiohttp.ClientSession') as mock_session_class:
            # Set up the mock response to raise TimeoutError
            mock_resp = AsyncMock()
            mock_resp.status = 200
            mock_resp.json = AsyncMock(side_effect=asyncio.TimeoutError())

            # Set up the mock post context manager
            mock_post_cm = AsyncMock()
            mock_post_cm.__aenter__ = AsyncMock(return_value=mock_resp)
            mock_post_cm.__aexit__ = AsyncMock(return_value=None)

            # Set up the mock session
            mock_session = AsyncMock()
            mock_session.post = Mock(return_value=mock_post_cm)

            # Set up the ClientSession context manager
            mock_session_cm = AsyncMock()
            mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_cm.__aexit__ = AsyncMock(return_value=None)
            mock_session_class.return_value = mock_session_cm

            result = await ollama_handler.execute(sample_task)

            assert result.status == TaskStatus.FAILED
            # Could be either timeout from aiohttp or our handler
            assert 'timeout' in result.error.lower() or 'timed out' in result.error.lower()

    @pytest.mark.asyncio
    async def test_stream_generation(self, ollama_handler):
        """Test streaming text generation"""
        task = Task(
            id='test-task-5',
            workflow_id='test-workflow-1',
            name='test-stream',
            protocol='ollama/v1',
            method='ollama/generate',
            params={
                'prompt': 'Tell me a story',
                'model': 'llama2',
                'stream': True
            }
        )

        # Simulate streaming response
        stream_data = [
            json.dumps({'response': 'Once ', 'done': False}).encode() + b'\n',
            json.dumps({'response': 'upon ', 'done': False}).encode() + b'\n',
            json.dumps({'response': 'a time...', 'done': True, 'total_duration': 1000000000}).encode() + b'\n'
        ]

        with patch('aiohttp.ClientSession') as mock_session_class:
            # Set up the mock response
            mock_resp = AsyncMock()
            mock_resp.status = 200

            # Create async generator for streaming
            async def async_gen():
                for item in stream_data:
                    yield item

            mock_resp.content = async_gen()

            # Set up the mock post context manager
            mock_post_cm = AsyncMock()
            mock_post_cm.__aenter__ = AsyncMock(return_value=mock_resp)
            mock_post_cm.__aexit__ = AsyncMock(return_value=None)

            # Set up the mock session
            mock_session = AsyncMock()
            mock_session.post = Mock(return_value=mock_post_cm)

            # Set up the ClientSession context manager
            mock_session_cm = AsyncMock()
            mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_cm.__aexit__ = AsyncMock(return_value=None)
            mock_session_class.return_value = mock_session_cm

            result = await ollama_handler.execute(task)

            assert result.status == TaskStatus.COMPLETED
            assert result.result['response'] == 'Once upon a time...'
            assert result.result['total_duration'] == 1000000000

    @pytest.mark.asyncio
    async def test_invalid_message_format(self, ollama_handler):
        """Test validation of message format for chat"""
        task = Task(
            id='test-task-6',
            workflow_id='test-workflow-1',
            name='test-invalid-chat',
            protocol='ollama/v1',
            method='ollama/chat',
            params={
                'messages': 'invalid',  # Should be a list
                'model': 'llama2'
            }
        )

        result = await ollama_handler.execute(task)

        assert result.status == TaskStatus.FAILED
        assert 'Messages must be a list' in result.error

    @pytest.mark.asyncio
    async def test_missing_required_params(self, ollama_handler):
        """Test validation of required parameters"""
        task = Task(
            id='test-task-7',
            workflow_id='test-workflow-1',
            name='test-missing-params',
            protocol='ollama/v1',
            method='ollama/generate',
            params={}  # Missing 'prompt' and 'model'
        )

        result = await ollama_handler.execute(task)

        assert result.status == TaskStatus.FAILED
        assert 'Missing required parameter' in result.error
        assert result.metadata['error_code'] == ErrorCode.INVALID_PARAMS.value


if __name__ == '__main__':
    pytest.main([__file__, '-v'])

@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["ollama", "vllm"])
async def test_an_open_circuit_fails_the_task_with_a_retryable_code(protocol):
    """It built a TaskResult without the task id (a validation error was raised
    instead of a failed task)."""
    from gleitzeit.handlers.vllm import VllmHandler
    handler = (OllamaHandler if protocol == "ollama" else VllmHandler)({'base_url': 'http://localhost:1'})
    task = Task(id='t-open', workflow_id='wf', name='ask', protocol=f'{protocol}/v1',
                method='ollama/generate' if protocol == 'ollama' else 'vllm/completions',
                params={'prompt': 'hi', 'model': 'm'})
    with patch.object(handler.circuit_breaker, 'is_open', return_value=True):
        result = await handler.execute(task)
    assert result.status == TaskStatus.FAILED and result.task_id == 't-open'
    assert result.error.startswith("[PROVIDER_NOT_AVAILABLE]") and "circuit breaker open" in result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("method,extra", [("ollama/generate", {"prompt": "hi"}),
                                          ("ollama/chat", {"messages": [{"role": "user", "content": "hi"}]})])
async def test_format_is_passed_to_ollama(method, extra):
    """format: "json" (or a schema) makes the model answer valid JSON - e.g. an agent's actions."""
    handler = OllamaHandler({'base_url': 'http://localhost:11434'})
    task = Task(id='t-json', workflow_id='wf', name='ask', protocol='ollama/v1', method=method,
                params={'model': 'm', 'format': 'json', **extra})
    resp = AsyncMock(status=200, json=AsyncMock(return_value={'response': '{}', 'message': {'content': '{}'}}))
    post = AsyncMock(__aenter__=AsyncMock(return_value=resp), __aexit__=AsyncMock(return_value=None))
    session = AsyncMock(post=Mock(return_value=post))
    with patch('aiohttp.ClientSession') as session_class:
        session_class.return_value = AsyncMock(__aenter__=AsyncMock(return_value=session),
                                               __aexit__=AsyncMock(return_value=None))
        result = await handler.execute(task)
    assert result.status == TaskStatus.COMPLETED, result.error
    assert _model_call(session).kwargs["json"]["format"] == "json"


@pytest.mark.asyncio
async def test_tools_are_passed_to_ollama_chat():
    handler = OllamaHandler({'base_url': 'http://localhost:11434'})
    tools = [{"type": "function", "function": {"name": "calc", "parameters": {"type": "object"}}}]
    task = Task(id='t-tools', workflow_id='wf', name='ask', protocol='ollama/v1', method='ollama/chat',
                params={'model': 'm', 'messages': [{'role': 'user', 'content': 'hi'}], 'tools': tools})
    message = {'role': 'assistant', 'content': '', 'tool_calls': [{'function': {'name': 'calc', 'arguments': {}}}]}
    resp = AsyncMock(status=200, json=AsyncMock(return_value={'message': message}))
    post = AsyncMock(__aenter__=AsyncMock(return_value=resp), __aexit__=AsyncMock(return_value=None))
    session = AsyncMock(post=Mock(return_value=post))
    with patch('aiohttp.ClientSession') as session_class:
        session_class.return_value = AsyncMock(__aenter__=AsyncMock(return_value=session),
                                               __aexit__=AsyncMock(return_value=None))
        result = await handler.execute(task)
    assert _model_call(session).kwargs["json"]["tools"] == tools
    assert result.result["message"]["tool_calls"][0]["function"]["name"] == "calc"     # passed back as is


def _model_call(session):
    """The POST to /api/generate or /api/chat - not the provenance lookup (/api/show) after it."""
    return next(c for c in session.post.call_args_list if str(c.args[0]).endswith(("/api/generate", "/api/chat")))


def _post_returning(payload):
    resp = AsyncMock(status=200, json=AsyncMock(return_value=payload))
    post = AsyncMock(__aenter__=AsyncMock(return_value=resp), __aexit__=AsyncMock(return_value=None))
    session = AsyncMock(post=Mock(return_value=post))
    return AsyncMock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=None))


@pytest.mark.asyncio
async def test_every_llm_result_has_the_text_in_response():
    """generate had .response, chat only .message - now every LLM handler's
    result has the text in .response (ollama, vllm, openai)."""
    from gleitzeit.handlers.vllm import VllmHandler
    cases = [
        (OllamaHandler({'base_url': 'http://o'}), 'ollama/v1', 'ollama/chat',
         {'messages': [{'role': 'user', 'content': 'hi'}]}, {'message': {'role': 'assistant', 'content': 'Hello!'}}),
        (VllmHandler({'base_url': 'http://v'}), 'vllm/v1', 'vllm/chat',
         {'messages': [{'role': 'user', 'content': 'hi'}]},
         {'choices': [{'message': {'role': 'assistant', 'content': 'Hello!'}}]}),
        (VllmHandler({'base_url': 'http://v'}), 'vllm/v1', 'vllm/completions', {'prompt': 'hi'},
         {'choices': [{'text': 'Hello!'}]}),
    ]
    for handler, protocol, method, params, payload in cases:
        task = Task(id='t', workflow_id='wf', name='ask', protocol=protocol, method=method,
                    params={'model': 'm', **params})
        with patch('aiohttp.ClientSession') as session_class:
            session_class.return_value = _post_returning(payload)
            result = await handler.execute(task)
        assert result.status == TaskStatus.COMPLETED, (method, result.error)
        assert result.result['response'] == 'Hello!', method


# ---------------------------------------------------------------- which model exactly answered

def _get_post_session(tags, show):
    """A session whose GET /api/tags and POST /api/show answer as given."""
    def response(payload, status=200):
        r = AsyncMock(status=status, json=AsyncMock(return_value=payload))
        return AsyncMock(__aenter__=AsyncMock(return_value=r), __aexit__=AsyncMock(return_value=None))
    session = Mock(get=Mock(side_effect=lambda *a, **k: response(tags)),
                   post=Mock(side_effect=lambda *a, **k: response(show)))
    return AsyncMock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=None))


@pytest.mark.asyncio
async def test_provenance_names_digest_defaults_details_and_the_options_sent():
    from gleitzeit.handlers.ollama import _parameters
    handler = OllamaHandler({'base_url': 'http://o'})
    tags = {'models': [{'name': 'qwen:4b', 'digest': 'sha-abc'}]}
    show = {'parameters': 'temperature 1\ntop_k 20\nstop "<a>"\nstop "<b>"',
            'details': {'family': 'qwen', 'parameter_size': '4B', 'quantization_level': 'Q4'}}
    with patch('aiohttp.ClientSession') as session_class:
        session_class.return_value = _get_post_session(tags, show)
        first = await handler._provenance('qwen:4b', {'temperature': 0})
        again = await handler._provenance('qwen:4b', {'seed': 7})     # cached: no second lookup
    assert first == {'model_digest': 'sha-abc', 'options': {'temperature': 0},
                     'model_parameters': {'temperature': 1, 'top_k': 20, 'stop': ['<a>', '<b>']},
                     'model_details': {'family': 'qwen', 'parameter_size': '4B', 'quantization_level': 'Q4'}}
    assert again['options'] == {'seed': 7} and again['model_digest'] == 'sha-abc'
    assert session_class.call_count == 1
    assert _parameters(None) is None and _parameters('num_ctx 4096') == {'num_ctx': 4096}


@pytest.mark.asyncio
@pytest.mark.parametrize('method, params', [
    ('ollama/generate', {'prompt': 'hi'}),
    ('ollama/chat', {'messages': [{'role': 'user', 'content': 'hi'}]}),
])
async def test_generate_and_chat_results_carry_the_provenance(method, params):
    handler = OllamaHandler({'base_url': 'http://o'})
    handler._provenance = AsyncMock(return_value={'model_digest': 'sha-abc', 'options': {'temperature': 0},
                                                   'model_parameters': {'temperature': 1}, 'model_details': None})
    task = Task(id='t', workflow_id='wf', name='ask', protocol='ollama/v1', method=method,
                params={'model': 'm', 'options': {'temperature': 0}, **params})
    payload = {'response': 'Hello!', 'message': {'role': 'assistant', 'content': 'Hello!'}}
    with patch('aiohttp.ClientSession') as session_class:
        session_class.return_value = _post_returning(payload)
        result = await handler.execute(task)
    assert result.status == TaskStatus.COMPLETED, result.error
    assert result.result['model_digest'] == 'sha-abc' and result.result['options'] == {'temperature': 0}
    handler._provenance.assert_awaited_once_with('m', {'temperature': 0})
