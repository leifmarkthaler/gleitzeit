"""
Kev (type: kev) - a decision model with calibrated probabilities
(https://github.com/jaredpalmer/kev), served by its own server (`python -m
kev.serve`, MLX on Apple Silicon, CUDA elsewhere). Kev does not write text: it
reads a text (`state`) and answers typed questions about it in one pass, each
with a probability per answer.

    - name: eligible
      type: kev                          # method kev/decide (the default)
      params:
        state: "${note.result}"
        questions:
          meets:
            type: choice                 # choice | noul (yes/no) | score (ordered levels)
            instructions: "Does the patient meet this criterion: ..."
            criteria: {"yes": "...", "no": "...", "unknown": "..."}

Methods:

- kev/decide    state + questions -> per question the answer (`choice`,
                `noul` - the probability of yes - or `score`) with its
                probabilities; `separate: true` answers each question in a pass
                of its own (Kev's /v1/systemone/separate)
- kev/permute   one choice question under `n_perm` option orders (1-64,
                default 6) - does the order change the answer? (`argmax_stable`,
                `spread` per option)
- kev/models    the server's model record

Every result carries `model` (the checkpoint the server runs, e.g.
jaredpalmer/kev-0.8b@v1.0) and `kev` (base model, adapter, backend, dtype,
calibration temperature) - the record says which Kev answered, not just
"kev-latest" - and `response`, the answers as one line of text (what the Agents
page and a later prompt can read). Kev tasks are agents (core/agents.py).

Config (gleitzeit.yaml `handlers.kev.config`): `base_url` (default
http://127.0.0.1:8009), `timeout` (600 s per request), `max_concurrent` (how
many requests the server gets at once across all workers - set it on a laptop:
Kev batches what it gets, and a 4B model with many requests at once outgrows
16 GB). A server started with KEV_API_KEY wants a bearer key: KEV_API_KEY in
the worker's environment, or `api_key_file` (default ~/.gleitzeit/kev_api_key)
- never in a task.
"""

import asyncio
import logging
import os
from typing import Any, Dict, Optional

import aiohttp

from .base import BaseHandler
from .registry import HandlerRegistry
from ..core.concurrency import Slots
from ..core.models import Task, TaskResult, TaskStatus

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:8009"
DEFAULT_KEY_FILE = "~/.gleitzeit/kev_api_key"
TYPES = ("choice", "noul", "score")
MAX_OPTIONS = 255                  # Kev's limit per question
MODEL_FIELDS = ("run", "base", "lora", "backend", "dtype", "temperature", "max_state_tokens")


class KevError(Exception):
    """A failure with its Gleitzeit error code (retried or not, stateless_retry_service)."""

    def __init__(self, code: str, message: str):
        super().__init__(f"[{code}] {message}")


@HandlerRegistry.register
class KevHandler(BaseHandler):
    """Kev's server: typed questions about a text, answers with calibrated probabilities."""

    def __init__(self, config: Dict[str, Any] = None):
        super().__init__(config)
        self.base_url = str(self.config.get("base_url") or DEFAULT_URL).rstrip("/")
        self.timeout = self.config.get("timeout", 600)
        self.max_concurrent = self.config.get("max_concurrent")
        self.slots = Slots()
        self._model: Optional[Dict[str, Any]] = None

    def attach_redis(self, redis) -> None:
        """The worker's Redis: max_concurrent holds across all workers."""
        self.slots.attach_redis(redis)

    @classmethod
    def get_capabilities(cls) -> Dict[str, Any]:
        return {
            'protocol': 'kev/v1',
            'task_types': ['kev'],
            'methods': {
                'kev/decide': {
                    'description': 'Typed questions about a text - answers with calibrated probabilities',
                    'required': ['state', 'questions'],
                    'optional': ['model', 'separate', 'timeout'],
                },
                'kev/permute': {
                    'description': 'One choice question under several option orders',
                    'required': ['state', 'questions', 'question'],
                    'optional': ['model', 'n_perm', 'seed', 'timeout'],
                },
                'kev/models': {
                    'description': "The Kev server's model record",
                    'required': [],
                    'optional': ['timeout'],
                },
            },
        }

    # ---------------------------------------------------------------- the server

    def _api_key(self) -> Optional[str]:
        if os.environ.get("KEV_API_KEY"):
            return os.environ["KEV_API_KEY"].strip()
        path = os.path.expanduser(self.config.get("api_key_file") or DEFAULT_KEY_FILE)
        if os.path.exists(path):
            with open(path) as f:
                return f.read().strip() or None
        return self.config.get("api_key")

    async def _call(self, method: str, path: str, body: Optional[Dict[str, Any]], timeout: float) -> Any:
        """One request to the Kev server - the key in the header, never in the record."""
        key = self._api_key()
        headers = {"Authorization": f"Bearer {key}"} if key else {}

        def short(text: str) -> str:
            text = " ".join((text or "").split())[:400]
            return text.replace(key, "***") if key else text
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.request(method, self.base_url + path, json=body, headers=headers) as response:
                    text = await response.text()
                    if response.status in (401, 403):
                        raise KevError("AUTHENTICATION_FAILED", f"Kev at {self.base_url} refused the key "
                                                                f"(status {response.status}) - KEV_API_KEY / api_key_file")
                    if response.status == 422:
                        raise KevError("TASK_PARAMETER_ERROR", f"Kev refused the request (status 422): {short(text)}")
                    if response.status >= 400:
                        raise KevError("PROVIDER_ERROR", f"Kev (status {response.status}): {short(text)}")
                    try:
                        import json
                        return json.loads(text)
                    except ValueError:
                        raise KevError("PROVIDER_ERROR", f"Kev (status 502): not JSON: {short(text)}")
        except asyncio.TimeoutError:
            raise KevError("PROVIDER_TIMEOUT", f"Kev at {self.base_url} did not answer within {timeout} s")
        except aiohttp.ClientError as e:
            raise KevError("NETWORK_UNREACHABLE", f"Kev not reachable at {self.base_url} ({type(e).__name__}) - "
                                                  f"is `python -m kev.serve` running?")

    async def _model_record(self, timeout: float) -> Dict[str, Any]:
        """Which checkpoint the server runs (GET /v1/models) - asked once per handler."""
        if self._model is None:
            data = await self._call("GET", "/v1/models", None, timeout)
            models = (data or {}).get("models") or []
            first = models[0] if models and isinstance(models[0], dict) else {}
            self._model = {k: first.get(k) for k in MODEL_FIELDS if first.get(k) is not None}
            self._model["name"] = first.get("name")
        return self._model

    # ---------------------------------------------------------------- methods

    async def execute(self, task: Task) -> TaskResult:
        method = {"kev/decide": self._decide, "kev/permute": self._permute,
                  "kev/models": self._models}.get(task.method)
        if method is None:
            return self.create_result(task=task, status=TaskStatus.FAILED,
                                      error=f"[METHOD_NOT_SUPPORTED] Unknown method: {task.method}")
        # per request: the task's `timeout` param, else handlers.kev.config.timeout (600)
        timeout = float(task.params.get("timeout") or self.timeout)
        try:
            if task.method == "kev/models":
                result = await method(task.params, timeout)
            else:
                body = _request(task.params)                 # checked before it waits for a slot
                model = await self._model_record(timeout)
                async with self.slots.slot(self.base_url, self.max_concurrent, task, task.timeout or timeout):
                    result = await method(task.params, body, timeout)
                result = {"model": model.get("run") or model.get("name"), "kev": model, **result}
        except KevError as e:
            return self.create_result(task=task, status=TaskStatus.FAILED, error=str(e))
        except ValueError as e:
            return self.create_result(task=task, status=TaskStatus.FAILED, error=f"[TASK_PARAMETER_ERROR] {e}")
        return self.create_result(task=task, status=TaskStatus.COMPLETED, result=result)

    async def _decide(self, params: Dict[str, Any], body: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        path = "/v1/systemone/separate" if params.get("separate") else "/v1/systemone"
        data = await self._call("POST", path, body, timeout)
        answers = data.get("answers") or {}
        out = {"answers": answers, "usage": data.get("usage"), "latency_ms": data.get("latency_ms"),
               "response": _line(answers)}
        if "truncated" in data:
            out["truncated"] = data["truncated"]
        return out

    async def _permute(self, params: Dict[str, Any], body: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        question = str(params.get("question") or "")
        if body["questions"].get(question, {}).get("type") != "choice":
            raise ValueError(f"question: the id of a choice question in `questions`, not {question!r}")
        n_perm = int(params.get("n_perm", 6))
        if not 1 <= n_perm <= 64:
            raise ValueError("n_perm: 1 to 64")
        data = await self._call("POST", "/v1/systemone/permute",
                                {"request": body, "question": question, "n_perm": n_perm,
                                 "seed": int(params.get("seed", 0))}, timeout)
        choices = [r.get("choice") for r in data.get("runs") or []]
        return {"question": question, "runs": data.get("runs"), "argmax_stable": data.get("argmax_stable"),
                "spread": data.get("spread"),
                "response": f"{question}: {'stable' if data.get('argmax_stable') else 'changes with the order'} "
                            f"({', '.join(str(c) for c in choices)})"}

    async def _models(self, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        self._model = None                                   # asked for: ask the server again
        model = await self._model_record(timeout)
        return {"model": model.get("run") or model.get("name"), "kev": model, "base_url": self.base_url}


# ---------------------------------------------------------------- helpers

def _request(params: Dict[str, Any]) -> Dict[str, Any]:
    """The /v1/systemone body - checked here, so a mistake fails at once with a
    clear message instead of a 422 from the server."""
    state = params.get("state")
    if state is None or (isinstance(state, str) and not state.strip()):
        raise ValueError("state: the text Kev reads (a string, an object or a list) - empty")
    questions = params.get("questions")
    if not isinstance(questions, dict) or not questions:
        raise ValueError("questions: {id: {type, instructions, criteria}} - at least one")
    for qid, q in questions.items():
        if not isinstance(q, dict) or q.get("type") not in TYPES:
            raise ValueError(f"questions.{qid}: type must be one of {', '.join(TYPES)}")
        criteria = q.get("criteria")
        if q["type"] == "choice" and not (isinstance(criteria, dict) and 1 <= len(criteria) <= MAX_OPTIONS):
            raise ValueError(f"questions.{qid}: a choice needs criteria {{option: description}}, 1 to {MAX_OPTIONS}")
        if q["type"] == "score" and not (isinstance(criteria, list) and 1 <= len(criteria) <= MAX_OPTIONS):
            raise ValueError(f"questions.{qid}: a score needs criteria [level, ...] from lowest to highest, "
                             f"1 to {MAX_OPTIONS}")
        if q["type"] == "noul" and criteria is not None and not isinstance(criteria, dict):
            raise ValueError(f"questions.{qid}: a noul's criteria are {{true: ..., false: ...}} or none")
    return {"state": state, "model": str(params.get("model") or "kev-latest"), "questions": questions}


def _line(answers: Dict[str, Any]) -> str:
    """The answers as one line: `c0: included (0.65); urgent: yes 0.93; pain: 1.44 of 0-2`."""
    parts = []
    for qid, a in answers.items():
        if not isinstance(a, dict):
            continue
        probs = a.get("probabilities") or {}
        if a.get("type") == "choice":
            parts.append(f"{qid}: {a.get('choice')} ({probs.get(a.get('choice'), 0):.2f})")
        elif a.get("type") == "noul":
            parts.append(f"{qid}: yes {a.get('noul', 0):.2f}")
        elif a.get("type") == "score":
            parts.append(f"{qid}: {a.get('score', 0):.2f} of 0-{max(len(probs) - 1, 0)}")
    return "; ".join(parts)
