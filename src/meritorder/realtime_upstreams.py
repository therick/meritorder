"""The backends of live transcription sessions (realtime.py, decision 9x): one adapter per streaming protocol.

A session speaks one contract to its client (OpenAI's Realtime API in transcription mode) whatever serves it. Behind it,
each adapter turns the session's three calls into its provider's protocol and the provider's replies into four events:

* ``audio(item_id, pcm)``: more of a turn's audio, 16-bit mono PCM at 24 kHz (OpenAI's format), resampled here to
  what the provider takes;
* ``commit(item_id)``: the turn has ended (the gateway's voice detection, or the client's commit);
* back: ``Delta`` (more text of a turn), ``Done`` (its whole transcript, and usage when the provider reports it),
  ``Segment`` (a stretch of it with its speaker, when diarization was asked for) and ``Failed`` (that turn only).

Turns (items) are the gateway's, numbered by the session, so they stay the same when the backend changes. Two kinds of
protocol carry them:

* **turn by turn** (OpenAI's Realtime API, vLLM's): the provider transcribes what it's sent between commits, and each
  commit gets one transcript back, in order;
* **one continuous stream** (Amazon Transcribe Medical, Deepgram): the provider segments the audio itself and times
  each result from the start of the stream. The adapter keeps where each turn starts and ends in that stream and gives a
  result to the turn its middle falls in. A turn is complete once the provider has nothing unfinished over it and,
  after its commit, a short settling time has passed (Deepgram: or its answer to ``Finalize``).

An adapter raises ``UpstreamError`` when its connection fails, and returns from ``run`` when the provider ends it
normally (a session reaching the provider's own time limit); either way the session moves to the next backend.
No adapter keeps text beyond the turn it belongs to, and none logs any.
"""

from __future__ import annotations

import array
import asyncio
import base64
import json
import struct
import sys
import time
import zlib
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

RATE = 24000  # the client's audio: PCM16, mono, little-endian, 24 kHz (OpenAI's Realtime API)
BYTES_PER_SECOND = RATE * 2
OPEN_TIMEOUT = 15.0  # seconds to connect and configure a provider's session


# ---------------------------------------------------------------- what comes back

@dataclass
class Delta:
    item_id: str
    text: str


@dataclass
class Done:
    item_id: str
    text: str
    usage: dict | None = None  # the provider's own (OpenAI's tokens or duration, vLLM's tokens), for billing


@dataclass
class Segment:
    item_id: str
    start: float  # seconds into the turn
    end: float
    speaker: str
    text: str


@dataclass
class Failed:
    item_id: str
    message: str
    code: str | None = None


Emit = Callable[[Any], Awaitable[None]]


class UpstreamError(Exception):
    """The provider's connection failed: ``status`` as an HTTP status would say it, for the backend's breaker."""

    def __init__(self, status: int, message: str, retryable: bool = True):
        super().__init__(message)
        self.status, self.message, self.retryable = status, message, retryable


@dataclass
class Settings:
    """What a session asks of its transcription: the standard options (OpenAI's names, and the gateway's few more)."""

    model: str | None = None
    language: str | None = None
    prompt: str | None = None
    keywords: list[str] = field(default_factory=list)
    diarization: bool = False
    domain: str | None = None  # "medical"
    provider_options: dict = field(default_factory=dict)

    def asks(self) -> set[str]:
        want = {"realtime"}
        for name, value in (("language", self.language), ("prompt", self.prompt), ("keywords", self.keywords),
                            ("diarization", self.diarization), ("medical", self.domain == "medical")):
            if value:
                want.add(name)
        return want


# ---------------------------------------------------------------- which protocol

def dialect(backend) -> str:
    """The streaming protocol a backend speaks for live sessions, or ``none``."""
    cfg = backend.cfg
    chosen = getattr(cfg, "realtime", "auto")
    if chosen != "auto":
        return chosen
    if cfg.kind == "mock":
        return "mock"
    if getattr(cfg, "api", "chat") == "gemini" or cfg.format != "openai":
        return "none"
    url = (cfg.base_url or "").lower()
    if "transcribestreaming" in url:
        return "transcribe-medical"
    if "deepgram.com" in url:
        return "deepgram"
    if cfg.kind == "self_hosted":
        return "vllm"
    if "api.openai.com" in url or ".openai.azure.com" in url or (cfg.provider or "").lower() in ("openai", "azure_openai"):
        return "openai"
    return "none"


def live_only(backend) -> bool:
    """A backend that takes live sessions and nothing else (its provider's file API isn't OpenAI's)."""
    return getattr(backend.cfg, "realtime", "auto") in ("transcribe-medical", "deepgram") or dialect(backend) in ("transcribe-medical", "deepgram")


# ---------------------------------------------------------------- audio

def pcm_samples(pcm: bytes) -> array.array:
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if sys.byteorder != "little":  # pragma: no cover (every platform the images run on is little-endian)
        samples.byteswap()
    return samples


def pcm_bytes(samples: array.array) -> bytes:
    if sys.byteorder != "little":  # pragma: no cover
        samples = array.array("h", samples)
        samples.byteswap()
    return samples.tobytes()


class Resampler:
    """24 kHz to a provider's rate, by linear interpolation, across chunk boundaries (speech sits below 8 kHz, so going
    to 16 kHz keeps it). The same rate passes through."""

    def __init__(self, src: int, dst: int):
        self.src, self.dst = src, dst
        self.step = src / dst
        self.pos = 0.0
        self.prev: int | None = None

    def __call__(self, pcm: bytes) -> bytes:
        if self.src == self.dst or not pcm:
            return pcm
        x = pcm_samples(pcm)
        if self.prev is not None:
            x.insert(0, self.prev)
        n, p, out = len(x), self.pos, array.array("h")
        while p < n - 1:
            i = int(p)
            out.append(int(x[i] + (x[i + 1] - x[i]) * (p - i)))
            p += self.step
        self.prev, self.pos = x[-1], p - (n - 1)
        return pcm_bytes(out)


def level(pcm: bytes) -> float:
    """A frame's RMS level, as a share of full scale (0 to 1)."""
    x = pcm_samples(pcm)
    if not x:
        return 0.0
    return (sum(v * v for v in x) / len(x)) ** 0.5 / 32768.0


# ---------------------------------------------------------------- the adapters' common part

class Upstream:
    """One provider session. Subclasses open the connection and speak the protocol."""

    rate = RATE
    name = ""

    def __init__(self, backend, model: str, settings: Settings, emit: Emit, connect=None):
        self.backend, self.model, self.settings, self.emit = backend, model, settings, emit
        self.resample = Resampler(RATE, self.rate)
        self.ws = None
        self._connect = connect
        self.failure: UpstreamError | None = None  # set by the session when it gives up on this one (a send failed, a stall)

    async def headers(self, url: str) -> dict[str, str]:
        auth = getattr(self.backend, "auth", None)
        base = dict(self.backend.cfg.extra_headers)
        return await auth.apply("GET", url, base, b"") if auth is not None else base

    async def dial(self, url: str, headers: dict[str, str] | None = None):
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidStatus, WebSocketException

        try:
            self.ws = await asyncio.wait_for((self._connect or connect)(url, additional_headers=headers or {}, max_size=None,
                                                                        open_timeout=OPEN_TIMEOUT), OPEN_TIMEOUT)
        except InvalidStatus as e:
            status = e.response.status_code
            raise UpstreamError(status, f"{self.backend.name}: the provider refused the session (HTTP {status})",
                                retryable=status in (408, 425, 429, 500, 502, 503, 504))
        except (OSError, asyncio.TimeoutError, WebSocketException) as e:
            raise UpstreamError(502, f"{self.backend.name}: couldn't connect ({type(e).__name__})")
        return self.ws

    async def send(self, message: str | bytes) -> None:
        from websockets.exceptions import ConnectionClosed

        try:
            await self.ws.send(message)
        except ConnectionClosed as e:
            raise UpstreamError(502, f"{self.backend.name}: the connection closed ({e.rcvd.code if e.rcvd else 'no close frame'})")

    async def recv(self, timeout: float | None = None):
        """The provider's next message; None when ``timeout`` passed first. Raises UpstreamError when the connection
        failed, and ``Ended`` when the provider closed it normally."""
        from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

        try:
            return await asyncio.wait_for(self.ws.recv(), timeout) if timeout else await self.ws.recv()
        except asyncio.TimeoutError:
            return None
        except ConnectionClosedOK as e:
            if e.rcvd is not None and e.rcvd.code == 1000:
                raise Ended()
            raise UpstreamError(503, f"{self.backend.name}: the provider closed the session ({e.rcvd.code if e.rcvd else ''})")
        except ConnectionClosed as e:
            raise UpstreamError(502, f"{self.backend.name}: the connection dropped ({e.rcvd.code if e.rcvd else 'no close frame'})")

    async def open(self) -> None:
        raise NotImplementedError

    async def audio(self, item_id: str, pcm: bytes) -> None:
        raise NotImplementedError

    async def commit(self, item_id: str) -> None:
        raise NotImplementedError

    async def run(self) -> None:
        """Read the provider's messages until it ends the session (return) or fails (UpstreamError)."""
        raise NotImplementedError

    async def out(self, event) -> None:
        await self.emit(event)

    async def close(self) -> None:
        if self.ws is not None:
            try:
                await asyncio.wait_for(self.ws.close(), 2)
            except Exception:  # noqa: BLE001 (gone already)
                pass


class Ended(Exception):
    """The provider ended the session normally (its time limit, say)."""


def ws_url(base_url: str, path: str, query: dict | None = None) -> str:
    """A backend's HTTP base URL as the WebSocket URL of ``path`` under it."""
    parts = urlsplit(base_url.rstrip("/"))
    scheme = {"https": "wss", "http": "ws"}.get(parts.scheme, parts.scheme)
    return urlunsplit((scheme, parts.netloc, parts.path + path, urlencode(query or {}, doseq=True), ""))


# ---------------------------------------------------------------- OpenAI's Realtime API (OpenAI, Azure OpenAI)

class OpenAIRealtime(Upstream):
    """OpenAI's Realtime API in transcription mode (``/v1/realtime?intent=transcription``, the GA protocol: a
    ``session.update`` of ``type: transcription``), on OpenAI or Azure OpenAI (``<endpoint>/openai/v1``). Turn detection
    is off there: the gateway commits each turn, so turns are the same whichever backend has them."""

    name = "openai"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.pending: deque[str] = deque()  # turns committed, waiting for the provider's item id
        self.ids: dict[str, str] = {}  # the provider's item id -> the gateway's

    async def open(self) -> None:
        url = ws_url(self.backend.cfg.base_url, "/realtime", {"intent": "transcription"})
        await self.dial(url, await self.headers(url))
        first = await self.recv(OPEN_TIMEOUT)
        msg = _json(first)
        if msg.get("type") == "error":
            raise UpstreamError(400, f"{self.backend.name}: {_said(msg)}", retryable=False)
        s = self.settings
        transcription: dict[str, Any] = {"model": self.model}
        if s.language and self.model.startswith("gpt-live"):  # it takes a list of them, and only that (OpenAI's guide)
            transcription["languages"] = [s.language]
        elif s.language:
            transcription["language"] = s.language
        if s.prompt:
            transcription["prompt"] = s.prompt
        if s.keywords:
            transcription["keywords"] = list(s.keywords)
        transcription.update({k: v for k, v in s.provider_options.items() if k not in transcription})
        await self.send(json.dumps({"type": "session.update", "session": {
            "type": "transcription",
            "audio": {"input": {"format": {"type": "audio/pcm", "rate": RATE}, "transcription": transcription, "turn_detection": None}}}}))
        while True:  # its answer: session.updated, or an error naming what it didn't take
            msg = _json(await self.recv(OPEN_TIMEOUT))
            if msg.get("type") == "session.updated":
                return
            if msg.get("type") == "error":
                raise UpstreamError(400, f"{self.backend.name}: {_said(msg)}", retryable=False)
            if not msg:
                raise UpstreamError(504, f"{self.backend.name}: no answer to the session's settings")

    async def audio(self, item_id: str, pcm: bytes) -> None:
        await self.send(json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()}))

    async def commit(self, item_id: str) -> None:
        self.pending.append(item_id)
        await self.send(json.dumps({"type": "input_audio_buffer.commit"}))

    async def run(self) -> None:
        while True:
            try:
                raw = await self.recv()
            except Ended:
                return
            msg = _json(raw)
            kind = msg.get("type")
            up = msg.get("item_id")
            if kind == "input_audio_buffer.committed" and self.pending:
                self.ids[up] = self.pending.popleft()
            elif kind == "conversation.item.input_audio_transcription.delta" and up in self.ids:
                if msg.get("delta"):
                    await self.out(Delta(self.ids[up], str(msg["delta"])))
            elif kind == "conversation.item.input_audio_transcription.completed" and up in self.ids:
                await self.out(Done(self.ids.pop(up), str(msg.get("transcript") or ""), msg.get("usage")))
            elif kind == "conversation.item.input_audio_transcription.failed" and up in self.ids:
                err = msg.get("error") or {}
                await self.out(Failed(self.ids.pop(up), str(err.get("message") or "the provider couldn't transcribe this turn"),
                                      err.get("code")))
            elif kind == "error":
                err = msg.get("error") or {}
                code = err.get("code")
                if code == "input_audio_buffer_commit_empty" and self.pending:
                    await self.out(Done(self.pending.popleft(), "", None))
                    continue
                if code in ("session_expired", "session_max_duration"):  # its own time limit: a new session goes on
                    return
                raise UpstreamError(502, f"{self.backend.name}: {_said(msg)}")


# ---------------------------------------------------------------- vLLM's realtime API

class VLLMRealtime(Upstream):
    """vLLM's ``/v1/realtime`` (vllm/entrypoints/speech_to_text/realtime, read 12 December 2026): ``session.update``
    with the model, then for each turn a commit that starts transcribing, the turn's audio (16 kHz), and a commit with
    ``final: true``; the text comes as ``transcription.delta`` while the audio arrives and ``transcription.done`` at the
    end. vLLM empties its audio queue after each ``done``, so the next turn's audio waits for it."""

    name = "vllm"
    rate = 16000

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.current: str | None = None  # the turn vLLM is transcribing
        self.finishing = False  # its final commit is sent; waiting for transcription.done
        self.waiting: list[tuple[str, bytes | None]] = []  # later turns' audio (None: their commit), held meanwhile
        self.lock = asyncio.Lock()

    async def open(self) -> None:
        url = ws_url(self.backend.cfg.base_url, "/realtime")
        await self.dial(url, await self.headers(url))
        msg = _json(await self.recv(OPEN_TIMEOUT))
        if msg.get("type") != "session.created":
            raise UpstreamError(502, f"{self.backend.name}: expected session.created, got {str(msg.get('type'))[:40]!r}")
        update = {"type": "session.update", "model": self.model}
        if self.settings.language:
            update["language"] = self.settings.language
        if self.settings.prompt:
            update["prompt"] = self.settings.prompt
        update.update({k: v for k, v in self.settings.provider_options.items() if k not in update and k != "type"})
        await self.send(json.dumps(update))

    async def audio(self, item_id: str, pcm: bytes) -> None:
        async with self.lock:
            if self.finishing or (self.current is not None and self.current != item_id):
                self.waiting.append((item_id, pcm))
                return
            await self._audio(item_id, pcm)

    async def _audio(self, item_id: str, pcm: bytes) -> None:
        if self.current is None:
            self.current = item_id
            await self.send(json.dumps({"type": "input_audio_buffer.commit"}))  # starts transcribing what follows
        out = self.resample(pcm)
        if out:
            await self.send(json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(out).decode()}))

    async def commit(self, item_id: str) -> None:
        async with self.lock:
            if self.finishing or (self.current is not None and self.current != item_id):
                self.waiting.append((item_id, None))
                return
            await self._commit(item_id)

    async def _commit(self, item_id: str) -> None:
        if self.current is None:  # a turn with no audio sent here: nothing to transcribe
            await self.out(Done(item_id, "", None))
            return
        self.finishing = True
        await self.send(json.dumps({"type": "input_audio_buffer.commit", "final": True}))

    async def run(self) -> None:
        while True:
            try:
                raw = await self.recv()
            except Ended:
                return
            msg = _json(raw)
            kind = msg.get("type")
            if kind == "transcription.delta" and self.current is not None and msg.get("delta"):
                await self.out(Delta(self.current, str(msg["delta"])))
            elif kind == "transcription.done" and self.current is not None:
                usage = msg.get("usage") or None
                await self.out(Done(self.current, str(msg.get("text") or ""), {"type": "tokens", "input_tokens": usage.get("prompt_tokens", 0),
                                                                              "output_tokens": usage.get("completion_tokens", 0)}
                                    if isinstance(usage, dict) else None))
                async with self.lock:
                    self.current, self.finishing = None, False
                    held, self.waiting = self.waiting, []
                    for i, (item, pcm) in enumerate(held):
                        if self.finishing:
                            self.waiting = held[i:]
                            break
                        await (self._commit(item) if pcm is None else self._audio(item, pcm))
            elif kind == "error":
                raise UpstreamError(502, f"{self.backend.name}: {str(msg.get('error') or msg.get('code'))[:300]}")


# ---------------------------------------------------------------- continuous streams: turns placed by time

@dataclass
class _Turn:
    item_id: str
    start: float  # seconds into the provider's stream
    end: float | None = None  # set at commit
    committed_at: float = 0.0
    texts: list[str] = field(default_factory=list)


class Timed(Upstream):
    """A provider that takes one continuous stream and times its results from its start."""

    SETTLE = 1.5  # seconds after a commit before a turn the provider has nothing unfinished over is complete (per provider below)
    TICK = 0.25

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.sent = 0.0  # seconds of audio sent to the provider
        self.turns: list[_Turn] = []
        self.unfinished: float | None = None  # where the provider's current partial result starts, if it has one
        self.last_sent = time.monotonic()

    async def audio(self, item_id: str, pcm: bytes) -> None:
        out = self.resample(pcm)
        if not self.turns or self.turns[-1].item_id != item_id:
            self.turns.append(_Turn(item_id, self.sent))
        self.sent += len(out) / (2 * self.rate)
        self.last_sent = time.monotonic()
        await self.send_audio(out)

    async def commit(self, item_id: str) -> None:
        turn = next((t for t in self.turns if t.item_id == item_id), None)
        if turn is None:  # no audio of it was sent here
            await self.out(Done(item_id, "", None))
            return
        turn.end, turn.committed_at = self.sent, time.monotonic()
        await self.flush()

    async def send_audio(self, pcm: bytes) -> None:
        raise NotImplementedError

    async def flush(self) -> None:
        """Ask the provider to finish what it has (Deepgram's Finalize); nothing by default."""

    async def keepalive(self) -> None:
        """Keep an idle stream open; nothing by default."""

    async def result(self, start: float, end: float, text: str, final: bool, speakers: list[tuple[float, float, str, str]] | None = None,
                     flushed: float | None = None) -> None:
        """One of the provider's results: a turn gets it by where its middle falls."""
        if not final:
            self.unfinished = start
            return
        self.unfinished = None
        text = text.strip()
        if text and self.turns:
            middle = (start + end) / 2
            turn = next((t for t in self.turns if t.end is None or middle < t.end), self.turns[-1])
            await self.out(Delta(turn.item_id, (" " if turn.texts else "") + text))
            turn.texts.append(text)
            if speakers and self.settings.diarization:
                for a, b, who, words in speakers:
                    await self.out(Segment(turn.item_id, max(0.0, a - turn.start), max(0.0, b - turn.start), who, words))
        await self.settle(flushed)

    async def settle(self, flushed: float | None = None) -> None:
        """Complete the turns at the front that the provider has finished: nothing unfinished over them, and either the
        provider has said it's done up to their end (``flushed``: Deepgram's answer to Finalize) or SETTLE has passed."""
        now = time.monotonic()
        while self.turns and self.turns[0].end is not None:
            t = self.turns[0]
            clear = self.unfinished is None or self.unfinished >= t.end
            done_to = flushed is not None and flushed >= t.end - 0.05
            if not (clear and (done_to or now - t.committed_at >= self.SETTLE)):
                return
            self.turns.pop(0)
            await self.out(Done(t.item_id, " ".join(t.texts), None))

    async def read(self) -> None:
        """Read and handle one message, or tick."""
        raise NotImplementedError

    async def run(self) -> None:
        while True:
            try:
                await self.read()
            except Ended:
                return
            await self.settle()
            if time.monotonic() - self.last_sent > 5.0:
                await self.keepalive()
                self.last_sent = time.monotonic()


# ---------------------------------------------------------------- Amazon Transcribe Medical

EVENTSTREAM_TYPES = {0: 0, 1: 0, 2: 1, 3: 2, 4: 4, 5: 8, 8: 8, 9: 16}  # fixed-size header value types -> their size


def eventstream_message(headers: dict[str, str], payload: bytes) -> bytes:
    """An AWS event stream message (application/vnd.amazon.eventstream): string headers, the payload, and the CRCs."""
    hb = b"".join(struct.pack(">B", len(k)) + k.encode() + struct.pack(">BH", 7, len(v.encode())) + v.encode() for k, v in headers.items())
    total = 12 + len(hb) + len(payload) + 4
    prelude = struct.pack(">II", total, len(hb))
    head = prelude + struct.pack(">I", zlib.crc32(prelude)) + hb + payload
    return head + struct.pack(">I", zlib.crc32(head))


def eventstream_parse(data: bytes) -> tuple[dict[str, Any], bytes]:
    """One event stream message: its headers and payload. Raises ValueError on a malformed one or a bad CRC."""
    if len(data) < 16:
        raise ValueError("too short")
    total, hlen = struct.unpack(">II", data[:8])
    if total != len(data) or struct.unpack(">I", data[8:12])[0] != zlib.crc32(data[:8]):
        raise ValueError("bad prelude")
    if struct.unpack(">I", data[-4:])[0] != zlib.crc32(data[:-4]):
        raise ValueError("bad message CRC")
    headers: dict[str, Any] = {}
    i, end = 12, 12 + hlen
    while i < end:
        n = data[i]
        name = data[i + 1:i + 1 + n].decode()
        kind = data[i + 1 + n]
        i += 2 + n
        if kind in (6, 7):
            size = struct.unpack(">H", data[i:i + 2])[0]
            raw = data[i + 2:i + 2 + size]
            headers[name] = raw.decode() if kind == 7 else raw
            i += 2 + size
        elif kind in EVENTSTREAM_TYPES:
            size = EVENTSTREAM_TYPES[kind]
            headers[name] = kind == 0 if kind in (0, 1) else data[i:i + size]
            i += size
        else:
            raise ValueError(f"unknown header type {kind}")
    return headers, data[end:-4]


TRANSCRIBE_STATUS = {"BadRequestException": 400, "LimitExceededException": 429, "InternalFailureException": 500,
                     "ConflictException": 409, "ServiceUnavailableException": 503}
TRANSCRIBE_OPTIONS = {"specialty", "type", "vocabulary-name", "content-identification-type", "enable-channel-identification",
                      "number-of-channels", "session-id"}
AUDIO_CHUNK = 3200  # bytes of 16 kHz audio per AudioEvent: 100 ms, as AWS suggests (50 to 200 ms)


def presign_transcribe(url: str, auth, expires: int = 300) -> str:
    """The WebSocket URL with a SigV4 query signature (service ``transcribe``, at most 300 seconds), as AWS's guide to
    Transcribe's WebSocket streaming has it. ``auth``: the backend's SigV4 credentials (backends/auth.py)."""
    from botocore.auth import SigV4QueryAuth
    from botocore.awsrequest import AWSRequest

    https = url.replace("wss://", "https://", 1)
    request = AWSRequest(method="GET", url=https)
    SigV4QueryAuth(auth.credentials.get_frozen_credentials(), "transcribe", auth.region, expires=expires).add_auth(request)
    return request.url.replace("https://", "wss://", 1)


class TranscribeMedical(Timed):
    """Amazon Transcribe Medical's streaming WebSocket (``/medical-stream-transcription-websocket`` on port 8443): a
    presigned URL, audio as event stream ``AudioEvent`` messages (16 kHz PCM), ``TranscriptEvent`` results back with
    ``IsPartial``, ``StartTime`` and ``EndTime``. US English only; ``specialty`` (default PRIMARYCARE) and ``type``
    (CONVERSATION) and the rest of its options through ``provider_options``. HIPAA eligible under an AWS BAA."""

    name = "transcribe-medical"
    rate = 16000
    SETTLE = 3.0  # it finalizes a result a second or two after the speech pauses

    def url(self) -> str:
        cfg = self.backend.cfg
        region = getattr(getattr(self.backend, "auth", None), "region", None) or cfg.auth.region or "us-east-1"
        base = cfg.base_url or f"wss://transcribestreaming.{region}.amazonaws.com:8443"
        lang = self.settings.language or "en-US"
        if lang.lower() == "en":
            lang = "en-US"
        query = {"language-code": lang, "media-encoding": "pcm", "sample-rate": str(self.rate), "specialty": "PRIMARYCARE",
                 "type": "CONVERSATION"}
        if self.settings.diarization:
            query["show-speaker-label"] = "true"
        query.update({k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in self.settings.provider_options.items()})
        parts = urlsplit(base.rstrip("/"))
        scheme = {"https": "wss", "http": "ws"}.get(parts.scheme, parts.scheme)
        return urlunsplit((scheme, parts.netloc, parts.path + "/medical-stream-transcription-websocket", urlencode(sorted(query.items())), ""))

    async def open(self) -> None:
        url = self.url()
        auth = getattr(self.backend, "auth", None)
        if getattr(auth, "credentials", None) is not None and hasattr(auth, "region"):
            url = await asyncio.to_thread(presign_transcribe, url, auth)
        await self.dial(url, dict(self.backend.cfg.extra_headers))

    async def send_audio(self, pcm: bytes) -> None:
        for i in range(0, len(pcm), AUDIO_CHUNK):
            await self.send(eventstream_message({":content-type": "application/octet-stream", ":event-type": "AudioEvent",
                                                 ":message-type": "event"}, pcm[i:i + AUDIO_CHUNK]))

    async def keepalive(self) -> None:
        # Transcribe ends a stream that gets no audio for 15 seconds: a tenth of a second of silence keeps it open.
        silence = bytes(2 * self.rate // 10)
        self.sent += 0.1
        await self.send_audio(silence)

    async def read(self) -> None:
        raw = await self.recv(self.TICK)
        if raw is None:
            return
        if isinstance(raw, str):
            raw = raw.encode()
        try:
            headers, payload = eventstream_parse(raw)
        except ValueError as e:
            raise UpstreamError(502, f"{self.backend.name}: unreadable message ({e})")
        kind = headers.get(":message-type")
        if kind in ("exception", "error"):
            name = str(headers.get(":exception-type") or headers.get(":error-code") or "error")
            try:
                said = json.loads(payload).get("Message") or ""
            except (ValueError, AttributeError):
                said = ""
            status = TRANSCRIBE_STATUS.get(name, 502)
            raise UpstreamError(status, f"{self.backend.name}: {name}: {str(said)[:300]}", retryable=status != 400)
        if headers.get(":event-type") != "TranscriptEvent":
            return
        for r in ((json.loads(payload).get("Transcript") or {}).get("Results") or []):
            alt = (r.get("Alternatives") or [{}])[0]
            speakers = None
            if not r.get("IsPartial") and self.settings.diarization:
                speakers = _runs([(float(i.get("StartTime") or 0), float(i.get("EndTime") or 0), str(i.get("Speaker") or ""),
                                   str(i.get("Content") or ""), i.get("Type") == "punctuation") for i in alt.get("Items") or []])
            await self.result(float(r.get("StartTime") or 0), float(r.get("EndTime") or 0), str(alt.get("Transcript") or ""),
                              not r.get("IsPartial"), speakers)

    async def close(self) -> None:
        if self.ws is not None:
            try:  # an empty AudioEvent ends the stream
                await asyncio.wait_for(self.ws.send(eventstream_message({":content-type": "application/octet-stream",
                                                                         ":event-type": "AudioEvent", ":message-type": "event"}, b"")), 1)
            except Exception:  # noqa: BLE001
                pass
        await super().close()


def _runs(words: list[tuple[float, float, str, str, bool]]) -> list[tuple[float, float, str, str]]:
    """Words with their speakers as runs of one speaker: (start, end, speaker, text)."""
    out: list[list] = []
    for a, b, who, word, punct in words:
        if out and (out[-1][2] == who or punct):
            out[-1][1] = max(out[-1][1], b)
            out[-1][3] += word if punct else " " + word
        else:
            out.append([a, b, who, word])
    return [tuple(x) for x in out]  # type: ignore[misc]


# ---------------------------------------------------------------- Deepgram

class Deepgram(Timed):
    """Deepgram's live API (``wss://api.deepgram.com/v1/listen``): the audio as binary messages (linear16, 16 kHz), final
    results only (``interim_results=false``), ``Finalize`` at each commit so a turn's last words come at once,
    ``KeepAlive`` while there's no audio. The model is the route's (``nova-3-medical``); auth is ``Authorization: Token``."""

    name = "deepgram"
    rate = 16000
    SETTLE = 5.0  # only if its answer to Finalize doesn't come

    def url(self) -> str:
        s = self.settings
        query: dict[str, Any] = {"model": self.model, "encoding": "linear16", "sample_rate": str(self.rate), "channels": "1",
                                 "interim_results": "false", "punctuate": "true", "smart_format": "true"}
        if s.language:
            query["language"] = s.language
        if s.diarization:
            query["diarize"] = "true"
        if s.keywords:
            query["keyterm"] = list(s.keywords)
        query.update({k: str(v).lower() if isinstance(v, bool) else v for k, v in s.provider_options.items()})
        return ws_url(self.backend.cfg.base_url or "https://api.deepgram.com/v1", "/listen", query)

    async def open(self) -> None:
        url = self.url()
        await self.dial(url, await self.headers(url))

    async def send_audio(self, pcm: bytes) -> None:
        await self.send(pcm)

    async def flush(self) -> None:
        await self.send(json.dumps({"type": "Finalize"}))

    async def keepalive(self) -> None:
        await self.send(json.dumps({"type": "KeepAlive"}))

    async def read(self) -> None:
        raw = await self.recv(self.TICK)
        if raw is None:
            return
        msg = _json(raw)
        if msg.get("type") == "Error":
            raise UpstreamError(502, f"{self.backend.name}: {str(msg.get('description') or msg.get('message'))[:300]}")
        if msg.get("type") != "Results":
            return
        alt = ((msg.get("channel") or {}).get("alternatives") or [{}])[0]
        start = float(msg.get("start") or 0)
        end = start + float(msg.get("duration") or 0)
        speakers = None
        if self.settings.diarization and msg.get("is_final"):
            speakers = _runs([(float(w.get("start") or 0), float(w.get("end") or 0), f"speaker_{w.get('speaker', 0)}",
                               str(w.get("punctuated_word") or w.get("word") or ""), False) for w in alt.get("words") or []])
        await self.result(start, end, str(alt.get("transcript") or ""), bool(msg.get("is_final")), speakers,
                          flushed=end if msg.get("from_finalize") else None)

    async def close(self) -> None:
        if self.ws is not None:
            try:
                await asyncio.wait_for(self.ws.send(json.dumps({"type": "CloseStream"})), 1)
            except Exception:  # noqa: BLE001
                pass
        await super().close()


# ---------------------------------------------------------------- a mock, for tests and the demo

class MockRealtime(Upstream):
    """A mock backend's live session: each turn's transcript names the model and how long the turn was. No network."""

    name = "mock"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.heard: dict[str, int] = {}
        self.queue: asyncio.Queue = asyncio.Queue()

    async def open(self) -> None:
        delay = getattr(self.backend.cfg, "mock_latency_ms", 0) / 1000
        if delay:
            await asyncio.sleep(delay)

    async def audio(self, item_id: str, pcm: bytes) -> None:
        self.heard[item_id] = self.heard.get(item_id, 0) + len(pcm)

    async def commit(self, item_id: str) -> None:
        seconds = self.heard.pop(item_id, 0) / BYTES_PER_SECOND
        words = [f"[{self.model}]", "heard", f"{seconds:.1f}", "seconds"]
        for i, w in enumerate(words):
            await self.queue.put(Delta(item_id, w if i == 0 else " " + w))
        if self.settings.diarization:
            await self.queue.put(Segment(item_id, 0.0, seconds, "speaker_0", " ".join(words)))
        await self.queue.put(Done(item_id, " ".join(words), {"type": "duration", "seconds": round(seconds, 3)}))

    async def run(self) -> None:
        while True:
            event = await self.queue.get()
            if event is None:
                return
            if isinstance(event, UpstreamError):
                raise event
            await self.out(event)

    async def close(self) -> None:
        self.queue.put_nowait(None)


ADAPTERS: dict[str, type[Upstream]] = {"openai": OpenAIRealtime, "vllm": VLLMRealtime, "transcribe-medical": TranscribeMedical,
                                       "deepgram": Deepgram, "mock": MockRealtime}


def make(backend, model: str, settings: Settings, emit: Emit) -> Upstream:
    return ADAPTERS[dialect(backend)](backend, model, settings, emit)


def _json(raw) -> dict:
    if raw is None:
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _said(msg: dict) -> str:
    err = msg.get("error") if isinstance(msg.get("error"), dict) else {}
    return str(err.get("message") or err.get("code") or "error")[:300]
