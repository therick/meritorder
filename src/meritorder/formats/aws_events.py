"""Claude's stream on Amazon Bedrock's ``bedrock-runtime`` endpoint (InvokeModelWithResponseStream).

The events are the Messages API's own, each wrapped in AWS's binary event-stream framing (length, headers, checksums)
as ``{"bytes": "<base64 of the event's JSON>"}``. Here they become the server-sent events the rest of the gateway reads.
An exception in the stream becomes Anthropic's ``error`` event, so failover treats it as it does any provider's."""

from __future__ import annotations

import base64
import json
from typing import AsyncIterator

import httpx

from .sse import SSEEvent, event

METRICS = "amazon-bedrock-invocationMetrics"  # Bedrock's own field on the last event; not part of the Messages API
_ERRORS = {"throttlingexception": "rate_limit_error", "serviceunavailableexception": "overloaded_error",
           "modeltimeoutexception": "timeout_error", "validationexception": "invalid_request_error",
           "internalserverexception": "api_error", "modelstreamerrorexception": "api_error"}


def _error(kind: str, message: str) -> SSEEvent:
    return event({"type": "error", "error": {"type": _ERRORS.get(kind.lower(), "api_error"), "message": message or kind or "stream error"}},
                 "error")


def _read(headers: dict, payload: bytes) -> SSEEvent | None:
    kind = headers.get(":message-type")
    if kind == "error":  # the service's own failure: no body, all in the headers
        return _error(str(headers.get(":error-code") or ""), str(headers.get(":error-message") or ""))
    try:
        d = json.loads(payload) if payload else {}
    except ValueError:
        d = {}
    d = d if isinstance(d, dict) else {}
    if kind == "exception":
        return _error(str(headers.get(":exception-type") or ""), str(d.get("message") or d.get("originalMessage") or ""))
    if headers.get(":event-type") != "chunk" or not d.get("bytes"):
        return None
    data = json.loads(base64.b64decode(d["bytes"]))
    if not isinstance(data, dict):
        return None
    data.pop(METRICS, None)
    return event(data, data.get("type"))


async def iter_aws_events(chunks: AsyncIterator[bytes], name: str) -> AsyncIterator[SSEEvent]:
    """``chunks``: the response's bytes, cut anywhere. A damaged frame ends the stream as a broken connection would."""
    from botocore.eventstream import EventStreamBuffer, ParserError

    buf = EventStreamBuffer()
    async for chunk in chunks:
        buf.add_data(chunk)
        try:
            for message in buf:
                if (ev := _read(message.headers, message.payload)) is not None:
                    yield ev
        except (ParserError, ValueError) as e:
            raise httpx.ReadError(f"{name}: unreadable event stream: {type(e).__name__}: {e}") from e
