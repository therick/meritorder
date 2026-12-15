"""In-process mock backend for development and tests.

Speaks either wire format, streams realistically, simulates prompt caching
(prefix reuse within the TTL), and makes a tool call when asked to, so the
whole pipeline can be exercised with no provider keys.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from typing import AsyncIterator

from ..cache_shaping import has_cache_control
from ..config import BackendConfig
from ..formats.sse import SSEEvent, event
from ..formats.translate import text_of
from .base import Backend, BackendError, UpstreamResponse


def _canon(v) -> bytes:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"), default=str).encode()


def _tokens(v) -> int:
    """The mock provider's own tokenizer: four bytes of the request's JSON a token. Deliberately not the gateway's
    estimate (meritorder.tokens), which is what a real provider's count is compared with."""
    return max(1, len(_canon(v)) // 4)


class MockBackend(Backend):
    def __init__(self, cfg: BackendConfig):
        super().__init__(cfg)
        self._cache: dict[str, float] = {}
        self.targets: list[tuple[str | None, str | None]] = []  # (replica URL, session tag) of each request, for tests

    # ------------------------------------------------------------- simulation

    def _prefix_hashes(self, body: dict) -> list[tuple[str, int]]:
        """Hash + token estimate for each prefix length, shortest first."""
        h = hashlib.sha256()
        h.update(_canon(body.get("tools")))
        h.update(_canon(body.get("system")))
        tokens = _tokens([body.get("tools"), body.get("system")])
        # Tools and system alone are a cacheable prefix too (the usual breakpoint for one-shot calls).
        out = [(h.copy().hexdigest(), tokens)] if (body.get("tools") or body.get("system")) else []
        for m in body.get("messages") or []:
            h.update(_canon(m))
            tokens += _tokens(m)
            out.append((h.copy().hexdigest(), tokens))
        return out

    def _usage(self, body: dict, replica: str = "") -> tuple[int, int, int]:
        """Returns (uncached, cache_read, cache_write) prompt tokens. Each replica (URL) has its own cache."""
        prompt = _tokens(body)
        caching = has_cache_control(body) if self.format == "anthropic" else prompt >= 256
        if prompt < self.cfg.mock_min_cache_tokens:
            caching = False  # like Anthropic: shorter prompts aren't cached, and cost nothing extra
        if not caching:
            return prompt, 0, 0
        now = time.time()
        prefixes = self._prefix_hashes(body)
        cached = 0
        for digest, tokens in reversed(prefixes[:-1]):
            if self._cache.get(replica + digest, 0) > now:
                cached = tokens
                break
        for digest, _ in prefixes:
            self._cache[replica + digest] = now + self.cfg.cache_ttl_seconds
        written = prompt - cached if self.format == "anthropic" else 0
        return prompt - cached - written, cached, written

    def _reply(self, body: dict) -> tuple[str, dict | None]:
        msgs = body.get("messages") or []
        last = msgs[-1] if msgs else {}
        content = last.get("content")
        is_tool_result = last.get("role") == "tool" or (
            isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
        )
        text = text_of(content) if not is_tool_result else ""
        tools = body.get("tools") or []
        if tools and not is_tool_result and "tool" in text.lower():
            t = tools[0]
            name = t.get("name") or (t.get("function") or {}).get("name") or "tool"
            return "Calling a tool.", {"id": f"toolu_{uuid.uuid4().hex[:20]}", "name": name, "input": {"query": text[:80]}}
        if is_tool_result:
            return f"[{body.get('model')}] Got the tool result. Done.", None
        return f"[{body.get('model')}] You said: {text[:200]}", None

    async def moderate(self, body: dict) -> UpstreamResponse:
        """A fake moderation result: text containing "[flag:<category>]" is flagged for it."""
        import re

        cats = re.findall(r"\[flag:([a-z/_-]+)\]", str(body.get("input") or ""))
        return UpstreamResponse(200, body={"id": "modr-mock", "model": body.get("model"),
                                           "results": [{"flagged": bool(cats), "categories": {c: True for c in cats}}]})

    async def embed(self, body: dict) -> UpstreamResponse:
        """Deterministic fake vectors (same text -> same vector) in the OpenAI embeddings shape."""
        inputs = body.get("input")
        inputs = [inputs] if isinstance(inputs, str) else list(inputs or [])
        data = []
        for i, text in enumerate(inputs):
            digest = hashlib.sha256(str(text).encode()).digest()
            data.append({"object": "embedding", "index": i, "embedding": [round(b / 255 - 0.5, 4) for b in digest[:16]]})
        tokens = sum(_tokens(t) for t in inputs)
        return UpstreamResponse(200, body={"object": "list", "data": data, "model": body.get("model"),
                                           "usage": {"prompt_tokens": tokens, "total_tokens": tokens}})

    async def ocr(self, body: dict) -> UpstreamResponse:
        """A fake OCR reply in Mistral's shape: a page per page of the document (an inline PDF's count, else one), each
        saying which page it is; a text file sent inline comes back as its first page's markdown."""
        from .. import ocr

        decoded = ocr._decoded(ocr.document_url(body))
        total = ocr.pages_to_read({k: v for k, v in body.items() if k != "pages"}) or 1
        wanted = ocr.page_list(body) or list(range(total))
        pages = []
        for i in [p for p in wanted if p < total] or [0]:
            md = f"# Page {i + 1}\n\n[{body.get('model')}] text of page {i + 1}"
            if i == 0 and decoded and decoded[0].startswith("text/"):
                md = decoded[1].decode("utf-8", "replace")[:2000]
            page: dict = {"index": i, "markdown": md, "images": [], "tables": [], "hyperlinks": [], "header": None, "footer": None,
                          "dimensions": {"dpi": 200, "height": 2200, "width": 1700}}
            if body.get("include_blocks"):
                page["blocks"] = [{"type": "text", "content": md, "top_left_x": 100, "top_left_y": 100, "bottom_right_x": 1600, "bottom_right_y": 300}]
            if body.get("confidence_scores_granularity"):
                page["confidence_scores"] = {"average_page_confidence_score": 0.98, "minimum_page_confidence_score": 0.9}
            pages.append(page)
        out: dict = {"pages": pages, "model": body.get("model"), "usage_info": {"pages_processed": len(pages), "doc_size_bytes": len(decoded[1]) if decoded else None}}
        if body.get("document_annotation_format"):
            out["document_annotation"] = json.dumps({"pages": len(pages)})
        return UpstreamResponse(200, body=out)

    async def post_media(self, path: str, body: dict | None = None, files: dict | None = None, stream: bool = False) -> UpstreamResponse:
        """The media endpoints (media.py), faked. Transcription: the audio's length from the file, in OpenAI's shape (or
        Mistral's, for a mock whose base_url is Mistral's), with the model's name in the text; a response_format other
        than JSON is plain text, as OpenAI's API answers it."""
        from .. import transcription

        body = dict(body or {})
        if path == "audio/transcriptions":
            _, data, _ = (files or {})["file"]
            seconds = round(transcription.duration(data) or 1.0, 2)
            text = f"[{body.get('model')}] transcript of {seconds:g} seconds"
            if transcription.dialect(self) == "mistral":
                segments = [{"type": "transcription_segment", "text": text, "start": 0.0, "end": seconds,
                             **({"speaker_id": "speaker_1"} if body.get("diarize") else {})}] if body.get("timestamp_granularities") else []
                return UpstreamResponse(200, {"content-type": "application/json"},
                                        body={"model": body.get("model"), "text": text, "language": body.get("language") or "en", "segments": segments,
                                              "usage": {"prompt_audio_seconds": int(round(seconds)), "prompt_tokens": 4, "completion_tokens": 9,
                                                        "total_tokens": 13}})
            fmt = body.get("response_format") or "json"
            if stream:  # OpenAI's transcript.text.delta events, a word at a time, then transcript.text.done
                from ..formats.sse import event

                async def events():
                    for i, word in enumerate(text.split(" ")):
                        yield event({"type": "transcript.text.delta", "delta": word if i == 0 else " " + word})
                    yield event({"type": "transcript.text.done", "text": text, "usage": {"type": "duration", "seconds": seconds}})

                return UpstreamResponse(200, {"content-type": "text/event-stream"}, events=events())
            if fmt in ("text", "srt", "vtt"):
                return UpstreamResponse(200, {"content-type": "text/plain; charset=utf-8"}, raw=text.encode())
            if "tokens" in str(body.get("model")):  # priced by token, as GPT-4o Transcribe
                audio = int(seconds * 10)
                usage = {"type": "tokens", "input_tokens": audio, "input_token_details": {"audio_tokens": audio, "text_tokens": 0},
                         "output_tokens": 9, "total_tokens": audio + 9}
            else:
                usage = {"type": "duration", "seconds": seconds}
            out: dict = {"text": text, "usage": usage}
            if fmt == "verbose_json":
                out.update(task="transcribe", language="english", duration=seconds, segments=[{"id": 0, "start": 0.0, "end": seconds, "text": text}])
            return UpstreamResponse(200, {"content-type": "application/json"}, body=out)
        if path == "audio/speech":  # a WAV of silence, a twentieth of a second a character, whatever format was asked for
            import base64

            from .. import speech

            audio = speech.wav(b"\0\0" * int(24000 * 0.05 * len(str(body.get("input") or ""))))
            if speech.dialect(self) == "mistral":
                return UpstreamResponse(200, {"content-type": "application/json"}, body={"audio_data": base64.b64encode(audio).decode()})
            return UpstreamResponse(200, {"content-type": speech.MEDIA_TYPES.get(body.get("response_format") or "mp3", "audio/mpeg")}, raw=audio)
        if path in ("images/generations", "images/edits"):  # one tiny PNG per image, with GPT Image's usage
            import base64

            png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + str(body.get("prompt") or "").encode()[:64]).decode()
            n = int(body.get("n") or 1)
            images_in = len(body.get("images") or body.get("input_references") or [])
            usage = {"input_tokens": 20 + 500 * images_in, "input_tokens_details": {"text_tokens": 20, "image_tokens": 500 * images_in},
                     "output_tokens": 1056 * n, "total_tokens": 20 + 500 * images_in + 1056 * n}
            if "openrouter.ai" in (self.cfg.base_url or ""):
                usage = {"prompt_tokens": 20, "completion_tokens": 4000 * n, "total_tokens": 20 + 4000 * n, "cost": 0.008 * n}
            return UpstreamResponse(200, {"content-type": "application/json"},
                                    body={"created": 1, "data": [{"b64_json": png} for _ in range(n)], "usage": usage})
        if path in ("rerank", "v2/rerank"):  # documents sharing more words with the query rank higher
            words = set(str(body.get("query") or "").lower().split())
            docs = [str(d) for d in body.get("documents") or []]
            scored = sorted(((len(words & set(d.lower().split())) / (len(words) or 1), i) for i, d in enumerate(docs)), reverse=True)
            top = body.get("top_n") or body.get("top_k") or len(docs)
            rows = [{"index": i, "relevance_score": round(s, 4)} for s, i in scored[:top]]
            tokens = sum(len(d.split()) for d in docs) + len(words) * len(docs)
            out: dict = {"id": "rr-mock", "model": body.get("model")}
            if "voyageai.com" in (self.cfg.base_url or ""):
                out.update(data=rows, usage={"total_tokens": tokens})
            else:
                out.update(results=rows, usage={"total_tokens": tokens})
                if "openrouter.ai" in (self.cfg.base_url or ""):
                    out["usage"]["cost"] = tokens * 2e-08
            return UpstreamResponse(200, {"content-type": "application/json"}, body=out)
        raise BackendError(404, f"{self.name}: the mock has no {path}")

    def _refusal(self, body: dict, stream: bool, prompt: int) -> UpstreamResponse:
        """Simulate a safety refusal: Claude's stop_reason "refusal" / OpenAI's "content_filter"."""
        model = body.get("model")
        if self.format == "anthropic":
            usage = {"input_tokens": prompt, "output_tokens": 0}
            if stream:
                return UpstreamResponse(200, events=_events([
                    event({"type": "message_start", "message": {"id": "msg_refused", "type": "message", "role": "assistant", "model": model,
                                                                "content": [], "usage": usage}}, "message_start"),
                    event({"type": "message_delta", "delta": {"stop_reason": "refusal", "stop_sequence": None}, "usage": usage}, "message_delta"),
                    event({"type": "message_stop"}, "message_stop")]))
            return UpstreamResponse(200, body={"id": "msg_refused", "type": "message", "role": "assistant", "model": model, "content": [],
                                               "stop_reason": "refusal", "stop_sequence": None, "usage": usage})
        usage = {"prompt_tokens": prompt, "completion_tokens": 0, "total_tokens": prompt}
        if stream:
            return UpstreamResponse(200, events=_events([
                event({"choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}),
                event({"choices": [{"index": 0, "delta": {}, "finish_reason": "content_filter"}]}),
                event({"choices": [], "usage": usage}), SSEEvent(data="[DONE]")]))
        return UpstreamResponse(200, body={"id": "chatcmpl-refused", "object": "chat.completion", "model": model,
                                           "choices": [{"index": 0, "message": {"role": "assistant", "content": None}, "finish_reason": "content_filter"}],
                                           "usage": usage})

    # ------------------------------------------------------------- formats

    async def send(self, body, stream, headers, base_url=None, session_tag=None):
        await asyncio.sleep(self.cfg.mock_latency_ms / 1000)
        self.targets.append((base_url, session_tag))
        uncached, read, written = self._usage(body, base_url or "")
        last = (body.get("messages") or [{}])[-1]
        if f"[refuse:{body.get('model')}]" in text_of(last.get("content")):
            return self._refusal(body, stream, uncached + read + written)
        text, tool = self._reply(body)
        out_tokens = max(1, len(text) // 4) + (12 if tool else 0)
        model = body.get("model", "mock")
        if self.format == "anthropic":
            usage = {
                "input_tokens": uncached,
                "cache_read_input_tokens": read,
                "cache_creation_input_tokens": written,
                "output_tokens": out_tokens,
            }
            if stream:
                return UpstreamResponse(200, events=self._anthropic_stream(model, text, tool, usage))
            content = [{"type": "text", "text": text}]
            if tool:
                content.append({"type": "tool_use", **tool})
            return UpstreamResponse(
                200,
                body={
                    "id": f"msg_{uuid.uuid4().hex[:24]}",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": content,
                    "stop_reason": "tool_use" if tool else "end_turn",
                    "stop_sequence": None,
                    "usage": usage,
                },
            )
        usage = {
            "prompt_tokens": uncached + read,
            "completion_tokens": out_tokens,
            "total_tokens": uncached + read + out_tokens,
            "prompt_tokens_details": {"cached_tokens": read},
        }
        if stream:
            return UpstreamResponse(200, events=self._openai_stream(model, text, tool, usage, body))
        message: dict = {"role": "assistant", "content": text}
        if tool:
            message["tool_calls"] = [
                {"id": tool["id"], "type": "function", "function": {"name": tool["name"], "arguments": json.dumps(tool["input"])}}
            ]
        return UpstreamResponse(
            200,
            body={
                "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool else "stop"}],
                "usage": usage,
            },
        )

    async def _anthropic_stream(self, model, text, tool, usage) -> AsyncIterator[SSEEvent]:
        start_usage = {**usage, "output_tokens": 1}
        yield event(
            {
                "type": "message_start",
                "message": {
                    "id": f"msg_{uuid.uuid4().hex[:24]}",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": start_usage,
                },
            },
            "message_start",
        )
        yield event({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}, "content_block_start")
        for word in text.split(" "):
            await asyncio.sleep(0)
            yield event({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": word + " "}}, "content_block_delta")
        yield event({"type": "content_block_stop", "index": 0}, "content_block_stop")
        if tool:
            yield event(
                {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": tool["id"], "name": tool["name"], "input": {}}},
                "content_block_start",
            )
            args = json.dumps(tool["input"])
            for i in range(0, len(args), 8):
                yield event(
                    {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": args[i : i + 8]}},
                    "content_block_delta",
                )
            yield event({"type": "content_block_stop", "index": 1}, "content_block_stop")
        yield event(
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use" if tool else "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": usage["output_tokens"]},
            },
            "message_delta",
        )
        yield event({"type": "message_stop"}, "message_stop")

    async def _openai_stream(self, model, text, tool, usage, body) -> AsyncIterator[SSEEvent]:
        cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        created = int(time.time())

        def chunk(delta: dict, finish: str | None = None) -> SSEEvent:
            return event({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                          "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})

        yield chunk({"role": "assistant", "content": ""})
        for word in text.split(" "):
            await asyncio.sleep(0)
            yield chunk({"content": word + " "})
        if tool:
            yield chunk({"tool_calls": [{"index": 0, "id": tool["id"], "type": "function", "function": {"name": tool["name"], "arguments": ""}}]})
            args = json.dumps(tool["input"])
            for i in range(0, len(args), 8):
                yield chunk({"tool_calls": [{"index": 0, "function": {"arguments": args[i : i + 8]}}]})
        yield chunk({}, "tool_calls" if tool else "stop")
        if (body.get("stream_options") or {}).get("include_usage"):
            yield event({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [], "usage": usage})
        yield SSEEvent(data="[DONE]")


async def _events(items: list[SSEEvent]) -> AsyncIterator[SSEEvent]:
    for ev in items:
        yield ev


# ------------------------------------------------------------------ load tests' fake provider

LOAD_TEST_BACKEND = "load-test"  # the fake's name, on its ledger rows (loadtest.py)
# The profile a load test's requests ask of the fake, in headers the gateway reads only on a load test's key: each is
# (header, default, lowest, highest). Out of range is clamped, not refused: the fake is a test instrument.
FAKE_TTFT = ("x-meritorder-fake-ttft-ms", 400, 0, 10_000)
FAKE_TPS = ("x-meritorder-fake-tokens-per-second", 80, 1, 2_000)
FAKE_OUTPUT = ("x-meritorder-fake-output-tokens", 200, 1, 4_000)
FAKE_EVENTS_PER_SECOND = 50  # at most this many stream events a second: tokens are sent in groups above it


def _knob(headers: dict, spec: tuple[str, int, int, int]) -> int:
    name, default, low, high = spec
    try:
        value = int(float(headers.get(name, default)))
    except (TypeError, ValueError):
        value = default
    return min(max(value, low), high)


def fake_profile(headers: dict) -> tuple[int, int, int]:
    """(time to first token in ms, tokens a second, output tokens) a load test's request asked for, clamped."""
    return _knob(headers, FAKE_TTFT), _knob(headers, FAKE_TPS), _knob(headers, FAKE_OUTPUT)


def _rough_tokens(body: dict) -> int:
    """The prompt's size for the fake's usage: four characters a token, from the text alone (cheap at any rate)."""
    def size(v) -> int:
        if isinstance(v, str):
            return len(v)
        if isinstance(v, list):
            return sum(size(x) for x in v)
        if isinstance(v, dict):
            return sum(size(x) for k, x in v.items() if k in ("text", "content", "arguments", "input"))
        return 0

    return max(1, (size(body.get("system")) + size(body.get("messages"))) // 4)


class LoadTestBackend(MockBackend):
    """The provider a load test's requests reach instead of the route's real one (proxy.py): it speaks the real route's
    format and answers with the time to first token, speed and length the request's headers ask for (fake_profile). It
    keeps no state, so every gateway process can make its own."""

    def __init__(self, fmt: str):
        super().__init__(BackendConfig(name=LOAD_TEST_BACKEND, kind="mock", format=fmt, mock_latency_ms=0))

    async def send(self, body, stream, headers, base_url=None, session_tag=None):
        ttft_ms, tps, n = fake_profile(headers or {})
        limit = body.get("max_tokens") or body.get("max_completion_tokens")
        if isinstance(limit, int) and limit > 0:
            n = min(n, limit)
        prompt, model = _rough_tokens(body), body.get("model", "mock")
        if not stream:
            await asyncio.sleep(ttft_ms / 1000 + n / tps)
            text = "lorem " * n
            if self.format == "anthropic":
                return UpstreamResponse(200, body={"id": f"msg_{uuid.uuid4().hex[:24]}", "type": "message", "role": "assistant", "model": model,
                                                   "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
                                                   "usage": {"input_tokens": prompt, "output_tokens": n}})
            return UpstreamResponse(200, body={"id": f"chatcmpl-{uuid.uuid4().hex[:24]}", "object": "chat.completion", "created": int(time.time()),
                                               "model": model, "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                                                            "finish_reason": "stop"}],
                                               "usage": {"prompt_tokens": prompt, "completion_tokens": n, "total_tokens": prompt + n}})
        return UpstreamResponse(200, events=self._paced(model, prompt, ttft_ms, tps, n, body))

    async def _paced(self, model: str, prompt: int, ttft_ms: int, tps: int, n: int, body: dict) -> AsyncIterator[SSEEvent]:
        """The reply's events on the profile's clock: the first after ttft_ms, the last at ttft_ms + n / tps."""
        loop = asyncio.get_running_loop()
        start = loop.time() + ttft_ms / 1000
        group = max(1, -(-tps // FAKE_EVENTS_PER_SECOND))
        anthropic = self.format == "anthropic"
        cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"

        def chunk(delta: dict, finish: str | None = None) -> SSEEvent:
            return event({"id": cid, "object": "chat.completion.chunk", "created": 0, "model": model,
                          "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})

        await asyncio.sleep(max(0.0, start - loop.time()))
        if anthropic:
            yield event({"type": "message_start", "message": {"id": f"msg_{uuid.uuid4().hex[:24]}", "type": "message", "role": "assistant",
                                                              "model": model, "content": [], "stop_reason": None, "stop_sequence": None,
                                                              "usage": {"input_tokens": prompt, "output_tokens": 1}}}, "message_start")
            yield event({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}, "content_block_start")
        else:
            yield chunk({"role": "assistant", "content": ""})
        sent = 0
        while sent < n:
            k = min(group, n - sent)
            if anthropic:
                yield event({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "lorem " * k}}, "content_block_delta")
            else:
                yield chunk({"content": "lorem " * k})
            sent += k
            if sent < n:
                await asyncio.sleep(max(0.0, start + sent / tps - loop.time()))
        await asyncio.sleep(max(0.0, start + n / tps - loop.time()))
        if anthropic:
            yield event({"type": "content_block_stop", "index": 0}, "content_block_stop")
            yield event({"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": n}},
                        "message_delta")
            yield event({"type": "message_stop"}, "message_stop")
            return
        yield chunk({}, "stop")
        # Usage always, as the HTTP backend always asks a real one for it (backends/http.py)
        yield event({"id": cid, "object": "chat.completion.chunk", "created": 0, "model": model, "choices": [],
                     "usage": {"prompt_tokens": prompt, "completion_tokens": n, "total_tokens": prompt + n}})
        yield SSEEvent(data="[DONE]")
