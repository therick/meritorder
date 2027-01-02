"""HTTP backends for the two wire formats every provider we support speaks, and the native APIs (OpenAI's Responses,
Gemini's generateContent) that some models need, converted to and from Chat Completions at the backend."""

from __future__ import annotations

import asyncio
import email.utils
import json
import os
import time
from urllib.parse import quote

import httpx

from ..cache_shaping import explicit_marker
from ..config import BackendConfig
from ..containers import valid_id
from ..formats import gemini_upstream as gemini
from ..formats.aws_events import iter_aws_events
from ..formats.assemble import anthropic_message, openai_completion, plain_content
from ..formats.responses_upstream import PROVIDER_CHAIN, chat_to_responses_request, responses_to_chat_completion, to_chat_stream
from ..formats.sse import event, iter_sse
from ..formats.translate import UsageTracker
from .auth import BackendAuthProvider
from .base import RETRYABLE_STATUS, Backend, BackendError, UpstreamResponse
from .pools import PoolSet
from ..guards import LARGE

# The most a backend's answer may be once decompressed: the largest body the gateway itself takes (a batch file). A
# backend at a base_url an admin chose can't make a gateway hold more than that (a gzip bomb, an endless event stream).
MAX_RESPONSE_BYTES = max(n for _, n in LARGE)


async def capped(chunks, name: str, limit: int | None = None):
    """``chunks`` (decoded bytes) until they pass ``limit`` in all; then a read error, as a connection that broke off."""
    limit = MAX_RESPONSE_BYTES if limit is None else limit
    total = 0
    async for chunk in chunks:
        total += len(chunk)
        if total > limit:
            raise httpx.ReadError(f"{name}: the response is over {limit:,} bytes")
        yield chunk


async def read_capped(resp: httpx.Response, name: str) -> bytes:
    return b"".join([c async for c in capped(resp.aiter_bytes(), name)])


async def _plain_events(events):
    """An OpenAI-format stream with each delta's content as a string (see ``plain_content``)."""
    async for ev in events:
        d = ev.json()
        choices = d.get("choices") if d else None
        if choices and any(isinstance(c, dict) and isinstance((c.get("delta") or {}).get("content"), list) for c in choices):
            yield event(plain_content(d), ev.event)
        else:
            yield ev


def _lost_previous(e: BackendError) -> bool:
    """The Responses API refused a previous_response_id it doesn't have (OpenAI: 400 "Previous response with id ... not
    found", param previous_response_id)."""
    err = (e.body or {}).get("error") if isinstance(e.body, dict) else None
    param = err.get("param") if isinstance(err, dict) else None
    return e.status in (400, 404) and (param == "previous_response_id" or "previous response" in (e.message or "").lower())


async def _note_response_id(events, resp: UpstreamResponse):
    """Pass a Responses API stream through, noting the response's id from its first event (response.created)."""
    async for ev in events:
        if resp.provider_response_id is None:
            d = ev.json()
            if isinstance(d, dict) and d.get("type") in ("response.created", "response.in_progress", "response.completed"):
                resp.provider_response_id = (d.get("response") or {}).get("id") or None
        yield ev


def _said(body: dict | None, raw: bytes) -> str:
    """What the provider said in an error answer, in its own words: "" when it sent nothing."""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        if isinstance(err, str):
            return err
        if body.get("message"):
            return str(body["message"])
    return raw[:500].decode(errors="replace").strip()


def _error_message(body: dict | None, raw: bytes) -> str:
    return _said(body, raw) or "upstream error"


def retry_after(headers: httpx.Headers) -> float | None:
    """Seconds the provider asks us to wait: Retry-After (seconds or an HTTP date) or retry-after-ms."""
    ms = headers.get("retry-after-ms")
    try:
        if ms:
            return max(0.0, float(ms) / 1000)
        value = headers.get("retry-after")
        if not value:
            return None
        if value.strip().replace(".", "", 1).isdigit():
            return max(0.0, float(value))
        when = email.utils.parsedate_to_datetime(value)
        return max(0.0, when.timestamp() - time.time())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


# Anthropic's SDKs refuse a non-streaming request that could run past 10 minutes: more than 21,333 output tokens at
# their estimate of 128,000 an hour. Past that (or with no limit at all), the gateway streams from the provider and
# assembles the reply for a client that didn't ask to stream, so a long answer isn't lost to an idle-connection timeout.
LONG_REPLY_TOKENS = 21_333


def runs_long(max_tokens) -> bool:
    try:
        return max_tokens is None or int(max_tokens) > LONG_REPLY_TOKENS
    except (TypeError, ValueError):
        return True


class HTTPBackend(Backend):
    def __init__(self, cfg: BackendConfig, auth: BackendAuthProvider):
        super().__init__(cfg)
        self.auth = auth
        # Many small connection pools, not one big one (pools.py): httpx's pool does work for every connection it holds
        # each time a request starts or ends, so one pool of hundreds of streams spends its time on that.
        self.pools = PoolSet(httpx.Timeout(cfg.timeout_seconds, connect=10.0),
                             int(os.environ.get("MERITORDER_UPSTREAM_MAX_CONNECTIONS", "2000")),
                             int(os.environ.get("MERITORDER_UPSTREAM_KEEPALIVE", "200")))

    @property
    def client(self) -> httpx.AsyncClient:
        """One of the backend's pools, in turn; take it once per request (build and send on the same one)."""
        return self.pools.next()

    @client.setter
    def client(self, client: httpx.AsyncClient) -> None:  # tests: one client of their own (a MockTransport)
        self.pools = PoolSet.of(client)

    def open_requests(self) -> int:
        return self.pools.open()

    async def close(self) -> None:
        await self.pools.aclose()

    def _status(self, resp: httpx.Response, raw: bytes) -> int:
        """An error answer's status, as the gateway counts it."""
        return resp.status_code

    def _streams(self, content_type: str) -> bool:
        return "event-stream" in content_type

    def _events(self, chunks):
        return iter_sse(chunks)

    async def _post(self, url: str, body: dict, headers: dict[str, str], stream: bool, assemble: bool = False) -> UpstreamResponse:
        """``assemble``: a stream the gateway will read whole (see ``_collect``), so a provider that answers it with
        something other than an event stream (a JSON body, often an error reported with status 200) is read as the
        non-streaming reply it is."""
        try:
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        except UnicodeEncodeError:  # a lone surrogate (half an emoji) is valid JSON but not UTF-8: send it escaped
            data = json.dumps(body, separators=(",", ":")).encode()
        hdrs = {"content-type": "application/json", **self.cfg.extra_headers, **headers}
        raw = b""
        try:
            hdrs = await self.auth.apply("POST", url, hdrs, data)
            client = self.client
            request = client.build_request("POST", url, content=data, headers=hdrs)
            limit = self.cfg.first_byte_timeout() if stream else None
            # Always streamed, so every body is read through read_capped (a whole one too, below).
            resp = await (asyncio.wait_for(client.send(request, stream=True), limit) if limit
                          else client.send(request, stream=True))
            if not stream or resp.status_code >= 400:
                try:
                    raw = await read_capped(resp, self.name)
                finally:
                    await resp.aclose()
        except httpx.ConnectTimeout:
            raise BackendError(504, f"{self.name}: request timed out", retryable=True, unreachable=True)
        except (httpx.TimeoutException, asyncio.TimeoutError):
            raise BackendError(504, f"{self.name}: request timed out", retryable=True)
        except httpx.ConnectError as e:
            raise BackendError(502, f"{self.name}: {type(e).__name__}: {e}", retryable=True, unreachable=True)
        except httpx.HTTPError as e:
            raise BackendError(502, f"{self.name}: {type(e).__name__}: {e}", retryable=True)
        except Exception as e:  # credential errors and the like
            raise BackendError(502, f"{self.name}: {type(e).__name__}: {e}", retryable=True)

        if resp.status_code >= 400:
            try:
                err_body = json.loads(raw)
            except json.JSONDecodeError:
                err_body = None
            status = self._status(resp, raw)
            raise BackendError(
                status,
                f"{self.name}: {_error_message(err_body, raw)}",
                body=err_body if isinstance(err_body, dict) else None,
                said=_said(err_body, raw),
                retryable=status in RETRYABLE_STATUS,
                retry_after=retry_after(resp.headers),
            )
        headers_out = {k.lower(): v for k, v in resp.headers.items()}
        if stream and assemble and not self._streams(headers_out.get("content-type", "")):
            stream = False
            try:
                raw = await read_capped(resp, self.name)
            except httpx.HTTPError as e:
                raise BackendError(502, f"{self.name}: {type(e).__name__}: {e}", retryable=True)
            finally:
                await resp.aclose()
        elif stream:
            events = self._events(capped(resp.aiter_bytes(), self.name))
            return UpstreamResponse(resp.status_code, headers_out, events=_plain_events(events) if self.format == "openai" else events,
                                    _close=resp.aclose)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            raise BackendError(502, f"{self.name}: upstream returned non-JSON body", retryable=True)
        if self.format == "openai" and isinstance(parsed, dict):
            plain_content(parsed)
        return UpstreamResponse(resp.status_code, headers_out, body=parsed)

    async def post_media(self, path: str, body: dict | None = None, files: dict | None = None, stream: bool = False) -> UpstreamResponse:
        """A POST to ``path`` under the base URL for the media endpoints (media.py): JSON, or with ``files``
        ({field: (filename, bytes, type)}) a multipart form with ``body``'s fields beside them (lists as repeated fields).
        A JSON reply is ``body``; anything else (audio, plain text, subtitles) is ``raw``, its type in ``headers``.
        ``stream``: a reply that's an event stream comes back as ``events``, read as it arrives (a transcription with
        ``stream=true``); the caller closes it."""
        url = f"{self.cfg.base_url.rstrip('/')}/{path.lstrip('/')}"
        client = self.client
        if files is None:
            request = client.build_request("POST", url, json=body or {}, headers=dict(self.cfg.extra_headers))
        else:
            def text(v) -> str:
                return v if isinstance(v, str) else json.dumps(v) if isinstance(v, dict) else str(v).lower() if isinstance(v, bool) else str(v)

            fields = {k: [text(x) for x in v] if isinstance(v, list) else text(v) for k, v in (body or {}).items() if v is not None}
            request = client.build_request("POST", url, data=fields, files=files, headers=dict(self.cfg.extra_headers))
        content = request.read()
        raw = b""
        try:
            hdrs = await self.auth.apply("POST", url, dict(request.headers), content)
            request = client.build_request("POST", url, content=content, headers=hdrs)
            resp = await client.send(request, stream=True)
            if stream and resp.status_code < 400 and "event-stream" in resp.headers.get("content-type", ""):
                return UpstreamResponse(resp.status_code, {k.lower(): v for k, v in resp.headers.items()},
                                        events=iter_sse(capped(resp.aiter_bytes(), self.name)), _close=resp.aclose)
            try:
                raw = await read_capped(resp, self.name)
            finally:
                await resp.aclose()
        except httpx.ConnectTimeout:
            raise BackendError(504, f"{self.name}: request timed out", retryable=True, unreachable=True)
        except (httpx.TimeoutException, asyncio.TimeoutError):
            raise BackendError(504, f"{self.name}: request timed out", retryable=True)
        except httpx.ConnectError as e:
            raise BackendError(502, f"{self.name}: {type(e).__name__}: {e}", retryable=True, unreachable=True)
        except httpx.HTTPError as e:
            raise BackendError(502, f"{self.name}: {type(e).__name__}: {e}", retryable=True)
        except Exception as e:  # credential errors and the like
            raise BackendError(502, f"{self.name}: {type(e).__name__}: {e}", retryable=True)
        headers_out = {k.lower(): v for k, v in resp.headers.items()}
        parsed = None
        if "json" in headers_out.get("content-type", "") or resp.status_code >= 400:
            try:
                parsed = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                parsed = None
        if resp.status_code >= 400:
            raise BackendError(resp.status_code, f"{self.name}: {_error_message(parsed if isinstance(parsed, dict) else None, raw)}",
                               body=parsed if isinstance(parsed, dict) else None, retryable=resp.status_code in RETRYABLE_STATUS,
                               retry_after=retry_after(resp.headers), said=_said(parsed if isinstance(parsed, dict) else None, raw))
        if isinstance(parsed, dict):
            return UpstreamResponse(resp.status_code, headers_out, body=parsed)
        if "json" in headers_out.get("content-type", ""):
            raise BackendError(502, f"{self.name}: upstream returned a malformed JSON body", retryable=True)
        return UpstreamResponse(resp.status_code, headers_out, raw=raw)

    async def get_media(self, url: str) -> UpstreamResponse:
        """A GET with this backend's credentials, for a provider's long-running operation (Azure Document Intelligence
        answers an analysis with a URL to poll). Only a URL under this backend's own host is fetched."""
        from urllib.parse import urlsplit

        if urlsplit(url).netloc != urlsplit(self.cfg.base_url).netloc:
            raise BackendError(502, f"{self.name}: the provider pointed at another host to poll ({urlsplit(url).netloc})")
        try:
            hdrs = await self.auth.apply("GET", url, dict(self.cfg.extra_headers), b"")
            client = self.client
            resp = await client.send(client.build_request("GET", url, headers=hdrs), stream=True)
            try:
                raw = await read_capped(resp, self.name)
            finally:
                await resp.aclose()
        except (httpx.TimeoutException, asyncio.TimeoutError):
            raise BackendError(504, f"{self.name}: request timed out", retryable=True)
        except httpx.HTTPError as e:
            raise BackendError(502, f"{self.name}: {type(e).__name__}: {e}", retryable=True)
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            parsed = None
        if resp.status_code >= 400:
            raise BackendError(resp.status_code, f"{self.name}: {_error_message(parsed if isinstance(parsed, dict) else None, raw)}",
                               retryable=resp.status_code in RETRYABLE_STATUS, retry_after=retry_after(resp.headers),
                               said=_said(parsed if isinstance(parsed, dict) else None, raw))
        return UpstreamResponse(resp.status_code, {k.lower(): v for k, v in resp.headers.items()},
                                body=parsed if isinstance(parsed, dict) else None)

    async def _collect(self, resp: UpstreamResponse) -> UpstreamResponse:
        """Read a whole stream and return it as the single response a non-streaming request gets. A stream that fails
        after the provider wrote something (or reported usage) raises with what was seen on the error (``partial``)."""
        from ..failover import error_in  # noqa: PLC0415 (failover imports the backend package)

        assert resp.events is not None
        events: list[dict] = []
        tracker = UsageTracker(self.format)  # for whether the reply was ended, or the stream cut off
        try:
            try:
                async for ev in resp.events:
                    tracker.feed(ev)
                    d = ev.json()
                    if d is None:
                        continue
                    found = error_in(d, self.format)
                    if found:
                        status, message = found
                        raise BackendError(status, f"{self.name}: {message}", retryable=status >= 500 or status in (408, 429),
                                           said=message)
                    events.append(d)
            except httpx.HTTPError as e:
                raise BackendError(502, f"{self.name}: the stream broke off: {type(e).__name__}: {e}", retryable=True)
            finally:
                await resp.aclose()
            if not tracker.ended:  # half a reply isn't the reply: another source can take the request
                raise BackendError(502, f"{self.name}: the stream ended before the reply was finished", retryable=True)
        except BackendError as e:
            if tracker.streamed or tracker.usage.total_tokens or tracker.hosted_items or tracker.server_searches:
                e.partial = tracker  # the provider bills what it read and wrote: the caller records it
            raise
        body = anthropic_message(events) if self.format == "anthropic" else openai_completion(events)
        return UpstreamResponse(resp.status, resp.headers, body=body)


# Bedrock's InvokeModel says more in the exception's name than in its status: a quota used up is a 400 there, and a model
# that failed at its end a 424, neither of which would be tried elsewhere.
_BEDROCK_STATUS = {"servicequotaexceededexception": 429, "modelerrorexception": 502}


class AnthropicBackend(HTTPBackend):
    """Anthropic Messages API: Anthropic, Claude in Amazon Bedrock, Foundry, Vertex AI. With ``flavor: bedrock-runtime``,
    Bedrock's InvokeModel: the same body with the model in the URL, the version and betas in the body, and AWS's framing
    around the stream's events (formats/aws_events.py)."""

    @property
    def _runtime(self) -> bool:
        return self.cfg.flavor == "bedrock-runtime"

    def _status(self, resp: httpx.Response, raw: bytes) -> int:
        # Bedrock's answers (seen 29 and 30 December 2026) for a model AWS hasn't opened to the account or whose agreement
        # isn't accepted, both 403s, and for one that needs the account's data retention turned on, a 400: about that model,
        # not the credentials or this request, so only it is skipped here.
        if "bedrock" in self.cfg.base_url and (
                resp.status_code == 403 and (b"not available for this account" in raw or b"enable access to this model" in raw)
                or resp.status_code == 400 and b"data retention mode" in raw and b"not available for this model" in raw):
            return 404
        if self._runtime:
            kind = resp.headers.get("x-amzn-errortype", "").split(":")[0].rsplit("#", 1)[-1].lower()
            return _BEDROCK_STATUS.get(kind, 502 if resp.status_code == 424 else resp.status_code)
        return resp.status_code

    def _streams(self, content_type: str) -> bool:
        return "eventstream" in content_type if self._runtime else super()._streams(content_type)

    def _events(self, chunks):
        return iter_aws_events(chunks, self.name) if self._runtime else super()._events(chunks)

    def _base(self, base_url: str | None = None) -> str:
        return (base_url or self.cfg.base_url).rstrip("/")

    def _url(self, model: str, stream: bool, base_url: str | None = None) -> str:
        if self.cfg.flavor == "vertex":
            region = self.cfg.region or "global"
            host = self.cfg.base_url.rstrip("/") or (
                "https://aiplatform.googleapis.com" if region == "global" else f"https://{region}-aiplatform.googleapis.com"
            )
            method = "streamRawPredict" if stream else "rawPredict"
            return f"{host}/v1/projects/{self.cfg.project}/locations/{region}/publishers/anthropic/models/{model}:{method}"
        if self._runtime:  # quoted whole: an ARN has slashes, and older ids a colon
            return f"{self._base(base_url)}/model/{quote(model, safe='')}/{'invoke-with-response-stream' if stream else 'invoke'}"
        return f"{self._base(base_url)}/v1/messages"

    def _headers(self, client_headers: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.cfg.flavor == "standard":
            out["anthropic-version"] = self.cfg.anthropic_version or client_headers.get("anthropic-version") or "2023-06-01"
        beta = client_headers.get("anthropic-beta")
        if beta and self.cfg.forward_anthropic_beta:
            allow = self.cfg.anthropic_betas
            if allow is not None:  # only listed betas (prefix match), e.g. to keep premium-priced features off
                beta = ",".join(b for b in (x.strip() for x in beta.split(",")) if any(b.startswith(a) for a in allow))
            if beta:
                out["anthropic-beta"] = beta
        return out

    async def send(self, body, stream, headers, base_url=None, session_tag=None):
        body = dict(body)
        model = body.get("model", "")
        if self.cfg.flavor == "vertex":
            body.pop("model", None)
            body["anthropic_version"] = "vertex-2023-10-16"
        long = not stream and body.get("max_tokens") is not None and runs_long(body["max_tokens"])  # the gateway always sets it
        if (stream or long) and not self._runtime:
            body["stream"] = True
        else:
            body.pop("stream", None)
        hdrs = {**self._headers(headers), **({"x-session-id": session_tag} if session_tag else {})}
        if self._runtime:
            body.pop("model", None)
            body = {"anthropic_version": self.cfg.anthropic_version or "bedrock-2023-05-31", **explicit_marker(body)}
            if beta := hdrs.pop("anthropic-beta", None):
                body["anthropic_beta"] = list(dict.fromkeys([*(body.get("anthropic_beta") or []), *(b.strip() for b in beta.split(","))]))
        resp = await self._post(self._url(model, stream or long, base_url), body, hdrs, stream or long, assemble=long)
        return await self._collect(resp) if long and resp.events is not None else resp

    async def count_tokens(self, body, headers):
        if self.cfg.flavor != "standard":
            return None  # Vertex AI has none, and Bedrock's CountTokens isn't documented for the current models' profiles
        keep = ("model", "messages", "system", "tools", "tool_choice", "thinking")
        payload = {k: body[k] for k in keep if k in body}
        resp = await self._post(f"{self._base()}/v1/messages/count_tokens", payload, self._headers(headers), False)
        return resp.body


def files_as_image_urls(body: dict) -> dict:
    """Chat Completions' ``file`` parts holding a data URL (a PDF) as ``image_url`` parts: Vertex AI's OpenAI-compatible
    endpoint refuses the ``file`` type ("Unrecognized 'type' field ... found: 'file'", 5 Dec 2026) and reads a PDF given
    as a data URL in ``image_url``."""
    changed = False
    messages = []
    for m in body.get("messages") or []:
        content = m.get("content") if isinstance(m, dict) else None
        if isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "file" for p in content):
            parts = []
            for p in content:
                data = ((p.get("file") or {}).get("file_data") or "") if isinstance(p, dict) and p.get("type") == "file" else ""
                parts.append({"type": "image_url", "image_url": {"url": data}} if data.startswith("data:") else p)
            m, changed = {**m, "content": parts}, True
        messages.append(m)
    return {**body, "messages": messages} if changed else body


class OpenAIBackend(HTTPBackend):
    """OpenAI-compatible Chat Completions: OpenAI, Azure, OpenRouter, vLLM, SGLang, and most others."""

    async def send(self, body, stream, headers, base_url=None, session_tag=None):
        body = dict(body)
        if "aiplatform.googleapis.com" in (base_url or self.cfg.base_url or ""):
            body = files_as_image_urls(body)
        # Provider APIs only: a self-hosted server has no idle-connection limit to worry about.
        limit = body.get("max_tokens") or body.get("max_completion_tokens") or body.get(self.cfg.max_tokens_field)
        long = not stream and self.kind == "api" and runs_long(limit)
        if self.cfg.api == "responses":
            resp = await self._send_responses(body, stream or long, assemble=long)
            if long and resp.events is not None:
                whole = await self._collect(resp)
                whole.provider_response_id, whole.provider_chained = resp.provider_response_id, resp.provider_chained
                return whole
            return resp
        if stream or long:
            body["stream"] = True
            options = dict(body.get("stream_options") or {})
            options["include_usage"] = True
            body["stream_options"] = options
        else:
            body.pop("stream", None)
            body.pop("stream_options", None)
        field = self.cfg.max_tokens_field
        if field != "max_tokens" and "max_tokens" in body:
            body[field] = body.pop("max_tokens")
        base = (base_url or self.cfg.base_url).rstrip("/")
        hdrs = {"x-session-id": session_tag} if session_tag else {}  # vLLM tags the session's KV events with it
        resp = await self._post(f"{base}/chat/completions", body, hdrs, stream or long, assemble=long)
        return await self._collect(resp) if long and resp.events is not None else resp

    async def _send_responses(self, body: dict, stream: bool, assemble: bool = False) -> UpstreamResponse:
        body["stream"] = stream
        url = f"{self.cfg.base_url.rstrip('/')}/responses"
        request = chat_to_responses_request(body)
        try:
            resp = await self._post(url, request, {}, stream, assemble)
        except BackendError as e:
            if not (request.get("previous_response_id") and _lost_previous(e)):
                raise
            # The provider no longer has the turn before (it expired there, was deleted, or the account keeps nothing):
            # the gateway holds the whole conversation, so send all of it.
            request = chat_to_responses_request({**body, PROVIDER_CHAIN: {**body[PROVIDER_CHAIN], "previous_response_id": None}})
            resp = await self._post(url, request, {}, stream, assemble)
        resp.provider_chained = bool(request.get("previous_response_id"))
        if resp.events is not None:
            resp.events = to_chat_stream(_note_response_id(resp.events, resp) if request.get("store") else resp.events)
        else:
            if request.get("store"):
                resp.provider_response_id = (resp.body or {}).get("id")
            resp.body = responses_to_chat_completion(resp.body or {})
        return resp

    async def delete_response(self, response_id: str) -> bool:
        """Delete a response this provider stored for the gateway (``responses_store``). False: it no longer has it."""
        url = f"{self.cfg.base_url.rstrip('/')}/responses/{response_id}"
        try:
            hdrs = await self.auth.apply("DELETE", url, dict(self.cfg.extra_headers), b"")
            resp = await self.client.request("DELETE", url, headers=hdrs)
        except httpx.HTTPError as e:
            raise BackendError(502, f"{self.name}: {type(e).__name__}: {e}", retryable=True)
        if resp.status_code == 404:
            return False
        if resp.status_code >= 400:
            raise BackendError(resp.status_code, f"{self.name}: deleting response {response_id}: {resp.text[:300]}",
                               retryable=resp.status_code in RETRYABLE_STATUS)
        return True

    async def retrieve_container(self, container_id: str) -> dict:
        """OpenAI's container object (``GET /containers/{id}``): its ``memory_limit`` prices a code interpreter that
        names it (containers.py). Raises on any failure, and on an id OpenAI doesn't give out ("..", "."), which would
        send the route's key to another path."""
        if not valid_id(container_id):
            raise BackendError(400, f"{self.name}: {container_id!r} isn't a container id")
        url = f"{self.cfg.base_url.rstrip('/')}/containers/{quote(container_id, safe='')}"
        hdrs = await self.auth.apply("GET", url, dict(self.cfg.extra_headers), b"")
        resp = await self.client.get(url, headers=hdrs, timeout=10.0)
        if resp.status_code >= 400:
            raise BackendError(resp.status_code, f"{self.name}: container {container_id}: {resp.text[:200]}")
        return resp.json()

    async def embed(self, body: dict) -> UpstreamResponse:
        return await self._post(f"{self.cfg.base_url.rstrip('/')}/embeddings", body, {}, False)

    async def moderate(self, body: dict) -> UpstreamResponse:
        """OpenAI's moderation endpoint (``/moderations`` under the base URL; moderation.py)."""
        return await self._post(f"{self.cfg.base_url.rstrip('/')}/moderations", body, {}, False)

    async def ocr(self, body: dict) -> UpstreamResponse:
        """Mistral's OCR API (``/ocr`` under the base URL): Mistral's own (``https://api.mistral.ai/v1``) and Mistral's models in
        Microsoft Foundry (``https://<resource>.services.ai.azure.com/providers/mistral/azure``)."""
        return await self._post(f"{self.cfg.base_url.rstrip('/')}/ocr", body, {}, False)


class GeminiBackend(HTTPBackend):
    """Gemini's native API (``api: gemini``): the Gemini API with a key, or Vertex AI (``flavor: vertex``) with Google
    sign-in. The gateway hands it Chat Completions like any OpenAI-format backend; formats/gemini_upstream.py converts
    the request, the reply and the stream. On the Gemini API it also takes embeddings (``batchEmbedContents``)."""

    async def embed(self, body: dict) -> UpstreamResponse:
        """An OpenAI embeddings request through the Gemini API's ``batchEmbedContents``: one Gemini request per input, the
        reply as OpenAI's. Without a token count in the reply, the gateway's estimate of the input stands in for it."""
        from ..tokens import count

        if self.cfg.flavor == "vertex":
            raise BackendError(400, f"{self.name}: embeddings on Vertex AI aren't built here; use the Gemini API")
        model = gemini.model_id(str(body.get("model") or ""))
        reqs = [gemini.embed_request(text, {**body, "model": model}) for text in gemini.embed_inputs(body)]
        resp = await self._post(f"{self.cfg.base_url.rstrip('/')}/models/{model}:batchEmbedContents", {"requests": reqs}, {}, False)
        d = resp.body or {}
        out = d.get("embeddings") or []
        tokens = (d.get("usageMetadata") or {}).get("promptTokenCount")
        resp.body = gemini.embeddings_reply(out, str(body.get("model") or model), int(tokens) if tokens else count(body.get("input")))
        return resp

    async def generate(self, model: str, body: dict) -> UpstreamResponse:
        """A native ``generateContent`` request as it is, for what Chat Completions can't say (speech, speech.py)."""
        return await self._post(self._url(model, False), body, {}, False)

    def _url(self, model: str, stream: bool) -> str:
        method = "streamGenerateContent?alt=sse" if stream else "generateContent"
        model = gemini.model_id(model)
        if self.cfg.flavor == "vertex":
            region = self.cfg.region or "global"
            host = self.cfg.base_url.rstrip("/") or (
                "https://aiplatform.googleapis.com" if region == "global" else f"https://{region}-aiplatform.googleapis.com"
            )
            return f"{host}/v1/projects/{self.cfg.project}/locations/{region}/publishers/google/models/{model}:{method}"
        return f"{self.cfg.base_url.rstrip('/')}/models/{model}:{method}"

    async def send(self, body, stream, headers):
        model = str(body.get("model") or "")
        long = not stream and runs_long(body.get("max_completion_tokens") or body.get("max_tokens"))
        try:
            resp = await self._post(self._url(model, stream or long), gemini.chat_to_gemini_request(body), {}, stream or long, assemble=long)
        except BackendError as e:
            if e.retry_after is None:
                e.retry_after = gemini.retry_delay(e.body)  # Google puts it in the error's details, not a header
            raise
        if resp.events is not None:
            resp.events = gemini.to_chat_stream(resp.events, model)
            return await self._collect(resp) if long else resp
        resp.body = gemini.gemini_to_chat_completion(resp.body or {}, model)
        return resp
