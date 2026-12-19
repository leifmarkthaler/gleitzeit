"""Synthetic model services for the structured-decision tests (no real provider is ever called).

One aiohttp server speaks both dialects the decision path uses:
- OpenAI-compatible chat: POST <base>/v1/chat/completions
- Ollama: POST /api/generate (ordinary or streamed), POST /api/chat (answered from the same queue, as
  a chat message), GET /api/tags and POST /api/show (metadata)

Replies are queued per dialect (`openai`, `ollama`); every request body is recorded with its path,
and inference requests are counted apart from metadata requests.
"""

import asyncio
import json
from typing import Any, Dict, List, Optional

from aiohttp import web

INFERENCE_PATHS = ("/v1/chat/completions", "/api/generate", "/api/chat")
METADATA_PATHS = ("/api/tags", "/api/show")


OMIT = object()          # a field the reply leaves out entirely (not null)


def chat_reply(content: Any, *, model: Optional[str] = "synthetic-model", finish_reason="stop",
               reply_id: Optional[str] = "chatcmpl-synthetic-1", refusal: Optional[str] = None,
               drop: tuple = (), message_extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """An OpenAI-compatible chat completion; `drop`: top-level fields to leave out; `content` may be
    OMIT (no content key), None, a text or anything else (content parts); `message_extra`: more
    message fields (separate reasoning fields, for instance)."""
    message: Dict[str, Any] = {"role": "assistant"}
    if content is not OMIT:
        message["content"] = content
    message.update(message_extra or {})
    if refusal is not None:
        message["refusal"] = refusal
    reply = {"id": reply_id, "object": "chat.completion", "model": model,
             "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
             "usage": {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12}}
    for key in drop:
        reply.pop(key, None)
    return reply


def generate_reply(response: Any, *, model: Optional[str] = "qwen-synthetic:1b", done=True,
                   done_reason: Optional[str] = "stop", extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """An Ollama generate reply; `response` may be OMIT (no response key), None, a text or anything
    else; `extra`: more fields (Ollama's separate `thinking`, for instance); done=OMIT leaves it out."""
    reply = {"model": model, "created_at": "2026-12-18T00:00:00Z", "response": response, "done": done,
             "total_duration": 1000, "eval_count": 5}
    reply.update(extra or {})
    if response is OMIT:
        reply.pop("response")
    if done is OMIT:
        reply.pop("done")
    if done_reason is not None:
        reply["done_reason"] = done_reason
    if model is None:
        reply.pop("model")
    return reply


def generate_stream(text: str, *, pieces: int = 3, terminal=True, model="qwen-synthetic:1b",
                    done_reason="stop") -> List[Dict[str, Any]]:
    """The frames of a streamed generate; `terminal=False`: the stream ends without its last frame."""
    size = max(1, len(text) // pieces + 1)
    frames = [{"model": model, "response": text[i:i + size], "done": False} for i in range(0, len(text), size)]
    if terminal:
        frames.append({"model": model, "response": "", "done": True, "done_reason": done_reason,
                       "eval_count": 5})
    return frames


class FakeModels:
    def __init__(self):
        self.requests: List[Dict[str, Any]] = []
        self.replies: Dict[str, List[Any]] = {"openai": [], "ollama": []}
        self.delays: Dict[int, float] = {}          # n-th inference request (1-based) -> seconds
        self.status: Dict[int, int] = {}            # n-th inference request -> HTTP status
        # by the prompt a request carries: prompt -> (delay seconds, reply); first match wins
        self.routes: Dict[str, Any] = {}
        self.replied: List[str] = []                # routed prompts, in the order their replies went out
        self._runner: Optional[web.AppRunner] = None
        self.url = ""

    # ------------------------------------------------------------------ queues and counts

    def queue(self, dialect: str, *replies) -> "FakeModels":
        self.replies[dialect].extend(replies)
        return self

    def inference(self) -> List[Dict[str, Any]]:
        return [r for r in self.requests if r["path"] in INFERENCE_PATHS]

    def metadata(self) -> List[Dict[str, Any]]:
        return [r for r in self.requests if r["path"] in METADATA_PATHS]

    # ------------------------------------------------------------------ server

    async def start(self, port: int = 0, host: str = "127.0.0.1") -> "FakeModels":
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self._chat)
        app.router.add_post("/api/generate", self._generate)
        app.router.add_post("/api/chat", self._ollama_chat)
        app.router.add_get("/api/tags", self._tags)
        app.router.add_post("/api/show", self._show)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host, port)
        await site.start()
        self.url = f"http://{host}:{self._runner.addresses[0][1]}"
        return self

    async def stop(self):
        if self._runner is not None:
            await self._runner.cleanup()

    async def _record(self, request: web.Request) -> Dict[str, Any]:
        body = await request.json() if request.can_read_body else None
        entry = {"path": request.path, "body": body}
        self.requests.append(entry)
        return entry

    async def _before_inference(self) -> Optional[web.Response]:
        n = len(self.inference())
        if n in self.delays:
            await asyncio.sleep(self.delays[n])
        if n in self.status:
            return web.json_response({"error": {"message": "synthetic failure"}}, status=self.status[n])
        return None

    async def _chat(self, request):
        entry = await self._record(request)
        failed = await self._before_inference()
        if failed is not None:
            return failed
        reply = await self._routed(entry["body"])
        if reply is None:
            reply = self.replies["openai"].pop(0) if self.replies["openai"] else chat_reply("{}")
        return web.json_response(reply)

    async def _routed(self, body: Optional[Dict[str, Any]]):
        prompt = (body or {}).get("prompt")
        if prompt is None:
            messages = (body or {}).get("messages") or []
            prompt = next((m.get("content") for m in reversed(messages) if m.get("role") == "user"), None)
        if prompt in self.routes:
            delay, reply = self.routes[prompt]
            if delay:
                await asyncio.sleep(delay)
            self.replied.append(prompt)
            return reply
        return None

    async def _generate(self, request):
        entry = await self._record(request)
        failed = await self._before_inference()
        if failed is not None:
            return failed
        reply = await self._routed(entry["body"])
        if reply is None:
            reply = self.replies["ollama"].pop(0) if self.replies["ollama"] else generate_reply("{}")
        if (entry["body"] or {}).get("stream") and isinstance(reply, list):
            response = web.StreamResponse()
            await response.prepare(request)
            for frame in reply:
                await response.write((json.dumps(frame) + "\n").encode())
            await response.write_eof()
            return response
        return web.json_response(reply)

    async def _ollama_chat(self, request):
        """Ollama's chat: the next Ollama reply, its text as the assistant message."""
        entry = await self._record(request)
        failed = await self._before_inference()
        if failed is not None:
            return failed
        reply = self.replies["ollama"].pop(0) if self.replies["ollama"] else generate_reply("{}")
        out = {k: v for k, v in reply.items() if k != "response"}
        out["message"] = {"role": "assistant", "content": reply.get("response")}
        return web.json_response(out)

    async def _tags(self, request):
        await self._record(request)
        return web.json_response({"models": [{"name": "qwen-synthetic:1b", "digest": "sha256:" + "d" * 64}]})

    async def _show(self, request):
        await self._record(request)
        return web.json_response({"parameters": "temperature 0.8", "details": {"family": "synthetic"}})


class PortLock:
    """One synthetic service on a fixed port across parallel test processes (an flock)."""

    def __init__(self, port: int):
        self.path = f"/tmp/gleitzeit-fake-{port}.lock"
        self._f = None

    def __enter__(self):
        import fcntl
        self._f = open(self.path, "w")
        fcntl.flock(self._f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        import fcntl
        fcntl.flock(self._f, fcntl.LOCK_UN)
        self._f.close()
