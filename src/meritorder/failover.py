"""Catching provider failures that arrive after a 200, so the request can still go to another source.

Anthropic reports overload inside a stream that has already started (``event: error`` with
``overloaded_error``), and OpenAI-compatible providers (OpenRouter in particular) send ``{"error": ...}``
chunks, or a 200 JSON body that is only an error. Nothing has reached the client at that point, so the
gateway reads the start of each stream (up to its first content) before committing to it, and turns these
into a :class:`BackendError` the fallback loop handles like any other failure.

The wait for content is limited (``routing.stream_commit_seconds``): a model may reason for a minute or more before
its first token, and a client, or a proxy in front of the gateway, that sees no bytes for that long gives up. Past
the limit the stream is the client's as it is, and the gateway sends keepalives until content comes (proxy.py).
"""

from __future__ import annotations

import asyncio
import time

import httpx

from .backends.base import BackendError, UpstreamResponse
from .formats.sse import SSEEvent

_TYPE_STATUS = {"overloaded_error": 529, "rate_limit_error": 429, "api_error": 500, "server_error": 500, "timeout_error": 504,
                "service_unavailable": 503, "service_unavailable_error": 503, "insufficient_quota": 429, "not_found_error": 404,
                "authentication_error": 401, "permission_error": 403, "invalid_request_error": 400,
                "rate_limit_exceeded": 429, "model_not_found": 404}
_PEEK_LIMIT = 200  # events; a stream that hasn't shown content by then is committed to anyway


class CutOff(Exception):
    """An upstream stream ended without the event that ends a reply: it was cut off, not finished."""


class Reader:
    """An upstream's events, one at a time, with a wait that can give up without giving up the read: the read under way
    goes on (cancelling it would close the stream), and the next call takes its result."""

    def __init__(self, events) -> None:
        self.it = events.__aiter__()
        self.pending: asyncio.Future | None = None

    async def next(self, timeout: float | None = None) -> SSEEvent | None:
        """The next event; None when none came within ``timeout`` seconds. StopAsyncIteration at the stream's end."""
        if self.pending is None:
            if timeout is None:
                return await self.it.__anext__()
            self.pending = asyncio.ensure_future(self.it.__anext__())
        if timeout is not None:
            done, _ = await asyncio.wait({self.pending}, timeout=timeout)
            if not done:
                return None
        task, self.pending = self.pending, None
        return await task

    async def stop(self) -> None:
        """Give up the read under way, once the stream is closed. The read is cancelled even when this is itself
        cancelled while it waits for that (a client that went away)."""
        task, self.pending = self.pending, None
        if task is None:
            return
        task.add_done_callback(lambda t: t.cancelled() or t.exception())  # read, so it isn't reported as never retrieved
        if not task.done():
            task.cancel()
            await asyncio.wait({task})


def _status(err: dict) -> int:
    code = err.get("code")
    if isinstance(code, int) and 400 <= code < 600:
        return code
    if isinstance(code, str) and code.isdigit() and 400 <= int(code) < 600:
        return int(code)
    for key in ("code", "type"):  # OpenAI's code is the more specific one: type "tokens", code "rate_limit_exceeded"
        status = _TYPE_STATUS.get(str(err.get(key) or ""))
        if status:
            return status
    return 502


def error_in(data: dict | None, fmt: str) -> tuple[int, str] | None:
    """The provider's error in a stream event or a 200 body, as (status, message); None if it isn't one."""
    if not isinstance(data, dict):
        return None
    if fmt == "anthropic":
        if data.get("type") != "error":
            return None
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        return _status(err), str(err.get("message") or "upstream error")
    err = data.get("error")
    if err and not data.get("choices") and not data.get("data"):
        err = err if isinstance(err, dict) else {"message": str(err)}
        return _status(err), str(err.get("message") or "upstream error")
    choice = (data.get("choices") or [{}])[0] if isinstance(data.get("choices"), list) and data.get("choices") else {}
    if choice.get("finish_reason") == "error":  # OpenRouter: the upstream provider failed mid-request
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        return _status(err), str(err.get("message") or "upstream provider error")
    return None


def _started(ev: SSEEvent, fmt: str) -> bool:
    """Content (or the end) has arrived: from here on, the stream is the client's."""
    if ev.data.strip() == "[DONE]":
        return True
    d = ev.json() or {}
    if fmt == "anthropic":
        return d.get("type") in ("content_block_delta", "message_delta", "message_stop")
    choices = d.get("choices") or []
    if not choices:
        return bool(d.get("usage"))
    c = choices[0] or {}
    delta = c.get("delta") or {}
    return bool(c.get("finish_reason") or any(delta.get(k) for k in ("content", "tool_calls", "reasoning", "reasoning_content",
                                                                      "refusal", "function_call")))


def check_body(resp: UpstreamResponse, fmt: str, backend: str) -> None:
    found = error_in(resp.body, fmt)
    if found:
        status, message = found
        raise BackendError(status, f"{backend}: {message}", body=resp.body, retryable=status >= 500 or status in (408, 429),
                           said=message)


async def start_stream(resp: UpstreamResponse, fmt: str, backend: str, first_event_timeout: float | None,
                       commit_after: float | None = None) -> UpstreamResponse:
    """Read a stream up to its first content. An error before then, no event at all within ``first_event_timeout``
    seconds, or a stream that ends before any content raises BackendError (after closing the upstream stream).

    ``commit_after``: how long to wait for content, in seconds from now (the backend has answered 200). Past that the
    stream is returned as it is, with ``content_started`` False: the client gets what came so far and keepalives, and
    a failure from then on is reported in the stream, not sent to another source."""
    assert resp.events is not None
    src = Reader(resp.events)
    buffered: list[SSEEvent] = []
    t0 = time.monotonic()
    first = t0 + first_event_timeout if first_event_timeout else None
    commit = t0 + commit_after if commit_after else None
    started = False

    def no_response() -> BackendError:
        return BackendError(504, f"{backend}: no response within {first_event_timeout:.0f}s", retryable=True)

    try:
        while len(buffered) < _PEEK_LIMIT:
            waits = [t for t in (None if buffered else first, commit) if t is not None]
            try:
                ev = await src.next(max(0.001, min(waits) - time.monotonic()) if waits else None)
            except StopAsyncIteration:
                # No content and no end of a reply: cut off. Another source can still take the request.
                raise BackendError(502, f"{backend}: the stream ended before any content", retryable=True)
            if ev is None:
                now = time.monotonic()
                if first is not None and not buffered and now >= first:
                    raise no_response()
                if commit is not None and now >= commit:
                    break
                continue
            buffered.append(ev)
            found = error_in(ev.json(), fmt)
            if found:
                status, message = found
                raise BackendError(status, f"{backend}: {message}", retryable=status >= 500 or status in (408, 429), said=message)
            if _started(ev, fmt):
                started = True
                break
    except httpx.HTTPError as e:
        await resp.aclose()
        raise BackendError(502, f"{backend}: stream broke before any content: {type(e).__name__}: {e}", retryable=True)
    except BaseException:  # a BackendError from above, or the request was cancelled while this waited
        try:
            await resp.aclose()
        finally:  # a cancelled request cancels every wait here: the read under way is given up all the same
            await src.stop()
        raise

    async def replay():
        try:
            for ev in buffered:
                yield ev
            if not buffered and first is not None:
                # Committed to before anything came: the limit on a stream that never starts still holds.
                ev = await src.next(max(0.001, first - time.monotonic()))
                if ev is None:
                    raise no_response()
                yield ev
            while True:
                try:
                    ev = await src.next()
                except StopAsyncIteration:
                    return
                yield ev
        finally:
            await src.stop()

    resp.events = replay()
    resp.content_started = started
    return resp
