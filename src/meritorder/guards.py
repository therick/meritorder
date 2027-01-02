"""HTTP guards: request body size limits, who's asking before an admin request's body is read, and security headers
for the console.

Body limits are enforced before a handler reads the body. A body nested too deeply to walk (hundreds of arrays inside
each other) is answered with 400 rather than a 500.

LLM requests can be large (long agent histories, base64 images), so the API default is generous:
32 MB, Anthropic's own request limit (``MERITORDER_MAX_BODY_MB``). Endpoints that take small
bodies, including the unauthenticated sign-in exchange and OAuth endpoints, get much smaller limits; batch uploads get the
providers' own (512 MB a file, 256 MB a message batch), and documents for OCR Mistral's (a 50 MB file, sent as base64).
"""

from __future__ import annotations

import asyncio
import json
import os

from . import trail

# /auth/ and /oauth/ answer without a key (sign-in, an agent's client registration and token exchange): what they take is
# a few fields, and 32 MB of nested JSON costs some 700 MB to parse.
SMALL = (("/auth/", 64 * 1024), ("/oauth/", 64 * 1024), ("/scim/", 1024 * 1024))
# Batches carry many requests in one body, up to the providers' own limits: OpenAI's Files API takes 512 MB a file, and
# Anthropic's Message Batches 256 MB a batch.
# A document for OCR may be 50 MB (Mistral's limit), a third more as a base64 data URI. Audio to transcribe: OpenAI takes
# 25 MB, Mistral more; 100 MB covers an hour of 192 kbit/s MP3. Images to edit (up to 16, as data URIs) likewise.
LARGE = (("/v1/files", 512 * 1024 * 1024), ("/v1/messages/batches", 256 * 1024 * 1024), ("/v1/ocr", 72 * 1024 * 1024),
         ("/v1/audio/transcriptions", 100 * 1024 * 1024), ("/v1/images/edits", 100 * 1024 * 1024))


def max_body_bytes() -> int:
    """The API's default body limit, which a WebSocket message (the Responses API's) gets too."""
    return int(float(os.environ.get("MERITORDER_MAX_BODY_MB", "32")) * 1024 * 1024)


class _TooLarge(Exception):
    pass


def _limit(path: str, default: int) -> int:
    return next((n for prefix, n in SMALL + LARGE if path.startswith(prefix)), default)


async def _answer(send, status: int, kind: str, message: str) -> None:
    body = json.dumps({"type": "error", "error": {"type": kind, "message": message}}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


async def _reject(send, limit: int) -> None:
    await _answer(send, 413, "request_too_large", f"request body is over the {limit:,}-byte limit")


class BodyLimit:
    """ASGI middleware: 413 for a declared Content-Length over the limit, or once a streamed
    (chunked) body passes it; 400 for a body nested deeper than the code that reads it can follow."""

    def __init__(self, app, max_bytes: int | None = None):
        self.app = app
        self.default = max_bytes if max_bytes is not None else max_body_bytes()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = _limit(scope.get("path", ""), self.default)
        for name, value in scope.get("headers") or []:
            if name == b"content-length":
                try:
                    if int(value) > limit:
                        return await _reject(send, limit)
                except ValueError:
                    return await _reject(send, limit)
        seen = 0
        started = False

        async def counted():
            nonlocal seen
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body") or b"")
                if seen > limit:
                    raise _TooLarge
            return msg

        async def tracked(msg):
            nonlocal started
            if msg["type"] == "http.response.start":
                started = True
            await send(msg)

        try:
            await self.app(scope, counted, tracked)
        except _TooLarge:
            if not started:
                await _reject(send, limit)
        except RecursionError:
            # JSON nested hundreds of levels deep parses, then overflows the stack wherever the request is walked (token
            # counting, translation between formats, serializing it for the provider). No real request looks like that.
            if started or not seen:
                raise  # nothing to say any more, or not about a body: the server's own 500
            await _answer(send, 400, "invalid_request_error", "the request body is nested too deeply")


AUTH_FIRST = ("/v1/admin",)  # every route under these needs a signed-in person or a key


SERVER_CUT = "graceful shutdown exceeded"  # in the message uvicorn cancels a request's task with, when its time to stop is over


def server_cut(e: BaseException) -> bool:
    """Whether a request's task was canceled by the server stopping (and not by its client going away)."""
    return isinstance(e, asyncio.CancelledError) and any(SERVER_CUT in str(a) for a in e.args)


class Stopping:
    """ASGI middleware, outermost: what happens to a request still open when the server's time to stop is over
    (`serve --shutdown-seconds`) and it cancels the request's task.

    It notes that on the gateway (``stopping``) the moment the cancellation arrives, before anything inside has seen
    it: a stream's ledger row then says "gateway stopping", not "client disconnected" (the stream itself is canceled
    by Starlette's task group, with no word of why). And it ends the request quietly: a response not yet started is
    answered 503, one under way is ended, and the cancellation stops here, where the server would log it as an
    "Exception in ASGI application" with a traceback for every open request."""

    def __init__(self, app, gateway):
        self.app, self.gateway = app, gateway

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        sent = {"started": False, "done": False}

        async def recv():
            try:
                return await receive()
            except asyncio.CancelledError as e:
                if server_cut(e):
                    self.gateway.stopping = True
                raise

        async def snd(message):
            if message["type"] == "http.response.start":
                sent["started"] = True
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                sent["done"] = True
            await send(message)

        try:
            await self.app(scope, recv, snd)
        except asyncio.CancelledError as e:
            by_admin = (c := trail.current()) is not None and c.cut and not server_cut(e)  # a kill switch (stops.cut)
            if not server_cut(e) and not by_admin:
                raise
            if not by_admin:
                self.gateway.stopping = True
            status, kind, message = ((403, "permission_error", self.gateway.stops.refusal(c.principal) or "stopped by an admin") if by_admin
                                     else (503, "overloaded_error", "this gateway is stopping; send the request again"))
            task = asyncio.current_task()
            while task is not None and task.cancelling():
                task.uncancel()  # taken here: the request ends below, and nothing further is to be canceled
            try:
                async with asyncio.timeout(2):
                    if not sent["started"]:
                        body = json.dumps({"error": {"message": message, "type": kind, "code": status}}).encode()
                        await send({"type": "http.response.start", "status": status,
                                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                                *([] if by_admin else [(b"retry-after", b"1")]), (b"connection", b"close")]})
                        await send({"type": "http.response.body", "body": body, "more_body": False})
                    elif not sent["done"]:
                        await send({"type": "http.response.body", "body": b"", "more_body": False})
            except Exception:  # noqa: BLE001 (the connection may be gone, or the response one that can't end here)
                pass


class AuthFirst:
    """ASGI middleware: a request to the admin API is authenticated before its body is read. FastAPI reads and
    validates a route's body before the handler runs, so without this a caller with no key could have the gateway parse
    32 MB of JSON (some 700 MB of memory when it's deeply nested) and be told what's wrong with it (422). With it, such a
    request is answered 401 from its headers alone. The handler still checks who it is and what their role allows.
    ``authenticate``: (starlette Request) -> a principal, raising auth.AuthError."""

    def __init__(self, app, authenticate):
        self.app, self.authenticate = app, authenticate

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if not any(path == p or path.startswith(p + "/") for p in AUTH_FIRST):
            return await self.app(scope, receive, send)
        from starlette.requests import Request

        from .auth import AuthError

        try:
            await self.authenticate(Request(scope))
        except AuthError as e:
            body = json.dumps({"detail": e.message}).encode()  # as the handlers' own refusals (HTTPException) read
            await send({"type": "http.response.start", "status": e.status,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            return await send({"type": "http.response.body", "body": body})
        await self.app(scope, receive, send)


# The console is a static single-page app that only talks to its own origin. Mantine injects <style>
# tags, hence 'unsafe-inline' for styles (scripts stay 'self' only).
CONSOLE_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
               "font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; "
               "frame-ancestors 'none'")
_CONSOLE_HEADERS = [(b"content-security-policy", CONSOLE_CSP.encode()), (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer")]


class SecurityHeaders:
    """ASGI middleware: nosniff everywhere; on the console (/ui) and the help page, a strict CSP and no framing, so another
    site can't load it in a frame and trick an admin into clicking "Stop all GPUs"."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        console = path.startswith("/ui") or path == "/help" or path.startswith("/help/")
        api_docs = path in ("/docs", "/redoc")  # only served with MERITORDER_API_DOCS=on (app.py): never in a frame

        async def with_headers(msg):
            if msg["type"] == "http.response.start":
                headers = list(msg.get("headers") or [])
                headers.append((b"x-content-type-options", b"nosniff"))
                if console:
                    headers.extend(_CONSOLE_HEADERS)
                elif api_docs:
                    headers.extend([(b"x-frame-options", b"DENY"), (b"referrer-policy", b"no-referrer")])
                msg = {**msg, "headers": headers}
            await send(msg)

        await self.app(scope, receive, with_headers)
