"""
Ollama LLM handler for Gleitzeit.

Provides integration with Ollama for local LLM inference.
Supports text generation, embeddings, and chat completions.
"""

import asyncio
import aiohttp
import json
from typing import Dict, Any, Optional, List
import logging

from .base import BaseHandler
from .registry import HandlerRegistry
from ..core.models import Task, TaskResult, TaskStatus
from ..core.errors import GleitzeitError, ErrorCode
from ..core import decision_answer
from ..core.concurrency import Slots
from ..core.circuit_breaker import CircuitBreaker, CircuitBreakerConfig, CircuitOpenError

logger = logging.getLogger(__name__)


def _failure(task: Task, exc) -> Dict[str, Any]:
    """A decision's model call (answer_evidence set) that failed: what happened, for its attempt
    record (core/decision_answer.failure). Nothing for an ordinary call."""
    if 'answer_evidence' not in task.params:
        return {}
    return {'failure': decision_answer.failure(exc, decision_answer.PHASE.get())}


@HandlerRegistry.register
class OllamaHandler(BaseHandler):
    """
    Execute LLM tasks using Ollama.

    This handler:
    - Connects to local or remote Ollama instances
    - Supports text generation and chat completions
    - Handles streaming and non-streaming responses
    - Provides model management capabilities
    """

    def replay_defaults(self):
        spec = {"model": self.default_model}
        if self.default_options:
            spec["options"] = self.default_options
        return {"if_unset": spec}

    @classmethod
    def get_capabilities(cls) -> Dict[str, Any]:
        """Get Ollama handler capabilities"""
        return {
            'protocol': 'ollama/v1',
            'task_types': ['ollama', 'llm'],
            'methods': {
                'ollama/generate': {
                    'description': 'Generate text from a prompt',
                    'required': ['prompt', 'model'],
                    # answer_evidence: set by gz.model_decision on its model call (core/decision_answer.py)
                    'optional': ['options', 'system', 'template', 'context', 'stream', 'raw', 'think', 'format', 'images',
                                 'answer_evidence']
                },
                'ollama/chat': {
                    'description': 'Chat completion with conversation history',
                    'required': ['messages', 'model'],
                    'optional': ['options', 'template', 'stream', 'think', 'format', 'tools', 'images']
                },
                'ollama/embeddings': {
                    'description': 'Embeddings: `input` - one text or a list, one call (/api/embed); '
                                   'or `prompt` - one text (/api/embeddings, not normalised)',
                    'required': ['model'],
                    'optional': ['prompt', 'input', 'options', 'truncate', 'keep_alive']
                },
                'ollama/list_models': {
                    'description': 'List available models',
                    'required': [],
                    'optional': []
                },
                'ollama/pull_model': {
                    'description': 'Pull a model from Ollama registry',
                    'required': ['model'],
                    'optional': ['stream']
                }
            }
        }

    def __init__(self, config: Dict[str, Any] = None):
        """
        Initialize Ollama handler.

        Config options:
            - base_url: Ollama server URL (default: http://localhost:11434)
            - timeout: Request timeout in seconds (default: 300)
            - default_model: Default model to use if not specified
            - default_options: Default generation options
            - circuit_breaker: Circuit breaker configuration
        """
        super().__init__(config)
        self.base_url = self.config.get('base_url', 'http://localhost:11434')
        self.timeout = self.config.get('timeout', 300)
        self.default_model = self.config.get('default_model', 'llama2')
        self.default_options = self.config.get('default_options', {})
        # How many requests this Ollama gets at once - across all workers (core/concurrency.py);
        # unset: no limit. The others wait in Gleitzeit (status queued) - their timeout starts
        # when Ollama takes them, not while they wait in its queue.
        self.max_concurrent = self.config.get('max_concurrent')
        self.slots = Slots()

        # Initialize circuit breaker for Ollama service
        circuit_config = self.config.get('circuit_breaker', {})
        self.circuit_breaker = CircuitBreaker(
            name=f"ollama_{self.base_url}",
            config=CircuitBreakerConfig(
                failure_threshold=circuit_config.get('failure_threshold', 5),
                success_threshold=circuit_config.get('success_threshold', 2),
                reset_timeout=circuit_config.get('reset_timeout', 60),
                half_open_max_calls=circuit_config.get('half_open_max_calls', 3),
                # Connection errors and server errors open it - not timeouts: a busy
                # Ollama (requests waiting in its queue) is slow, not down; counting
                # them made a busy local model look failed (every task refused at once)
                failure_exceptions=(aiohttp.ClientError, Exception),
                exclude_exceptions=(asyncio.TimeoutError,)
            )
        )

    def attach_redis(self, redis) -> None:
        """The worker's Redis: max_concurrent holds across all workers."""
        self.slots.attach_redis(redis)

    async def execute(self, task: Task) -> TaskResult:
        """Execute Ollama task"""
        start_time = asyncio.get_event_loop().time()
        metric_start = None
        # how far the call got (core/decision_answer.failure) - for a decision's model call only
        phase = decision_answer.PHASE.set("before")

        try:
            # Check circuit breaker first - fail fast if service is down
            if self.circuit_breaker.is_open():
                logger.warning(f"Circuit breaker OPEN for Ollama at {self.base_url}")
                # (a TaskResult built here lacked the task id - it raised instead of failing the task)
                return self.create_result(
                    task=task,
                    status=TaskStatus.FAILED,
                    error=f"[PROVIDER_NOT_AVAILABLE] Ollama service at {self.base_url} is currently "
                          f"unavailable (circuit breaker open)",
                    metadata={
                        'circuit_breaker_state': 'open',
                        'circuit_breaker_stats': self.circuit_breaker.get_status(),
                        **_failure(task, GleitzeitError("circuit breaker open",
                                                        code=ErrorCode.PROVIDER_NOT_AVAILABLE)),
                    }
                )

            # Record metrics if available
            if self.metrics:
                metric_start = await self.metrics.record_task_start()

            # Validate task
            await self.validate(task)

            # Execute based on method - a model call waits for a free slot first
            if task.method in ('ollama/generate', 'ollama/chat', 'ollama/embeddings'):
                async with self.slots.slot(self.base_url, self.max_concurrent, task, task.timeout or self.timeout):
                    if task.method == 'ollama/generate':
                        result = await self._generate(task)
                    elif task.method == 'ollama/chat':
                        result = await self._chat(task)
                        # the text in .response, as for generate and every other LLM handler
                        result.setdefault('response', (result.get('message') or {}).get('content') or '')
                    else:
                        result = await self._embeddings(task)
                if task.method in ('ollama/generate', 'ollama/chat'):
                    # which model exactly answered, with which settings - for a
                    # record that can be re-run: the model's digest, the options
                    # this request sent, the model's own defaults for the rest
                    result.update(await self._provenance(result.get('model') or task.params.get('model'),
                                                         task.params.get('options', self.default_options)))
            elif task.method == 'ollama/list_models':
                result = await self._list_models(task)
            elif task.method == 'ollama/pull_model':
                result = await self._pull_model(task)
            else:
                raise GleitzeitError(
                    f"Unknown method: {task.method}",
                    code=ErrorCode.METHOD_NOT_SUPPORTED,
                    data={'task_id': task.id, 'method': task.method}
                )

            # Record success metrics
            if self.metrics:
                await self.metrics.record_task_end(metric_start, success=True)

            return self.create_result(
                task=task,
                status=TaskStatus.COMPLETED,
                result=result,
                duration_seconds=asyncio.get_event_loop().time() - start_time
            )

        except asyncio.TimeoutError:
            # Record failure metrics
            if self.metrics and metric_start is not None:
                await self.metrics.record_task_end(metric_start, success=False)

            return self.create_result(
                task=task,
                status=TaskStatus.FAILED,
                error=f"Task timed out after {task.timeout or self.timeout}s",
                duration_seconds=asyncio.get_event_loop().time() - start_time,
                **({'metadata': _failure(task, asyncio.TimeoutError())} if 'answer_evidence' in task.params else {})
            )

        except GleitzeitError as e:
            # Record failure metrics
            if self.metrics and metric_start is not None:
                await self.metrics.record_task_end(metric_start, success=False, error=e)

            return self.create_result(
                task=task,
                status=TaskStatus.FAILED,
                error=str(e),
                metadata={'error_code': e.code.value, 'error_data': e.data, **_failure(task, e)},
                duration_seconds=asyncio.get_event_loop().time() - start_time
            )

        except Exception as e:
            # Record failure metrics
            if self.metrics and metric_start is not None:
                await self.metrics.record_task_end(metric_start, success=False, error=e)

            logger.error(f"Ollama execution failed: {e}", exc_info=True)
            return self.create_result(
                task=task,
                status=TaskStatus.FAILED,
                error=str(e),
                metadata={'error_type': type(e).__name__, **_failure(task, e)},
                duration_seconds=asyncio.get_event_loop().time() - start_time
            )
        finally:
            decision_answer.PHASE.reset(phase)

    async def _generate(self, task: Task) -> Dict[str, Any]:
        """Generate text from prompt"""
        prompt = task.params['prompt']
        model = task.params.get('model', self.default_model)
        options = task.params.get('options', self.default_options)
        system = task.params.get('system')
        template = task.params.get('template')
        context = task.params.get('context')
        stream = task.params.get('stream', False)
        raw = task.params.get('raw', False)
        # a decision's model call (gz.model_decision): the visible content is kept as delivered
        evidence = 'answer_evidence' in task.params
        if evidence and task.params['answer_evidence'] != decision_answer.EVIDENCE:
            raise GleitzeitError(f"answer_evidence must be {decision_answer.EVIDENCE!r}",
                                 code=ErrorCode.TASK_PARAMETER_ERROR)
        if evidence and stream:
            raise GleitzeitError("a decision's model call is not streamed", code=ErrorCode.TASK_PARAMETER_ERROR)

        timeout = task.timeout or self.timeout

        # Build request
        request_data = {
            'model': model,
            'prompt': prompt,
            'options': options,
            'stream': stream
        }
        images = task.params.get('_images')            # images: files of the run (core/files.py)
        if images:
            request_data['images'] = [i['base64'] for i in images]

        if system:
            request_data['system'] = system
        if template:
            request_data['template'] = template
        if context:
            request_data['context'] = context
        if raw:
            request_data['raw'] = raw
        # Reasoning models (qwen3, deepseek-r1, ...): think=False answers directly,
        # which is much faster; unset leaves the model's default
        if task.params.get('think') is not None:
            request_data['think'] = task.params['think']
        # "json" (or a JSON schema): the model's answer is valid JSON; none when it is unset or None
        if task.params.get('format') is not None:
            request_data['format'] = task.params['format']

        # Execute request through circuit breaker
        try:
            return await self.circuit_breaker.call(
                self._make_generate_request,
                request_data,
                model,
                timeout,
                stream,
                evidence
            )
        except CircuitOpenError as e:
            # Circuit is open - fail immediately
            logger.warning(f"Circuit breaker open for Ollama: {e}")
            raise GleitzeitError(
                f"Ollama service unavailable: {e}",
                code=ErrorCode.PROVIDER_NOT_AVAILABLE,
                data={'circuit_breaker': 'open', 'model': model}
            )

    async def _make_generate_request(self, request_data: Dict[str, Any], model: str,
                                    timeout: float, stream: bool, evidence: bool = False) -> Dict[str, Any]:
        """Make the actual HTTP request to Ollama (called through circuit breaker)"""
        # Make request
        async with aiohttp.ClientSession() as session:
            try:
                decision_answer.PHASE.set("sending")
                async with session.post(
                    f"{self.base_url}/api/generate",
                    json=request_data,
                    timeout=aiohttp.ClientTimeout(total=timeout)
                ) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        raise GleitzeitError(
                            f"Ollama API error (status {response.status}): {error_text}",
                            code=ErrorCode.PROVIDER_ERROR,
                            data={'status': response.status, 'model': model}
                        )
                    decision_answer.PHASE.set("replied")

                    if stream:
                        # Collect streamed responses
                        full_response = ""
                        last: Dict[str, Any] = {}
                        async for line in response.content:
                            if line:
                                data = json.loads(line)
                                last = data
                                if 'response' in data:
                                    full_response += data['response']
                                if data.get('done'):
                                    return {
                                        'response': full_response,
                                        'model': model,
                                        'created_at': data.get('created_at'),
                                        'total_duration': data.get('total_duration'),
                                        'load_duration': data.get('load_duration'),
                                        'prompt_eval_count': data.get('prompt_eval_count'),
                                        'eval_count': data.get('eval_count'),
                                        'eval_duration': data.get('eval_duration'),
                                        'completion': _completion(model, data, stream=True, terminal=True),
                                    }
                        # The stream ended without its terminal frame: the task fails - nothing
                        # downstream may take partial text for an answer - and the failure keeps
                        # the incomplete completion's evidence (how much arrived, not the text).
                        # Not retried, as before 0.5.10 (one request); the evidence is in the
                        # error text, which the task and its attempt record keep.
                        evidence = {'response_chars': len(full_response),
                                    'completion': _completion(model, last, stream=True, terminal=False)}
                        raise GleitzeitError(
                            "Ollama's stream ended before its terminal frame - the answer is incomplete "
                            f"and is not passed on; evidence: {json.dumps(evidence, sort_keys=True)}",
                            code=ErrorCode.TASK_RESULT_INVALID, data=evidence)
                    else:
                        # Non-streaming response
                        result = await response.json()
                        out = {
                            'response': result.get('response'),
                            'model': model,
                            'created_at': result.get('created_at'),
                            'total_duration': result.get('total_duration'),
                            'load_duration': result.get('load_duration'),
                            'prompt_eval_count': result.get('prompt_eval_count'),
                            'eval_count': result.get('eval_count'),
                            'eval_duration': result.get('eval_duration'),
                            'completion': _completion(model, result, stream=False, terminal=True),
                        }
                        if evidence:
                            # a decision's call: the visible content as delivered, and the names of
                            # separate reasoning fields (never their values); `response` is the text
                            # only when the content is one
                            seen = decision_answer.visible(result, 'response')
                            out['response'] = seen['text'] if decision_answer.is_text(seen) else None
                            out['visible'] = seen
                            out['withheld'] = decision_answer.withheld(result)
                        return out

            except aiohttp.ClientError as e:
                raise GleitzeitError(
                    f"Failed to connect to Ollama server: {e}",
                    code=ErrorCode.CONNECTION_REFUSED,
                    data={'base_url': self.base_url}
                )

    async def _chat(self, task: Task) -> Dict[str, Any]:
        """Chat completion with conversation history"""
        messages = task.params['messages']
        model = task.params.get('model', self.default_model)
        options = task.params.get('options', self.default_options)
        template = task.params.get('template')
        stream = task.params.get('stream', False)

        timeout = task.timeout or self.timeout

        # Validate messages format
        if not isinstance(messages, list):
            raise GleitzeitError(
                "Messages must be a list of message objects",
                code=ErrorCode.INVALID_PARAMS,
                data={'task_id': task.id}
            )

        for msg in messages:
            if not isinstance(msg, dict) or 'role' not in msg or 'content' not in msg:
                raise GleitzeitError(
                    "Each message must have 'role' and 'content' fields",
                    code=ErrorCode.INVALID_PARAMS,
                    data={'task_id': task.id}
                )

        # images: files of the run (core/files.py) - with the last user message
        images = task.params.get('_images')
        if images:
            messages = [dict(m) for m in messages]
            last = next((m for m in reversed(messages) if m.get('role') == 'user'), None)
            if last is None:
                raise GleitzeitError("images need a user message to go with", code=ErrorCode.INVALID_PARAMS,
                                     data={'task_id': task.id})
            last['images'] = list(last.get('images') or []) + [i['base64'] for i in images]

        # Build request
        request_data = {
            'model': model,
            'messages': messages,
            'options': options,
            'stream': stream
        }

        if template:
            request_data['template'] = template
        if 'think' in task.params:
            request_data['think'] = task.params['think']
        # "json" (or a JSON schema): the model's answer is valid JSON
        if 'format' in task.params:
            request_data['format'] = task.params['format']
        # tool calling: the model may answer with message.tool_calls instead of text
        if task.params.get('tools'):
            request_data['tools'] = task.params['tools']

        # Make request
        async with aiohttp.ClientSession() as session:
            try:
                async with session.post(
                    f"{self.base_url}/api/chat",
                    json=request_data,
                    timeout=aiohttp.ClientTimeout(total=timeout)
                ) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        raise GleitzeitError(
                            f"Ollama API error (status {response.status}): {error_text}",
                            code=ErrorCode.PROVIDER_ERROR,
                            data={'task_id': task.id, 'status': response.status}
                        )

                    if stream:
                        # Collect streamed responses
                        full_response = ""
                        async for line in response.content:
                            if line:
                                data = json.loads(line)
                                if 'message' in data and 'content' in data['message']:
                                    full_response += data['message']['content']
                                if data.get('done'):
                                    return {
                                        'message': {
                                            'role': 'assistant',
                                            'content': full_response
                                        },
                                        'model': model,
                                        'created_at': data.get('created_at'),
                                        'total_duration': data.get('total_duration'),
                                        'load_duration': data.get('load_duration'),
                                        'prompt_eval_count': data.get('prompt_eval_count'),
                                        'eval_count': data.get('eval_count'),
                                        'eval_duration': data.get('eval_duration')
                                    }
                    else:
                        # Non-streaming response
                        result = await response.json()
                        return {
                            'message': result.get('message'),
                            'model': model,
                            'created_at': result.get('created_at'),
                            'total_duration': result.get('total_duration'),
                            'load_duration': result.get('load_duration'),
                            'prompt_eval_count': result.get('prompt_eval_count'),
                            'eval_count': result.get('eval_count'),
                            'eval_duration': result.get('eval_duration')
                        }

            except aiohttp.ClientError as e:
                raise GleitzeitError(
                    f"Failed to connect to Ollama server: {e}",
                    code=ErrorCode.CONNECTION_REFUSED,
                    data={'task_id': task.id, 'base_url': self.base_url}
                )

    async def _embeddings(self, task: Task) -> Dict[str, Any]:
        """Embeddings. `input` (a text or a list of texts): one call to /api/embed,
        {embeddings: [[...], ...]} - one vector per text, in order, normalised.
        `prompt` (one text): /api/embeddings, {embedding: [...]} - as before."""
        params = task.params
        if ('input' in params) == ('prompt' in params):
            raise GleitzeitError("ollama/embeddings needs either `input` (a text or a list of texts) "
                                 "or `prompt` (one text)", code=ErrorCode.TASK_PARAMETER_ERROR,
                                 data={'task_id': task.id})
        if 'input' in params:
            return await self._embed(task)
        prompt = params['prompt']
        model = params['model']
        options = params.get('options', {})

        timeout = task.timeout or self.timeout

        # Build request
        request_data = {
            'model': model,
            'prompt': prompt,
            'options': options
        }

        # Make request
        async with aiohttp.ClientSession() as session:
            try:
                async with session.post(
                    f"{self.base_url}/api/embeddings",
                    json=request_data,
                    timeout=aiohttp.ClientTimeout(total=timeout)
                ) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        raise GleitzeitError(
                            f"Ollama API error (status {response.status}): {error_text}",
                            code=ErrorCode.PROVIDER_ERROR,
                            data={'task_id': task.id, 'status': response.status}
                        )

                    result = await response.json()
                    return {
                        'embedding': result.get('embedding'),
                        'model': model
                    }

            except aiohttp.ClientError as e:
                raise GleitzeitError(
                    f"Failed to connect to Ollama server: {e}",
                    code=ErrorCode.CONNECTION_REFUSED,
                    data={'task_id': task.id, 'base_url': self.base_url}
                )

    async def _embed(self, task: Task) -> Dict[str, Any]:
        """Several texts in one call (/api/embed)."""
        params = task.params
        texts = params['input']
        if not (isinstance(texts, str) or (isinstance(texts, list) and texts
                                           and all(isinstance(t, str) for t in texts))):
            raise GleitzeitError("ollama/embeddings: `input` must be a text or a non-empty list of texts",
                                 code=ErrorCode.TASK_PARAMETER_ERROR, data={'task_id': task.id})
        body = {'model': params['model'], 'input': texts}
        for key in ('options', 'truncate', 'keep_alive'):
            if params.get(key) is not None:
                body[key] = params[key]
        timeout = task.timeout or self.timeout
        async with aiohttp.ClientSession() as session:
            try:
                async with session.post(f"{self.base_url}/api/embed", json=body,
                                        timeout=aiohttp.ClientTimeout(total=timeout)) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        raise GleitzeitError(f"Ollama API error (status {response.status}): {error_text}",
                                             code=ErrorCode.PROVIDER_ERROR,
                                             data={'task_id': task.id, 'status': response.status})
                    result = await response.json()
                digest = await self._model_digest(session, result.get('model', params['model']), timeout)
            except aiohttp.ClientError as e:
                raise GleitzeitError(f"Failed to connect to Ollama server: {e}", code=ErrorCode.CONNECTION_REFUSED,
                                     data={'task_id': task.id, 'base_url': self.base_url})
        embeddings = result.get('embeddings') or []
        expected = 1 if isinstance(texts, str) else len(texts)
        if len(embeddings) != expected:
            raise GleitzeitError(f"Ollama returned {len(embeddings)} embeddings for {expected} texts",
                                 code=ErrorCode.PROVIDER_ERROR, data={'task_id': task.id})
        return {'embeddings': embeddings, 'model': result.get('model', params['model']),
                'model_digest': digest, 'dimensions': len(embeddings[0]) if embeddings else 0}

    PROVENANCE_TTL_S = 300

    async def _provenance(self, model: str, options: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """model_digest, the options sent, the model's default parameters
        (`/api/show` - they apply where a request sets nothing) and its details
        (family, size, quantisation). Cached per model for a few minutes; None
        where Ollama cannot tell - the call itself succeeded either way."""
        cache = self.__dict__.setdefault('_provenance_cache', {})
        now = asyncio.get_event_loop().time()
        hit = cache.get(model)
        if hit is None or now - hit[0] > self.PROVENANCE_TTL_S:
            info: Dict[str, Any] = {'model_digest': None, 'model_parameters': None, 'model_details': None}
            try:
                async with aiohttp.ClientSession() as session:
                    info['model_digest'] = await self._model_digest(session, model, 10)
                    async with session.post(f"{self.base_url}/api/show", json={'model': model},
                                            timeout=aiohttp.ClientTimeout(total=10)) as response:
                        if response.status == 200:
                            shown = await response.json()
                            info['model_parameters'] = _parameters(shown.get('parameters'))
                            details = shown.get('details') or {}
                            info['model_details'] = {k: details.get(k) for k in
                                                     ('family', 'parameter_size', 'quantization_level', 'format')
                                                     if details.get(k) is not None} or None
            except Exception:                       # unknown provenance, not a failed task
                pass
            hit = (now, info)
            cache[model] = hit
        return {**hit[1], 'options': dict(options or {})}

    async def _model_digest(self, session, model: str, timeout) -> Optional[str]:
        """The digest of `model` on the Ollama that just embedded - the exact model
        version, so an index can tell vectors of two versions apart. None when it
        cannot be found out (the embedding itself is fine)."""
        try:
            async with session.get(f"{self.base_url}/api/tags",
                                   timeout=aiohttp.ClientTimeout(total=min(timeout, 10))) as response:
                if response.status != 200:
                    return None
                models = (await response.json()).get('models') or []
        except Exception:                  # whatever goes wrong here: unknown, not a failed task
            return None
        names = {model} if ':' in model else {model, model + ':latest'}
        return next((m.get('digest') for m in models if m.get('name') in names or m.get('model') in names), None)

    async def _list_models(self, task: Task) -> List[Dict[str, Any]]:
        """List available models"""
        timeout = task.timeout or self.timeout

        async with aiohttp.ClientSession() as session:
            try:
                async with session.get(
                    f"{self.base_url}/api/tags",
                    timeout=aiohttp.ClientTimeout(total=timeout)
                ) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        raise GleitzeitError(
                            f"Ollama API error (status {response.status}): {error_text}",
                            code=ErrorCode.PROVIDER_ERROR,
                            data={'task_id': task.id, 'status': response.status}
                        )

                    result = await response.json()
                    return result.get('models', [])

            except aiohttp.ClientError as e:
                raise GleitzeitError(
                    f"Failed to connect to Ollama server: {e}",
                    code=ErrorCode.CONNECTION_REFUSED,
                    data={'task_id': task.id, 'base_url': self.base_url}
                )

    async def _pull_model(self, task: Task) -> Dict[str, Any]:
        """Pull a model from Ollama registry"""
        model = task.params['model']
        stream = task.params.get('stream', False)

        timeout = task.timeout or self.timeout

        # Build request
        request_data = {
            'name': model,
            'stream': stream
        }

        # Make request
        async with aiohttp.ClientSession() as session:
            try:
                async with session.post(
                    f"{self.base_url}/api/pull",
                    json=request_data,
                    timeout=aiohttp.ClientTimeout(total=timeout)
                ) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        raise GleitzeitError(
                            f"Ollama API error (status {response.status}): {error_text}",
                            code=ErrorCode.PROVIDER_ERROR,
                            data={'task_id': task.id, 'status': response.status}
                        )

                    if stream:
                        # Collect progress updates
                        status_updates = []
                        async for line in response.content:
                            if line:
                                data = json.loads(line)
                                status_updates.append({
                                    'status': data.get('status'),
                                    'digest': data.get('digest'),
                                    'total': data.get('total'),
                                    'completed': data.get('completed')
                                })
                                if data.get('status') == 'success':
                                    return {
                                        'model': model,
                                        'status': 'success',
                                        'updates': status_updates
                                    }
                    else:
                        result = await response.json()
                        return {
                            'model': model,
                            'status': result.get('status', 'success')
                        }

            except aiohttp.ClientError as e:
                raise GleitzeitError(
                    f"Failed to connect to Ollama server: {e}",
                    code=ErrorCode.CONNECTION_REFUSED,
                    data={'task_id': task.id, 'base_url': self.base_url}
                )


def _parameters(text: Optional[str]) -> Optional[Dict[str, Any]]:
    """Ollama's `parameters` (modelfile lines "temperature 0.6", "stop \"<x>\"")
    as a dict - numbers as numbers, repeated keys as lists."""
    if not text:
        return None
    out: Dict[str, Any] = {}
    for line in str(text).splitlines():
        key, _, value = line.strip().partition(' ')
        if not key:
            continue
        value = value.strip().strip('"')
        try:
            value = int(value) if value.lstrip('-').isdigit() else float(value)
        except ValueError:
            pass
        if key in out:
            out[key] = (out[key] if isinstance(out[key], list) else [out[key]]) + [value]
        else:
            out[key] = value
    return out


def _completion(requested: str, frame: Dict[str, Any], *, stream: bool, terminal: bool) -> Dict[str, Any]:
    """A generate's evidence: the requested model and what Ollama reported apart (the old `model`
    field stays the requested one), whether it said it was done and why. A field it did not send
    stays unknown (None), named in `missing`; a stream without its terminal frame is incomplete."""
    reported = frame.get('model')
    # done: True / False as reported, None when the service did not say (unknown, not false);
    # an observed early end of a stream is false
    done = (frame.get('done') if 'done' in frame else None) if terminal else False
    missing = [f for f, v in (('model', reported),) if v is None]
    if terminal and 'done' not in frame:
        missing.append('done')
    if terminal and frame.get('done_reason') is None:
        missing.append('done_reason')
    return {'requested_model': requested, 'reported_model': reported, 'done': done,
            'done_reason': frame.get('done_reason') if terminal else None,
            'stream': stream, 'terminal_frame': terminal, 'missing': missing}
