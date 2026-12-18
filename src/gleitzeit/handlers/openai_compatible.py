"""
OpenAI-compatible handler: chat completions against any service that speaks
the OpenAI API - Gemini / Gemma (Google AI Studio), OpenAI, vLLM, LM Studio,
Groq, Together, Ollama's /v1, ...

Endpoints are named in gleitzeit.yaml; a task picks one with `endpoint`:

    handlers:
      openai:
        config:
          default: gemini
          endpoints:
            gemini: {base_url: https://generativelanguage.googleapis.com/v1beta/openai,
                     api_key_env: GEMINI_API_KEY}
            vllm:   {base_url: http://localhost:8001/v1}

API keys come from the worker's environment (`api_key_env`), a file
(`api_key_file`) or the config (`api_key`) - never from a task, so they do not
end up in the run history. The result has the text as `response` (without
<thought> blocks) and the whole `message` (with `tool_calls`, their arguments
as dicts) - the shape gz.agent reads.
"""

import asyncio
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

import aiohttp

from .base import BaseHandler
from .registry import HandlerRegistry
from ..core.models import Task, TaskResult, TaskStatus
from ..core.errors import GleitzeitError, ErrorCode
from ..core import decision_answer
from ..core.concurrency import Slots
from ..core.circuit_breaker import CircuitBreaker, CircuitBreakerConfig

logger = logging.getLogger(__name__)

_THOUGHT = decision_answer.THOUGHT              # the display view (core/decision_answer.display)
_PASSED_ON = ("temperature", "max_tokens", "top_p", "stop", "seed", "tools", "tool_choice", "response_format")


def _failed(task: Task, exc: BaseException) -> Dict[str, Any]:
    """A decision's model call (answer_evidence set) that failed: what happened, for its attempt
    record (core/decision_answer.failure). Nothing for an ordinary call."""
    if 'answer_evidence' not in task.params:
        return {}
    return {'metadata': {'failure': decision_answer.failure(exc, decision_answer.PHASE.get())}}


class EndpointTimeout(GleitzeitError):
    """An endpoint that did not answer in time - busy, not down: it does not
    open the circuit breaker (the task is retried)."""


@HandlerRegistry.register
class OpenAICompatibleHandler(BaseHandler):
    """Chat completions against OpenAI-compatible services (named endpoints)."""

    @classmethod
    def get_capabilities(cls) -> Dict[str, Any]:
        return {
            'protocol': 'openai/v1',
            'task_types': ['openai'],
            'methods': {
                'openai/chat': {
                    'description': 'A chat completion: a prompt or messages, optionally with tools',
                    'required': ['model'],
                    # answer_evidence: set by gz.model_decision on its model call (core/decision_answer.py)
                    'optional': ['prompt', 'messages', 'system', 'endpoint', 'keep_thoughts', 'images', 'options',
                                 'answer_evidence'] + list(_PASSED_ON),
                },
                'openai/models': {
                    'description': 'The models an endpoint offers',
                    'required': [],
                    'optional': ['endpoint'],
                },
            },
        }

    def __init__(self, config: Dict[str, Any] = None):
        super().__init__(config)
        endpoints = dict(self.config.get('endpoints') or {})
        if not endpoints and self.config.get('base_url'):      # one endpoint, configured flat
            endpoints['default'] = {k: self.config[k] for k in ('base_url', 'api_key', 'api_key_env', 'api_key_file')
                                    if k in self.config}
        self.endpoints: Dict[str, Dict[str, Any]] = endpoints
        self.default_endpoint = self.config.get('default') or next(iter(endpoints), None)
        self.timeout = self.config.get('timeout', 300)
        self._breakers: Dict[str, CircuitBreaker] = {}
        self.slots = Slots()           # an endpoint's max_concurrent, across all workers

    def replay_defaults(self):
        # which endpoint a task without `endpoint` goes to - and where that is
        if not self.default_endpoint:
            return None
        url = (self.endpoints.get(self.default_endpoint) or {}).get("base_url")
        return {"if_unset": {"endpoint": [self.default_endpoint, url]}}

    def attach_redis(self, redis) -> None:
        """The worker's Redis: an endpoint's max_concurrent holds across all workers."""
        self.slots.attach_redis(redis)

    # ------------------------------------------------------------------ endpoints

    def _endpoint(self, task: Task) -> tuple:
        name = task.params.get('endpoint') or self.default_endpoint
        if not self.endpoints:
            raise GleitzeitError("No OpenAI-compatible endpoint is configured - add one under "
                                 "handlers.openai.config.endpoints in gleitzeit.yaml",
                                 code=ErrorCode.TASK_PARAMETER_ERROR)
        if not name or name not in self.endpoints:
            known = ", ".join(self.endpoints) or "none - configure handlers.openai.config.endpoints"
            raise GleitzeitError(f"Unknown endpoint '{name}' for openai tasks (configured: {known})",
                                 code=ErrorCode.TASK_PARAMETER_ERROR, data={'endpoint': name})
        endpoint = self.endpoints[name]
        if not endpoint.get('base_url'):
            raise GleitzeitError(f"Endpoint '{name}' has no base_url", code=ErrorCode.CONFIG_VALIDATION_FAILED)
        return name, endpoint

    @staticmethod
    def _api_key(endpoint: Dict[str, Any]) -> Optional[str]:
        """The endpoint's key: its environment variable, its key file, or the config."""
        if endpoint.get('api_key_env') and os.environ.get(endpoint['api_key_env']):
            return os.environ[endpoint['api_key_env']]
        path = endpoint.get('api_key_file')
        if path and os.path.exists(os.path.expanduser(path)):
            with open(os.path.expanduser(path)) as f:
                return f.read().strip()
        return endpoint.get('api_key')

    def _breaker(self, name: str) -> CircuitBreaker:
        if name not in self._breakers:
            settings = self.config.get('circuit_breaker') or {}
            self._breakers[name] = CircuitBreaker(name=f"openai_{name}", config=CircuitBreakerConfig(
                failure_threshold=settings.get('failure_threshold', 5),
                success_threshold=settings.get('success_threshold', 2),
                reset_timeout=settings.get('reset_timeout', 60),
                half_open_max_calls=settings.get('half_open_max_calls', 3),
                # not timeouts: a busy endpoint is slow, not down (they are retried)
                failure_exceptions=(aiohttp.ClientError, GleitzeitError),
                exclude_exceptions=(asyncio.TimeoutError, EndpointTimeout)))
        return self._breakers[name]

    # ------------------------------------------------------------------ tasks

    async def execute(self, task: Task) -> TaskResult:
        start = asyncio.get_event_loop().time()
        # how far the call got (core/decision_answer.failure) - for a decision's model call only
        phase = decision_answer.PHASE.set("before")
        try:
            name, endpoint = self._endpoint(task)
            breaker = self._breaker(name)
            if breaker.is_open():
                error = GleitzeitError(f"endpoint '{name}' is unavailable (circuit breaker open)",
                                       code=ErrorCode.PROVIDER_NOT_AVAILABLE)
                return self.create_result(
                    task=task, status=TaskStatus.FAILED,
                    error=f"[PROVIDER_NOT_AVAILABLE] endpoint '{name}' is unavailable (circuit breaker open)",
                    **_failed(task, error))
            if task.method == 'openai/models':
                result = await breaker.call(self._models, task, name, endpoint)
            elif task.method == 'openai/chat':
                async with self.slots.slot(f"openai:{name}", endpoint.get('max_concurrent'), task,
                                           task.timeout or self.timeout):
                    result = await breaker.call(self._chat, task, name, endpoint)
            else:
                raise GleitzeitError(f"Unknown method: {task.method}", code=ErrorCode.METHOD_NOT_SUPPORTED)
            return self.create_result(task=task, status=TaskStatus.COMPLETED, result=result,
                                      duration_seconds=asyncio.get_event_loop().time() - start)
        except GleitzeitError as e:
            return self.create_result(task=task, status=TaskStatus.FAILED, error=str(e),
                                      duration_seconds=asyncio.get_event_loop().time() - start, **_failed(task, e))
        except Exception as e:                                       # the circuit breaker's own error, ...
            return self.create_result(task=task, status=TaskStatus.FAILED,
                                      error=f"[PROVIDER_NOT_AVAILABLE] {type(e).__name__}: {e}",
                                      duration_seconds=asyncio.get_event_loop().time() - start, **_failed(task, e))
        finally:
            decision_answer.PHASE.reset(phase)

    def _headers(self, endpoint: Dict[str, Any]) -> Dict[str, str]:
        headers = {'Content-Type': 'application/json'}
        key = self._api_key(endpoint)
        if key:
            headers['Authorization'] = f'Bearer {key}'
        return headers

    async def _request(self, method: str, name: str, endpoint: Dict[str, Any], path: str,
                       task: Task, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = endpoint['base_url'].rstrip('/') + path
        timeout = aiohttp.ClientTimeout(total=task.timeout or self.timeout)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                headers = self._headers(endpoint)
                decision_answer.PHASE.set("sending")
                async with session.request(method, url, json=body, headers=headers) as response:
                    if response.status != 200:
                        text = (await response.text())[:500]
                        # "(status N)": the retry rules decide by it - 429 and 5xx are retried
                        raise GleitzeitError(f"Endpoint '{name}' answered with an error (status {response.status}): {text}",
                                             code=ErrorCode.PROVIDER_ERROR, data={'status': response.status})
                    decision_answer.PHASE.set("replied")
                    return await response.json()
        except asyncio.TimeoutError:
            raise EndpointTimeout(f"Endpoint '{name}' did not answer within {timeout.total}s",
                                 code=ErrorCode.PROVIDER_TIMEOUT, data={'endpoint': name})
        except aiohttp.ClientError as e:
            raise GleitzeitError(f"Endpoint '{name}' ({endpoint['base_url']}) is not reachable: {e}",
                                 code=ErrorCode.CONNECTION_REFUSED, data={'endpoint': name})

    async def _chat(self, task: Task, name: str, endpoint: Dict[str, Any]) -> Dict[str, Any]:
        params = task.params
        # a decision's model call (gz.model_decision): the visible content is kept as delivered
        evidence = 'answer_evidence' in params
        if evidence and params['answer_evidence'] != decision_answer.EVIDENCE:
            raise GleitzeitError(f"answer_evidence must be {decision_answer.EVIDENCE!r}",
                                 code=ErrorCode.TASK_PARAMETER_ERROR)
        messages = params.get('messages')
        if messages is None:
            if params.get('prompt') is None:
                raise GleitzeitError("openai/chat needs a prompt or messages", code=ErrorCode.TASK_PARAMETER_ERROR)
            messages = ([{'role': 'system', 'content': params['system']}] if params.get('system') else []) \
                + [{'role': 'user', 'content': str(params['prompt'])}]
        images = params.get('_images')                  # images: files of the run (core/files.py)
        if images:
            messages = [dict(m) for m in messages]
            last = next((m for m in reversed(messages) if m.get('role') == 'user'), None)
            if last is None:
                raise GleitzeitError("images need a user message to go with", code=ErrorCode.TASK_PARAMETER_ERROR)
            content = last.get('content')
            parts = list(content) if isinstance(content, list) else [{'type': 'text', 'text': str(content or '')}]
            last['content'] = parts + [{'type': 'image_url', 'image_url': {'url': f"data:{i['mime']};base64,{i['base64']}"}}
                                       for i in images]
        body = {'model': params['model'], 'messages': messages}
        # settings as one mapping (`options`, e.g. a decision's per-item settings) or one by one;
        # only the keys passed on, only those set
        options = params.get('options') or {}
        if not isinstance(options, dict):
            raise GleitzeitError("options must be a mapping", code=ErrorCode.TASK_PARAMETER_ERROR)
        body.update({key: options[key] for key in _PASSED_ON if options.get(key) is not None})
        body.update({key: params[key] for key in _PASSED_ON if params.get(key) is not None})
        reply = await self._request('POST', name, endpoint, '/chat/completions', task, body)

        choice = (reply.get('choices') or [{}])[0]
        message = dict(choice.get('message') or {})
        if evidence:
            # a decision's call: the content exactly as delivered (core/decision_answer.py) - content
            # parts are never joined - and separate reasoning fields left out (their names kept)
            seen = decision_answer.visible(choice.get('message'), 'content')
            delivered = seen['text'] if decision_answer.is_text(seen) else ''
            held = decision_answer.withheld(message)
            for field in held:
                message.pop(field)
        else:
            delivered = message.get('content') or ''
        # the display text (the ordinary result's response): Gemma's <thought> blocks, written into
        # the text, removed and surrounding whitespace stripped, each change listed
        content, transformations = decision_answer.display(delivered, bool(params.get('keep_thoughts')))
        message['content'] = content
        calls = []
        for call in message.get('tool_calls') or []:
            function = dict(call.get('function') or {})
            if isinstance(function.get('arguments'), str):          # OpenAI sends them as JSON text
                try:
                    function['arguments'] = json.loads(function['arguments'] or '{}')
                except ValueError:
                    pass
            calls.append({'id': call.get('id'), 'type': call.get('type', 'function'), 'function': function})
        if calls:
            message['tool_calls'] = calls
        else:
            message.pop('tool_calls', None)
        # The completion's evidence: what the provider reported, kept apart from what was
        # requested - a field it did not send stays unknown (None) and is named in `missing`, never
        # filled in from the request. No hidden reasoning, key or URL in it.
        missing = [field for field, value in (('id', reply.get('id')), ('model', reply.get('model')),
                                              ('finish_reason', choice.get('finish_reason')))
                   if value is None]
        completion = {'requested_model': params['model'], 'reported_model': reply.get('model'),
                      'response_id': reply.get('id'), 'finish_reason': choice.get('finish_reason'),
                      'refusal': message.get('refusal'), 'transformations': transformations,
                      'missing': missing, 'endpoint': name}
        out = {'response': content, 'message': message, 'model': reply.get('model', params['model']),
               'finish_reason': choice.get('finish_reason'), 'usage': reply.get('usage') or {},
               'endpoint': name, 'completion': completion}
        if evidence:
            out['visible'] = seen
            out['withheld'] = held
        return out

    async def _models(self, task: Task, name: str, endpoint: Dict[str, Any]) -> List[str]:
        reply = await self._request('GET', name, endpoint, '/models', task)
        return [m.get('id') for m in reply.get('data') or []]
