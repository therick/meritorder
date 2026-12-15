"""Exact-match response cache (opt-in).

Useful for chatbots, RAG, evals, and repeated pipeline calls; rarely hits for
coding agents, where every turn is unique. This is the one feature that stores
response content: entries live in Redis with a TTL, scoped to a team or a user
so cached answers never cross that boundary.

Enable per team (``response_cache: {enabled: true}``) or per request with
``X-MeritOrder-Cache: on``; ``off`` always bypasses it.
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel

from . import datapolicy
from .formats.sse import SSEEvent, event

_IGNORED = {"stream", "stream_options", "metadata", "user"}
# Request headers that change where a request goes (the model `auto` picks, the backends it may use): part of the key, so a
# reply made for one isn't served for another.
ROUTING_HEADERS = ("x-route-floor", "x-route-hint", "x-meritorder-priority", "x-meritorder-backend",
                   "x-meritorder-zero-retention", "x-meritorder-allowed-providers", "x-meritorder-hipaa")
# How a reply ends when the model finished it itself (either format's word for it). Only these are kept: one cut off by
# max_tokens or stopped by a content filter would be served again as if it were the answer.
NATURAL_FINISH = {"stop", "tool_calls", "function_call", "end_turn", "stop_sequence", "tool_use"}


class ResponseCacheConfig(BaseModel):
    enabled: bool = False
    ttl_seconds: int = 3600
    scope: Literal["team", "user"] = "team"


def wanted(cfg: ResponseCacheConfig, headers: dict[str, str]) -> bool:
    if datapolicy.no_content_kept(datapolicy.from_headers(headers)):
        return False  # HIPAA (docs/guides/speech-and-hipaa.md): no copy of a reply is kept, whatever the team or the caller asks
    h = (headers.get("x-meritorder-cache") or "").lower()
    if h == "off":
        return False
    return h == "on" or cfg.enabled


def cache_key(fmt: str, body: dict, team: str, user: str, cfg: ResponseCacheConfig, headers: dict[str, str] | None = None) -> str:
    """``headers``: the request's, for the ones that change its route (ROUTING_HEADERS)."""
    scope = [team] if cfg.scope == "team" else [team, user]  # a list: no team or user name can read as another scope
    canon = {k: v for k, v in body.items() if k not in _IGNORED}
    route = {h: v.strip().lower() for h in ROUTING_HEADERS if (v := (headers or {}).get(h))}
    raw = json.dumps([fmt, scope, canon, route], sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()  # half an emoji is hashed too
    return f"rc:{digest}"


def cacheable(fmt: str, resp: dict) -> bool:
    """A reply worth serving again: the model finished it itself (NATURAL_FINISH), in every choice."""
    if fmt == "anthropic":
        return resp.get("stop_reason") in NATURAL_FINISH
    choices = resp.get("choices")
    if not isinstance(choices, list):
        return True  # not a chat reply (a transcription, media.py): nothing in it says it was cut short
    return bool(choices) and all(isinstance(c, dict) and c.get("finish_reason") in NATURAL_FINISH for c in choices)


def replay_stream(fmt: str, resp: dict, include_usage: bool = False) -> list[SSEEvent]:
    """Turn a stored complete response into a stream in the client's format. ``include_usage``: the Chat Completions
    request set ``stream_options.include_usage``, so the stream ends with the usage chunk its client waits for."""
    if fmt == "anthropic":
        message = {**resp, "content": []}
        events = [event({"type": "message_start", "message": message}, "message_start")]

        def delta(i: int, d: dict) -> None:
            events.append(event({"type": "content_block_delta", "index": i, "delta": d}, "content_block_delta"))

        # Every block, in order, each as the API streams it: a block left out would leave a gap in the indexes, which
        # the SDKs don't accept, and a thinking block has to come back whole (with its signature) to be sent again.
        for i, block in enumerate(b for b in resp.get("content") or [] if isinstance(b, dict)):
            kind = block.get("type")
            if kind == "text":
                start = {**block, "text": ""}
                start.pop("citations", None)
            elif kind == "tool_use":
                start = {**block, "input": {}}
            elif kind == "thinking":
                start = {**block, "thinking": "", "signature": ""}
            else:
                start = block  # redacted thinking, server tools and their results: these come whole in the start event
            events.append(event({"type": "content_block_start", "index": i, "content_block": start}, "content_block_start"))
            if kind == "text":
                delta(i, {"type": "text_delta", "text": block.get("text", "")})
                for c in block.get("citations") or []:
                    delta(i, {"type": "citations_delta", "citation": c})
            elif kind == "tool_use":
                delta(i, {"type": "input_json_delta", "partial_json": json.dumps(block.get("input") or {})})
            elif kind == "thinking":
                if block.get("thinking"):
                    delta(i, {"type": "thinking_delta", "thinking": block["thinking"]})
                delta(i, {"type": "signature_delta", "signature": block.get("signature") or ""})
            events.append(event({"type": "content_block_stop", "index": i}, "content_block_stop"))
        events.append(event({"type": "message_delta", "delta": {"stop_reason": resp.get("stop_reason"), "stop_sequence": None},
                             "usage": {"output_tokens": (resp.get("usage") or {}).get("output_tokens", 0)}}, "message_delta"))
        events.append(event({"type": "message_stop"}, "message_stop"))
        return events
    base = {"id": resp.get("id"), "object": "chat.completion.chunk", "created": resp.get("created"), "model": resp.get("model")}
    choices = [c for c in resp.get("choices") or [] if isinstance(c, dict)] or [{}]
    events, ends = [], []
    # Every choice (a reply to ``n`` above 1 has several) under its own index, with all its message said: reasoning, a
    # refusal, annotations and whatever else the provider put there, not the text and tool calls alone.
    for n, choice in enumerate(choices):
        index = choice.get("index") if isinstance(choice.get("index"), int) else n
        msg = choice.get("message") or {}
        delta: dict = {"role": "assistant", "content": msg.get("content") or ""}
        delta.update({k: v for k, v in msg.items() if k not in ("role", "content", "tool_calls") and v is not None})
        if msg.get("tool_calls"):
            delta["tool_calls"] = [{**tc, "index": i} for i, tc in enumerate(msg["tool_calls"])]
        first = {"index": index, "delta": delta, "finish_reason": None}
        if choice.get("logprobs") is not None:
            first["logprobs"] = choice["logprobs"]
        events.append(event({**base, "choices": [first]}))
        ends.append(event({**base, "choices": [{"index": index, "delta": {}, "finish_reason": choice.get("finish_reason") or "stop"}]}))
    events += ends
    if include_usage and resp.get("usage"):
        events.append(event({**base, "choices": [], "usage": resp["usage"]}))
    return [*events, SSEEvent(data="[DONE]")]
