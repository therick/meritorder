"""Live speech to text: ``wss://<gateway>/v1/realtime?intent=transcription`` (decision 113, docs/03-routing.md#live-sessions).

The contract is OpenAI's Realtime API in transcription mode, as its realtime transcription guide and event reference
have it (read 12 December 2026): the client streams ``input_audio_buffer.append`` events (base64 PCM16, mono, 24 kHz)
and gets each turn's text back as ``conversation.item.input_audio_transcription.delta`` events while it's heard and a
``.completed`` event at its end. The session is configured with ``session.update`` (``session.type: transcription``,
the GA shape) or the beta ``transcription_session.update``, answered in the same shape. OpenAI's SDKs and anything else
that speaks it work unchanged; a model is any transcription model whose backend takes live sessions:

* OpenAI and Azure OpenAI (their Realtime API), a self-hosted vLLM (its ``/v1/realtime``: Voxtral Realtime and other
  streaming ASR models), Amazon Transcribe Medical (its streaming WebSocket) and Deepgram (its live API), adapted in
  realtime_upstreams.py.

**Turns are the gateway's.** It detects speech itself (``turn_detection: server_vad``, the default: a frame's level
against the threshold, with OpenAI's ``prefix_padding_ms`` and ``silence_duration_ms``) or takes the client's commits
(``turn_detection: null``), numbers the turns (``item_id``), and sends the provider only the turns' audio. So a turn's id
and its place in the session don't depend on which backend transcribes it.

**Routing** happens when the session is configured (or at its first audio), like any media request (media.eligible):
the model named, or for ``transcription`` (or none) every transcription model that takes live sessions; the team's
models and backends, the options asked for (capabilities.py, kind ``realtime``; refused by name when no route can), the
caller's data policy, prices. Among what's left, a self-hosted backend with room (its in-flight sessions under
``max_concurrency`` per replica) comes first, then the APIs, cheapest by the second first.

**Failover keeps the client's socket.** When the provider's connection fails (a spot GPU taken back, a provider error,
no transcript for ``realtime.stall_seconds``) or ends (its own time limit), the gateway connects the next route and
sends it the audio of every turn not yet transcribed, which it holds for that (``realtime.buffer_seconds``). What it no
longer holds, or never got to send, is reported to the client as a ``meritorder.transcription.gap`` event with the
turn's id and the audio's times. Audio that arrives meanwhile waits in the same buffer.

**Billing.** Each backend is charged for the seconds of audio sent to it (replays included): a ledger row per backend
every ``realtime.ledger_seconds``, when the backend changes, and when the session ends, however it ends. Budgets and the
key are checked when the session opens and with each row; the per-request cost limit (``safeguards.max_request_usd``)
and ``realtime.max_session_seconds`` hold for the whole session, and the client is told both at the start. No transcript
text is kept anywhere: not on the ledger, in logs, or in the response cache.

**A gateway told to stop** (SIGTERM, responses_ws.hold_at_shutdown) commits each session's open turn, tells the client
(``meritorder.transcription.stopping``, with the time its audio is transcribed to), and closes it (1012) once its turns
are transcribed. The client reconnects with the same ``X-MeritOrder-Session`` and sends the audio from that time on.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs

from fastapi import WebSocket
from fastapi.responses import JSONResponse

from . import datapolicy, responses_ws
from .auth import AuthError
from .capabilities import language_refusal
from .realtime_upstreams import (
    BYTES_PER_SECOND,
    OPEN_TIMEOUT,
    RATE,
    Delta,
    Done,
    Failed,
    Segment,
    Settings,
    Upstream,
    UpstreamError,
    dialect,
    level,
    make,
)

log = logging.getLogger("meritorder.realtime")

SESSION_HEADER = "x-meritorder-session"
FRAME_BYTES = RATE // 50 * 2  # 20 ms
TICK = 1.0  # seconds between checks of limits, stalls and the ledger
LEVEL_PER_THRESHOLD = 0.04  # server_vad: a frame is speech when its RMS level is above threshold x 4% of full scale
DEFAULT_TURN = {"type": "server_vad", "threshold": 0.5, "prefix_padding_ms": 300, "silence_duration_ms": 500}
TRANSCRIPTION_FIELDS = {"model", "language", "languages", "prompt", "keywords", "diarization", "domain", "provider_options"}
RESERVED_OPTIONS = {"model", "language", "prompt", "keywords", "turn_detection", "input_audio_format", "format", "type", "audio"}
SESSIONS: set[TranscriptionSession] = set()  # this process's open sessions


def open_sessions(gw) -> int:
    return sum(1 for s in SESSIONS if s.gw is gw)


class Refused(Exception):
    def __init__(self, message: str, param: str | None = None, code: str = "invalid_value", status: int = 400):
        super().__init__(message)
        self.message, self.param, self.code, self.status = message, param, code, status


@dataclass
class Item:
    """One turn: its audio, held until it's transcribed, and where it stands with the current backend."""

    id: str
    start_ms: float
    audio: bytearray = field(default_factory=bytearray)
    base: int = 0  # bytes let go from the front of ``audio`` (the buffer's bound)
    sent: int = 0  # bytes (from the turn's start) sent to the current backend
    size: int = 0  # bytes heard in all
    gap_to: int = 0  # bytes from the start already reported missing
    committed: bool = False
    commit_sent: bool = False
    committed_at: float = 0.0
    discarded: bool = False  # cleared after some of it went upstream: whatever comes of it is dropped
    streamed: bool = False  # deltas went to the client
    restarted: bool = False  # sent again to another backend after deltas went out: only its completed event goes now

    def add(self, pcm: bytes) -> None:
        self.audio += pcm
        self.size += len(pcm)

    def ms(self, offset: int) -> int:
        return int(self.start_ms + offset * 1000 / BYTES_PER_SECOND)


@dataclass
class Leg:
    """A backend's share of the session: what's been sent to it, and what's on the ledger already."""

    model: Any  # ModelConfig
    route: Any  # Route
    backend: Any
    opened: float = field(default_factory=time.monotonic)
    seconds: float = 0.0
    billed: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    release: Any = None
    worked: bool = False  # a transcript came back: the backend counts as working only then, not when it merely connected


def parse_transcription(tr: Any, param: str, current: Settings) -> Settings:
    if tr is None:
        return Settings()
    if not isinstance(tr, dict):
        raise Refused(f"'{param}' must be an object", param)
    extra = sorted(set(tr) - TRANSCRIPTION_FIELDS)
    if extra:
        raise Refused(f"{', '.join(extra)}: not an option of live sessions here (model, language, prompt, keywords, diarization, domain); "
                      "a provider's own options go in provider_options", f"{param}.{extra[0]}")
    s = Settings(model=tr.get("model") or None, language=tr.get("language") or None, prompt=tr.get("prompt") or None)
    langs = tr.get("languages")
    if langs:
        if not isinstance(langs, list) or not all(isinstance(x, str) for x in langs):
            raise Refused("'languages' must be a list of language codes", f"{param}.languages")
        if len(langs) > 1:
            raise Refused("several languages at once aren't supported in live sessions: give one 'language'", f"{param}.languages")
        if s.language and s.language != langs[0]:
            raise Refused("give 'language' or 'languages', not both", f"{param}.languages")
        s.language = langs[0]
    for name in ("model", "language", "prompt"):
        if getattr(s, name) is not None and not isinstance(getattr(s, name), str):
            raise Refused(f"'{name}' must be a string", f"{param}.{name}")
    kw = tr.get("keywords") or []
    if not isinstance(kw, list) or not all(isinstance(x, str) for x in kw):
        raise Refused("'keywords' must be a list of strings", f"{param}.keywords")
    s.keywords = list(kw)
    if not isinstance(tr.get("diarization", False), bool):
        raise Refused("'diarization' must be true or false", f"{param}.diarization")
    s.diarization = bool(tr.get("diarization"))
    if tr.get("domain") not in (None, "medical", "general"):
        raise Refused("'domain' must be \"medical\" or \"general\"", f"{param}.domain")
    s.domain = "medical" if tr.get("domain") == "medical" else None
    opts = tr.get("provider_options") or {}
    if not isinstance(opts, dict):
        raise Refused("'provider_options' must be an object: the provider's own options, sent as they are", f"{param}.provider_options")
    clash = sorted(k for k in opts if k in RESERVED_OPTIONS)
    if clash:
        raise Refused(f"provider_options can't set '{clash[0]}': the gateway sets it from the session's own options",
                      f"{param}.provider_options.{clash[0]}")
    s.provider_options = dict(opts)
    return s


def parse_turn(td: Any, param: str) -> dict | None:
    if td is None:
        return None
    if not isinstance(td, dict):
        raise Refused(f"'{param}' must be an object or null", param)
    kind = td.get("type", "server_vad")
    if kind != "server_vad":
        raise Refused(f"turn_detection type '{kind}' isn't supported: use server_vad, or null to commit turns yourself", f"{param}.type")
    extra = sorted(set(td) - {"type", "threshold", "prefix_padding_ms", "silence_duration_ms", "create_response", "interrupt_response"})
    if extra:
        raise Refused(f"turn_detection.{extra[0]} isn't supported here", f"{param}.{extra[0]}")
    out = dict(DEFAULT_TURN)
    for k in ("threshold", "prefix_padding_ms", "silence_duration_ms"):
        if td.get(k) is not None:
            v = td[k]
            if not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0 or (k == "threshold" and v > 1):
                raise Refused(f"turn_detection.{k} must be a number" + (" from 0 to 1" if k == "threshold" else " of milliseconds"), f"{param}.{k}")
            out[k] = v
    return out


def parse_update(msg: dict, settings: Settings, turn: dict | None) -> tuple[Settings, dict | None, bool]:
    """A session.update (GA) or transcription_session.update (beta): the settings and turn detection it leaves the session
    with, and whether it was the beta shape. Anything the gateway can't honor is refused by name."""
    beta = msg.get("type") == "transcription_session.update"
    sess = msg.get("session")
    if not isinstance(sess, dict):
        raise Refused("'session' must be an object", "session")
    if beta:
        known = {"input_audio_format", "input_audio_transcription", "turn_detection", "input_audio_noise_reduction", "include", "id",
                 "object", "client_secret", "modalities"}
        fmt, tr_key, nr = sess.get("input_audio_format"), "input_audio_transcription", sess.get("input_audio_noise_reduction")
        if fmt not in (None, "pcm16"):
            raise Refused(f"input_audio_format '{fmt}' isn't supported: send pcm16 (24 kHz mono)", "session.input_audio_format")
        tr_holder, td_holder, prefix = sess, sess, "session"
    else:
        known = {"type", "audio", "include", "id", "object"}
        if sess.get("type") not in (None, "transcription"):
            raise Refused("this endpoint serves transcription sessions only (session.type: transcription)", "session.type")
        audio = sess.get("audio") or {}
        if not isinstance(audio, dict):
            raise Refused("'session.audio' must be an object", "session.audio")
        inp = audio.get("input") or {}
        if not isinstance(inp, dict):
            raise Refused("'session.audio.input' must be an object", "session.audio.input")
        fmt, nr = inp.get("format"), inp.get("noise_reduction")
        if fmt is not None and (not isinstance(fmt, dict) or fmt.get("type") != "audio/pcm" or fmt.get("rate", RATE) != RATE):
            raise Refused("only audio/pcm at 24000 Hz is supported (16-bit mono)", "session.audio.input.format")
        extra = sorted(set(inp) - {"format", "transcription", "turn_detection", "noise_reduction"})
        if extra:
            raise Refused(f"session.audio.input.{extra[0]} isn't supported here", f"session.audio.input.{extra[0]}")
        tr_key, tr_holder, td_holder, prefix = "transcription", inp, inp, "session.audio.input"
    extra = sorted(set(sess) - known)
    if extra:
        raise Refused(f"session.{extra[0]} isn't supported in transcription sessions", f"session.{extra[0]}")
    if nr is not None:
        raise Refused("noise reduction isn't supported through the gateway: leave it null", "session.audio.input.noise_reduction"
                      if not beta else "session.input_audio_noise_reduction")
    if sess.get("include"):
        raise Refused("include (logprobs) isn't supported in live sessions", "session.include")
    if tr_key in tr_holder:
        settings = parse_transcription(tr_holder[tr_key], f"{prefix}.{tr_key}", settings)
    if "turn_detection" in td_holder:
        turn = parse_turn(td_holder["turn_detection"], f"{prefix}.turn_detection")
    return settings, turn, beta


class TranscriptionSession:
    """One client connection: a live transcription session."""

    def __init__(self, gw, ws: WebSocket):
        self.gw, self.ws = gw, ws
        self.headers = {k.lower(): v for k, v in ws.headers.items()}
        self.raw_headers = dict(self.headers)  # as the client sent them; ``headers`` has the policy it's under written in
        self.sid = (self.headers.get(SESSION_HEADER) or "").strip()[:128] or f"sess_{uuid.uuid4().hex}"
        self.settings = Settings()
        self.turn: dict | None = dict(DEFAULT_TURN)
        self.beta = False
        self.pending: dict[str, Item] = {}  # turns not yet transcribed, oldest first
        self.current: Item | None = None  # the turn being heard
        self.previous: str | None = None  # the last turn committed
        self.audio_ms = 0.0  # the client's audio, from the start of the session
        self.vad_rest = b""
        self.ring: deque[bytes] = deque()
        self.silence = 0
        self.upstream: Upstream | None = None
        self.leg: Leg | None = None
        self.avoid: set[str] = set()
        self.routed = False
        self.spent = 0.0
        self.t0 = time.monotonic()
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.tasks: list[asyncio.Task] = []
        self.link_task: asyncio.Task | None = None
        self.closed = self.stopping = self.closing = False
        self.unreachable_told = False
        self.reason = "start"  # why the next backend is connected: start, failover, renewed (the last one ended), settings, returned
        self.locked: str | None = None  # realtime.failover same_model: the model the session started on
        self.switched_at = 0.0  # when the current backend was connected
        self.quiet: tuple[float, int] | None = None  # max_turn_seconds: the quietest frame's level and end, in its last second
        self.counter = 0
        self.principal = None
        self.pre: dict = {}

    # ---------------------------------------------------------------- the connection

    async def serve(self) -> None:
        from .proxy import GatewayError

        query = parse_qs(self.ws.scope.get("query_string", b"").decode(errors="replace"))
        intent = (query.get("intent") or [""])[0]
        offered = list(self.ws.scope.get("subprotocols") or [])
        for proto in offered:  # OpenAI's browser form: the key as a subprotocol
            if proto.startswith("openai-insecure-api-key.") and "authorization" not in self.headers:
                self.headers["authorization"] = self.raw_headers["authorization"] = f"Bearer {proto.split('.', 1)[1]}"
        try:
            self.principal = await self.gw.authn.authenticate(self.headers)
        except AuthError as e:
            return await self.deny(e.status, e.message, "authentication_error")
        if intent != "transcription":
            return await self.deny(400, "this gateway serves transcription sessions on /v1/realtime: connect with ?intent=transcription "
                                        "(speech-to-speech conversations aren't served)", "invalid_request_error")
        team = self.gw.cfg.team(self.principal.team)
        # The team's data policy and the caller's, written into the headers every later step reads (decision 72): a HIPAA
        # team's session reaches only hipaa: true backends, at the start and on every failover; a header can't loosen it.
        self.headers = datapolicy.effective_headers(team, self.headers)
        try:
            self.pre = await self.gw.admit(self.principal, team, 0, sid=self.sid)
        except GatewayError as e:
            return await self.deny(e.status, e.message, e.kind)
        await self.ws.accept(subprotocol="realtime" if "realtime" in offered else None,
                             headers=[(SESSION_HEADER.encode(), self.sid.encode())])
        self.gw.metrics.inc("meritorder_transcription_sessions_total", {"event": "opened"})
        responses_ws.hold_at_shutdown()
        responses_ws.OPEN.add(self)  # type: ignore[arg-type]  (told to stop with the Responses sockets: stop())
        SESSIONS.add(self)
        try:
            await self.send({"type": "session.created", "session": self.describe(False)})
            self.tasks = [asyncio.create_task(self.writer()), asyncio.create_task(self.ticker())]
            if responses_ws.stopping():
                await self.stop()
            while True:
                msg = await self.ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                await self.dispatch(msg.get("text") if msg.get("text") is not None else (msg.get("bytes") or b"").decode(errors="replace"))
        finally:
            await self.cleanup()

    async def deny(self, status: int, message: str, kind: str) -> None:
        body = {"error": {"message": message, "type": kind, "param": None, "code": status}}
        self.gw.metrics.inc("meritorder_rejected_requests_total", {"status": str(status), "reason": kind})
        try:
            await self.ws.send_denial_response(JSONResponse(body, status_code=status))
        except RuntimeError:  # a server without the denial extension
            await self.ws.close(code=1008, reason=message[:120])

    async def cleanup(self) -> None:
        self.closed = True
        for task in [*self.tasks, *([self.link_task] if self.link_task else [])]:
            task.cancel()
        await asyncio.gather(*self.tasks, *([self.link_task] if self.link_task else []), return_exceptions=True)
        up, leg = self.upstream, self.leg
        self.upstream = self.leg = None
        if up is not None:
            try:
                await up.close()
            except Exception:  # noqa: BLE001
                pass
        self.bill(leg, final=True)
        self.pending.clear()
        SESSIONS.discard(self)
        responses_ws.OPEN.discard(self)  # type: ignore[arg-type]
        self.gw.metrics.inc("meritorder_transcription_sessions_total", {"event": "closed"})

    def event_id(self) -> str:
        self.counter += 1
        return f"event_{uuid.uuid4().hex[:16]}"

    async def send(self, event: dict) -> None:
        event = {"type": event["type"], "event_id": self.event_id(), **{k: v for k, v in event.items() if k != "type"}}
        try:
            async with self.lock:
                await self.ws.send_text(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
        except Exception:  # noqa: BLE001 (the client has gone: the receive loop ends the session)
            pass

    async def error(self, message: str, code: str | None = None, param: str | None = None, kind: str = "invalid_request_error",
                    event_id: str | None = None) -> None:
        await self.send({"type": "error", "error": {"type": kind, "code": code, "message": message, "param": param, "event_id": event_id}})

    async def end(self, code: str, message: str, kind: str = "invalid_request_error") -> None:
        """Close the session on the gateway's account (a limit, a revoked key, a budget): bill, tell, close (1008)."""
        if self.closing:
            return
        self.closing = True
        if self.leg is not None:
            self.bill(self.leg)
        await self.error(message, code, kind=kind)
        try:
            await self.ws.close(code=1008, reason=message[:120])
        except Exception:  # noqa: BLE001
            pass

    def describe(self, beta: bool) -> dict:
        s = self.settings
        tr = {"model": s.model, "language": s.language, "prompt": s.prompt or ""}
        if s.keywords:
            tr["keywords"] = s.keywords
        if s.diarization:
            tr["diarization"] = True
        if s.domain:
            tr["domain"] = s.domain
        td = dict(self.turn) if self.turn else None
        if beta:
            return {"id": self.sid, "object": "realtime.transcription_session", "input_audio_format": "pcm16",
                    "input_audio_transcription": tr, "turn_detection": td, "input_audio_noise_reduction": None, "include": []}
        return {"type": "transcription", "id": self.sid, "object": "realtime.transcription_session",
                "audio": {"input": {"format": {"type": "audio/pcm", "rate": RATE}, "transcription": tr, "turn_detection": td,
                                    "noise_reduction": None}}, "include": []}

    # ---------------------------------------------------------------- the client's events

    async def dispatch(self, text: str) -> None:
        try:
            msg = json.loads(text)
        except ValueError:
            msg = None
        if not isinstance(msg, dict):
            return await self.error("each message must be a JSON object with a `type`", "invalid_json")
        kind, eid = msg.get("type"), msg.get("event_id")
        if kind == "input_audio_buffer.append":
            await self.append(msg.get("audio"), eid)
        elif kind == "input_audio_buffer.commit":
            await self.commit(eid)
        elif kind == "input_audio_buffer.clear":
            await self.clear()
        elif kind in ("session.update", "transcription_session.update"):
            await self.update(msg, eid)
        else:
            await self.error(f"unknown event type {str(kind)[:64]!r} in a transcription session: send session.update, "
                             "input_audio_buffer.append, .commit or .clear", "unknown_event", "type", event_id=eid)

    async def update(self, msg: dict, eid: str | None) -> None:
        try:
            settings, turn, beta = parse_update(msg, self.settings, self.turn)
        except Refused as e:
            return await self.error(e.message, e.code, e.param, event_id=eid)
        if settings != self.settings and self.routed:
            # A model or option changed mid-session: the turns go on, on a backend that takes the new settings.
            refusal = self.choose_or_refusal(settings)
            if refusal is not None:
                return await self.error(refusal.message, refusal.code, refusal.param, event_id=eid)
            self.settings, self.reason, self.locked = settings, "settings", None
            if self.upstream is not None:
                self.upstream.failure = None
                await self.upstream.close()  # the link reconnects with the new settings, and replays what's untranscribed
        self.settings, self.beta = settings, beta
        if self.turn is not None and turn is None and self.current is not None and self.vad_rest:
            self.current.add(self.vad_rest)
        if turn is not None and self.turn is None:
            self.vad_rest, self.silence = b"", 0
        self.turn = turn
        await self.send({"type": "transcription_session.updated" if beta else "session.updated", "session": self.describe(beta)})
        if not self.routed:
            await self.route(eid)

    async def route(self, eid: str | None = None) -> bool:
        refusal = self.choose_or_refusal(self.settings)
        if refusal is not None:
            await self.error(refusal.message, refusal.code, refusal.param, kind="invalid_request_error" if refusal.status < 500 else "server_error",
                             event_id=eid)
            return False
        self.routed = True
        self.link_task = asyncio.create_task(self.link())
        return True

    async def append(self, audio: Any, eid: str | None) -> None:
        if self.stopping or self.closing:
            return
        try:
            pcm = base64.b64decode(audio or "", validate=True)
        except (binascii.Error, ValueError, TypeError):
            return await self.error("'audio' must be base64 PCM16", "invalid_audio", "audio", event_id=eid)
        if len(pcm) % 2:
            return await self.error("the audio must be whole 16-bit samples", "invalid_audio", "audio", event_id=eid)
        if not pcm:
            return
        events: list[dict] = []
        if self.turn is None:
            if self.current is None:
                self.current = self.new_item(self.audio_ms)
            self.current.add(pcm)
        else:
            events = self.detect(pcm)
        self.audio_ms += len(pcm) * 1000 / BYTES_PER_SECOND
        for event in events:
            if event["type"] == "input_audio_buffer.committed":
                await self.committed(self.pending.get(event["item_id"]) or Item(event["item_id"], 0))
            else:
                await self.send(event)
        await self.bound()
        if not self.routed:
            await self.route(eid)
        self.wake.set()

    def new_item(self, start_ms: float) -> Item:
        item = Item(id=f"item_{uuid.uuid4().hex[:20]}", start_ms=start_ms)
        self.pending[item.id] = item
        return item

    def detect(self, pcm: bytes) -> list[dict]:
        """Server VAD over 20 ms frames: where speech starts (with prefix_padding_ms before it) and where it has stopped
        (after silence_duration_ms of quiet)."""
        td = self.turn or DEFAULT_TURN
        threshold = float(td["threshold"]) * LEVEL_PER_THRESHOLD
        keep = max(0, int(td["prefix_padding_ms"]) // 20)
        events: list[dict] = []
        buf = self.vad_rest + pcm
        whole = len(buf) - len(buf) % FRAME_BYTES
        self.vad_rest = buf[whole:]
        at = self.audio_ms - (len(buf) - len(pcm)) * 1000 / BYTES_PER_SECOND  # where buf starts
        for off in range(0, whole, FRAME_BYTES):
            frame = buf[off:off + FRAME_BYTES]
            t = at + off * 1000 / BYTES_PER_SECOND
            speech = level(frame) > threshold
            if self.current is None:
                if speech:
                    before = b"".join(self.ring)
                    self.ring.clear()
                    start = t - len(before) * 1000 / BYTES_PER_SECOND
                    self.current = self.new_item(start)
                    self.current.add(before + frame)
                    self.silence = 0
                    events.append({"type": "input_audio_buffer.speech_started", "audio_start_ms": int(start), "item_id": self.current.id})
                else:
                    self.ring.append(frame)
                    while len(self.ring) > keep:
                        self.ring.popleft()
            else:
                self.current.add(frame)
                self.silence = 0 if speech else self.silence + 20
                if self.split_at(self.current, level(frame), events):
                    continue
                if self.silence >= td["silence_duration_ms"]:
                    # Committed here, before the next frame may start another turn; the client hears of it in order.
                    item, self.current = self.current, None
                    item.committed, self.silence = True, 0
                    events.append({"type": "input_audio_buffer.speech_stopped", "audio_end_ms": int(t + 20), "item_id": item.id})
                    events.append({"type": "input_audio_buffer.committed", "item_id": item.id})
        return events

    def hold_from(self) -> int | None:
        """realtime.max_turn_seconds: where in a turn its last second starts. The writer holds that second back from the
        backend until the turn is split or ends, so the split can fall anywhere in it."""
        limit = self.gw.cfg.realtime.max_turn_seconds
        return None if limit is None or self.turn is None else int((limit - 1) * BYTES_PER_SECOND)

    def split_at(self, item: Item, lvl: float, events: list[dict]) -> bool:
        """A turn of continuous speech that reached realtime.max_turn_seconds ends at the quietest 20 ms of its last
        second; what follows starts the next turn. True when it was split."""
        hold = self.hold_from()
        if hold is None:
            return False
        end = item.size
        if end <= hold:
            self.quiet = None
            return False
        if self.quiet is None or lvl <= self.quiet[0]:
            self.quiet = (lvl, end)
        if end < hold + BYTES_PER_SECOND:
            return False
        cut = max(self.quiet[1], item.base, item.sent)
        tail = bytes(item.audio[cut - item.base:])
        del item.audio[cut - item.base:]
        item.size, self.quiet = cut, None
        item.committed = True
        nxt = self.new_item(item.start_ms + cut * 1000 / BYTES_PER_SECOND)
        nxt.add(tail)
        self.current = nxt
        events.append({"type": "input_audio_buffer.speech_stopped", "audio_end_ms": item.ms(cut), "item_id": item.id})
        events.append({"type": "input_audio_buffer.committed", "item_id": item.id})
        events.append({"type": "input_audio_buffer.speech_started", "audio_start_ms": int(nxt.start_ms), "item_id": nxt.id})
        return True

    async def commit(self, eid: str | None) -> None:
        if self.current is not None and self.vad_rest:
            self.current.add(self.vad_rest)
            self.vad_rest = b""
        if self.current is None or self.current.size == 0:
            return await self.error("Error committing input audio buffer: the buffer is empty", "input_audio_buffer_commit_empty",
                                    event_id=eid)
        item, self.current = self.current, None
        item.committed = True
        await self.committed(item)

    async def committed(self, item: Item) -> None:
        await self.send({"type": "input_audio_buffer.committed", "previous_item_id": self.previous, "item_id": item.id})
        self.previous = item.id
        self.wake.set()

    async def clear(self) -> None:
        item, self.current = self.current, None
        self.vad_rest, self.silence = b"", 0
        self.ring.clear()
        if item is not None:
            if item.sent > 0:  # some of it is upstream already: transcribed there and dropped here
                item.discarded = item.committed = True
            else:
                self.pending.pop(item.id, None)
        await self.send({"type": "input_audio_buffer.cleared"})
        self.wake.set()

    async def bound(self) -> None:
        """Hold at most realtime.buffer_seconds of untranscribed audio: past it, the oldest goes. What hadn't been sent
        anywhere yet is missing from the transcript, and the client is told."""
        cap = int(self.gw.cfg.realtime.buffer_seconds * BYTES_PER_SECOND)
        total = sum(len(i.audio) for i in self.pending.values())
        for item in list(self.pending.values()):
            if total <= cap:
                break
            n = min(len(item.audio), total - cap)
            if n <= 0:
                continue
            start, end = item.base, item.base + n
            del item.audio[:n]
            item.base, total = end, total - n
            if item.sent < end:  # never sent: lost
                lost_from = max(item.sent, item.gap_to, start)
                item.sent = end
                if end > lost_from:
                    await self.gap(item, lost_from, end, "buffer_full")

    async def gap(self, item: Item, start: int, end: int, reason: str) -> None:
        item.gap_to = max(item.gap_to, end)
        self.gw.metrics.inc("meritorder_transcription_sessions_total", {"event": "gap"})
        await self.send({"type": "meritorder.transcription.gap", "item_id": item.id, "audio_start_ms": item.ms(start),
                         "audio_end_ms": item.ms(end), "reason": reason})

    # ---------------------------------------------------------------- routing

    def candidates(self, settings: Settings):
        """``[(model, route)]`` best first, or a Refused."""
        from . import capabilities
        from .config import reference_cost
        from .media import Job, eligible

        cfg, team = self.gw.cfg, self.gw.cfg.team(self.principal.team)
        requested = settings.model or "transcription"
        asks = settings.asks()
        if requested == "transcription":
            names = [n for n in capabilities.models_that_can("transcription", cfg, self.gw.backends, {"realtime"})
                     if team.allows_model(n)]
            fixed = getattr(cfg.tiers.get("transcription"), "model", None)
            if fixed:  # a tier the configuration fixes to one model: it alone, as for an upload
                names = [n for n in names if n == fixed]
            if not names:
                return Refused("no transcription model configured here takes live sessions", "session.audio.input.transcription.model",
                               "model_not_found", 404)
            models = [cfg.model(n) for n in names]
        else:
            model = cfg.model(requested)
            if model is None or model.kind != "transcription":
                return Refused(f"transcription model '{requested}' is not configured", "session.audio.input.transcription.model",
                               "model_not_found", 404)
            if not team.allows_model(model.name):
                return Refused(f"model '{model.name}' is not allowed for team '{team.name}'", "session.audio.input.transcription.model",
                               "permission_error", 403)
            models = [model]

        def route_ok(m, b, r):
            return capabilities.why_not("realtime", m, b, r, asks) or language_refusal(m, settings.language)

        def per_second(r) -> float:
            return reference_cost("transcription", r.cost_price()) / 60

        out, refusals = [], []
        for m in models:
            job = Job(kind="transcription", requested=m.name, serves=lambda b: dialect(b) != "none", send=None, settle=None,  # type: ignore[arg-type]
                      worst=per_second, asks=asks, route_ok=route_ok)
            picked = eligible(self.gw, team, self.headers, job, m, cost_limit=False)
            if isinstance(picked, tuple):
                out += [(m, r) for r in picked[0]]
            else:
                refusals.append(picked)
        if not out:
            if refusals:
                body = json.loads(bytes(refusals[0].body))
                err = body.get("error") or {}
                return Refused(str(err.get("message") or "no route"), "session.audio.input.transcription", "no_route", refusals[0].status_code)
            return Refused("no backend that takes live sessions is up for this model right now", "session.audio.input.transcription",
                           "backend_unavailable", 503)
        if self.locked is not None and settings is self.settings:  # realtime.failover same_model: its own routes only
            out = [(m, r) for m, r in out if m.name == self.locked]
            if not out:
                return Refused(f"no route of '{self.locked}' is up (realtime.failover: same_model)", "session.audio.input.transcription",
                               "backend_unavailable", 503)
        util, full = self.gw.load(self.pre or {})

        def rank(mr):
            _, r = mr
            b = self.gw.backends[r.backend]
            if b.kind == "self_hosted":
                room = r.backend not in full and util.get(r.backend, 0.0) < 1.0
                return (0 if room else 2, util.get(r.backend, 0.0), per_second(r))
            return (1, 0.0, per_second(r))

        return sorted(out, key=rank)

    def failover_mode(self) -> str:
        return self.team().realtime_failover or self.gw.cfg.realtime.failover

    async def maybe_return(self) -> None:
        """At a turn boundary: a session that's on an API goes back to a self-hosted route that has room again and is
        cheaper, if it hasn't moved for realtime.return_after_seconds. Nothing committed is waiting on the API then."""
        from .config import reference_cost

        leg, up = self.leg, self.upstream
        if leg is None or up is None or leg.backend.kind == "self_hosted" or self.closing or self.stopping:
            return
        if time.monotonic() - self.switched_at < self.gw.cfg.realtime.return_after_seconds:
            return
        if any(i.committed and not i.discarded for i in self.pending.values()):
            return
        picked = self.candidates(self.settings)
        if isinstance(picked, Refused) or not picked:
            return
        _, route = picked[0]
        top = self.gw.backends[route.backend]
        util, full = self.gw.load(self.pre or {})
        if top.kind != "self_hosted" or route.backend in full or util.get(route.backend, 0.0) >= 1.0:
            return
        if reference_cost("transcription", route.cost_price()) >= reference_cost("transcription", leg.route.cost_price()):
            return
        self.reason, up.failure = "returned", None
        await up.close()  # the link connects the best route again: the GPU

    def choose_or_refusal(self, settings: Settings) -> Refused | None:
        picked = self.candidates(settings)
        return picked if isinstance(picked, Refused) else None

    async def link(self) -> None:
        """The session's backend: connect one, read it until it ends or fails, then the next. Audio waits meanwhile."""
        delay = 0.5
        while not self.closed:
            up = await self.connect()
            if up is None:
                if self.closed:
                    return
                if not self.unreachable_told:
                    self.unreachable_told = True
                    await self.error("no backend for this session can be reached right now; the gateway keeps trying, and holds "
                                     f"up to {self.gw.cfg.realtime.buffer_seconds:g} seconds of audio meanwhile", "backend_unavailable",
                                     kind="server_error")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15.0)
                continue
            self.unreachable_told = False
            failure: UpstreamError | None = None
            try:
                await up.run()
            except UpstreamError as e:
                failure = e
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("a live transcription backend failed")
                failure = UpstreamError(502, f"{up.backend.name}: {type(e).__name__}")
            leg = self.leg
            failure = up.failure or failure
            await self.switch(up, failure)
            if leg is not None and not leg.worked and self.reason not in ("settings", "returned"):
                # It failed before transcribing anything: wait before the next, doubling, so a backend that takes the
                # connection and then fails every turn can't make the session spin (its breaker opens meanwhile).
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15.0)
            else:
                delay = 0.5

    async def connect(self) -> Upstream | None:
        picked = self.candidates(self.settings)
        if isinstance(picked, Refused):
            return None
        options = [x for x in picked if x[1].backend not in self.avoid] or picked
        for model, route in options:
            if self.closed:
                return None
            backend = self.gw.backends[route.backend]
            up = make(backend, route.model, self.settings, self.on_event)
            try:
                await asyncio.wait_for(up.open(), OPEN_TIMEOUT * 2)
            except (TimeoutError, UpstreamError) as e:
                err = e if isinstance(e, UpstreamError) else UpstreamError(504, f"{backend.name}: the session didn't open in time")
                await up.close()
                self.failed(backend, route, model, err)
                continue
            ttl = (self.gw.cfg.realtime.max_session_seconds or 86400.0) + 60
            self.leg = Leg(model, route, backend, release=self.gw.inflight.acquire(backend.name, ttl))
            self.upstream, self.switched_at = up, time.monotonic()
            if self.locked is None and self.failover_mode() == "same_model":
                self.locked = model.name
            await self.send({"type": "meritorder.transcription.backend", "session_id": self.sid, "model": model.name,
                             "backend": backend.name, "reason": self.reason,
                             "max_session_seconds": self.gw.cfg.realtime.max_session_seconds,
                             "max_audio_seconds": self.max_audio_seconds(route)})
            self.wake.set()
            return up
        return None

    def max_audio_seconds(self, route) -> float | None:
        """How much more audio this route can take before the per-request cost limit, for the client to know."""
        from .config import reference_cost

        limit = self.gw.cfg.safeguards.max_request_usd
        per_second = reference_cost("transcription", route.cost_price()) / 60
        if limit is None or per_second <= 0:
            return None
        return round(max(0.0, limit - self.spent) / per_second, 1)

    def keepable(self, text: str | None, backend) -> str | None:
        """A provider's words as the gateway may keep them: withheld under HIPAA, or from a hipaa: true backend."""
        return datapolicy.keepable(text, datapolicy.no_content_kept(datapolicy.policy_for(self.team(), self.headers)), backend.cfg)

    def team(self):
        return self.gw.cfg.team(self.principal.team)

    def failed(self, backend, route, model, e: UpstreamError) -> None:
        from .backends import BackendError

        self.avoid.add(backend.name)
        said = self.keepable(e.message, backend) or ""
        self.gw.backend_failed(backend, route.model, BackendError(e.status, said, retryable=e.retryable), model, self.principal.user_id)

    async def switch(self, up: Upstream, failure: UpstreamError | None) -> None:
        """The backend ended or failed: bill it, and get every untranscribed turn ready to go to the next one."""
        if self.upstream is not up:
            return
        leg = self.leg
        self.upstream, self.leg = None, None
        try:
            await up.close()
        except Exception:  # noqa: BLE001
            pass
        self.bill(leg, final=True, error=self.keepable(failure.message, leg.backend) if failure and leg else None)
        if leg is not None and failure is not None:
            self.failed(leg.backend, leg.route, leg.model, failure)
        if failure is not None or self.reason not in ("settings", "returned"):
            self.reason = "failover" if failure is not None else "renewed"
        self.gw.metrics.inc("meritorder_transcription_sessions_total", {"event": "failover" if failure else "renewed"})
        for item in list(self.pending.values()):
            if item.discarded and item.commit_sent:
                self.pending.pop(item.id, None)  # cleared, and its result was to be dropped anyway
                continue
            if item.base > item.gap_to:  # its start went to the old backend only, and isn't held any more
                await self.gap(item, item.gap_to, item.base, "backend_failed" if failure else "backend_ended")
            item.sent, item.commit_sent = item.base, False
            if item.streamed:
                item.restarted = True

    # ---------------------------------------------------------------- to the backend, and back

    async def writer(self) -> None:
        """Send the turns' audio and commits to the current backend, in order, as they come."""
        while True:
            await self.wake.wait()
            self.wake.clear()
            up = self.upstream
            if up is None:
                continue
            try:
                for item in list(self.pending.values()):
                    if up is not self.upstream:
                        break
                    at = item.sent - item.base
                    upto = len(item.audio)
                    hold = self.hold_from() if item is self.current else None
                    if hold is not None and item.size > hold:
                        upto = max(at, hold - item.base)
                    if at < upto:
                        chunk = bytes(item.audio[at:upto])
                        item.sent += len(chunk)
                        if self.leg is not None:
                            self.leg.seconds += len(chunk) / BYTES_PER_SECOND
                        await up.audio(item.id, chunk)
                    if item.committed and not item.commit_sent and up is self.upstream:
                        item.commit_sent, item.committed_at = True, time.monotonic()
                        await up.commit(item.id)
            except UpstreamError as e:
                if up is self.upstream:
                    up.failure = e
                    await up.close()
            except Exception as e:
                log.exception("sending to a live transcription backend failed")
                if up is self.upstream:
                    up.failure = UpstreamError(502, f"{up.backend.name}: {type(e).__name__}")
                    await up.close()

    async def on_event(self, ev) -> None:
        item = self.pending.get(ev.item_id)
        if item is None:
            return
        if isinstance(ev, Delta):
            if not (item.discarded or item.restarted):
                item.streamed = True
                await self.send({"type": "conversation.item.input_audio_transcription.delta", "item_id": item.id, "content_index": 0,
                                 "delta": ev.text})
        elif isinstance(ev, Segment):
            if not item.discarded and self.settings.diarization:
                await self.send({"type": "conversation.item.input_audio_transcription.segment", "item_id": item.id, "content_index": 0,
                                 "id": f"seg_{uuid.uuid4().hex[:12]}", "start": round(ev.start, 3), "end": round(ev.end, 3),
                                 "speaker": ev.speaker, "text": ev.text})
        elif isinstance(ev, Done):
            if self.leg is not None and not self.leg.worked:
                self.leg.worked = True
                self.gw.backend_worked(self.leg.backend, self.leg.route.model)
            self.pending.pop(item.id, None)
            usage = ev.usage if isinstance(ev.usage, dict) else {}
            if usage.get("type") == "tokens" and self.leg is not None:
                self.leg.input_tokens += int(usage.get("input_tokens") or 0)
                self.leg.output_tokens += int(usage.get("output_tokens") or 0)
            if not item.discarded:
                await self.send({"type": "conversation.item.input_audio_transcription.completed", "item_id": item.id, "content_index": 0,
                                 "transcript": ev.text, "usage": {"type": "duration", "seconds": round(item.size / BYTES_PER_SECOND, 3)}})
            await self.maybe_return()
        elif isinstance(ev, Failed):
            self.pending.pop(item.id, None)
            if not item.discarded:
                await self.send({"type": "conversation.item.input_audio_transcription.failed", "item_id": item.id, "content_index": 0,
                                 "error": {"type": "transcription_error", "code": ev.code, "message": ev.message, "param": None}})

    # ---------------------------------------------------------------- limits, the ledger, stopping

    async def ticker(self) -> None:
        cfg = self.gw.cfg.realtime
        next_bill = time.monotonic() + cfg.ledger_seconds
        while True:
            await asyncio.sleep(TICK)
            now = time.monotonic()
            up = self.upstream
            if up is not None and any(i.commit_sent and now - i.committed_at > cfg.stall_seconds for i in self.pending.values()):
                up.failure = UpstreamError(504, f"{up.backend.name}: no transcript for {cfg.stall_seconds:g} seconds after a turn ended")
                await up.close()
            if cfg.max_session_seconds is not None and now - self.t0 >= cfg.max_session_seconds:
                return await self.end("session_time_limit", f"this session reached its {cfg.max_session_seconds:g}-second limit "
                                                            "(realtime.max_session_seconds); start a new one")
            limit = self.gw.cfg.safeguards.max_request_usd
            if limit is not None and self.spent + self.unbilled() >= limit:
                return await self.end("session_cost_limit", f"this session reached the ${limit:,.2f} per-request cost limit "
                                                            "(safeguards.max_request_usd); start a new one")
            if now >= next_bill:
                next_bill = now + cfg.ledger_seconds
                if self.leg is not None:
                    self.bill(self.leg)
                if not await self.still_allowed():
                    return

    async def still_allowed(self) -> bool:
        from .proxy import GatewayError

        try:
            self.principal = await self.gw.authn.authenticate(self.raw_headers)
        except AuthError as e:
            await self.end("authentication_error", e.message, "authentication_error")
            return False
        team = self.gw.cfg.team(self.principal.team)
        self.headers = datapolicy.effective_headers(team, self.raw_headers)  # the team's policy as it is now
        try:
            # Budgets only: the session's start counted against the rate limits, its minutes don't.
            self.pre = await self.gw.admit(self.principal, team, 0, sid=self.sid, rates=False)
        except GatewayError as e:
            await self.end("budget_exceeded" if e.status == 429 else "permission_error", e.message, e.kind)
            return False
        return True

    def unbilled(self) -> float:
        leg = self.leg
        if leg is None:
            return 0.0
        return self.cost(leg, leg.seconds - leg.billed)

    @staticmethod
    def cost(leg: Leg, seconds: float) -> float:
        from .transcription import cost_of

        usage = {"type": "tokens", "input_tokens": leg.input_tokens, "output_tokens": leg.output_tokens} \
            if leg.input_tokens or leg.output_tokens else None
        return cost_of(leg.route.cost_price(), seconds, usage)

    def bill(self, leg: Leg | None, final: bool = False, error: str | None = None) -> None:
        """A ledger row for what this backend took since its last one (no text: the seconds, any tokens, the cost)."""
        from .proxy import request_tags
        from .store import SAVINGS_FIELDS

        if leg is None:
            return
        seconds = leg.seconds - leg.billed
        if seconds > 0 or leg.input_tokens or leg.output_tokens:
            cost = self.cost(leg, seconds)
            leg.billed, tokens_in, tokens_out = leg.seconds, leg.input_tokens, leg.output_tokens
            leg.input_tokens = leg.output_tokens = 0
            self.spent += cost
            tags = request_tags(self.headers, self.principal)
            if self.settings.provider_options:
                tags["provider_options"] = "1"
            row = {f: 0 for f in ("cache_read_tokens", "cache_write_tokens", *SAVINGS_FIELDS)}
            row.update(id=uuid.uuid4(), ts=datetime.now(UTC), user_id=self.principal.user_id, team=self.principal.team,
                       key_id=self.principal.key_id, session_id=self.sid, tags=tags, client_format="transcription",
                       requested_model=self.settings.model or "transcription", floor=None, served_model=leg.model.name,
                       upstream_model=leg.route.model, backend=leg.backend.name, backend_kind=leg.backend.kind, status=200,
                       error=(error or "")[:500] or None, stream=True, upgraded=False, proxy_cache=False, units=round(seconds, 3),
                       input_tokens=tokens_in, output_tokens=tokens_out, actual_cost=cost, served_api_cost=cost, baseline_cost=cost,
                       list_cost=cost, latency_ms=int((time.monotonic() - leg.opened) * 1000), ttft_ms=None)
            self.gw.observe(row, spend_keys=self.gw.spend_keys(self.principal, self.sid))
            self.gw.spawn(self.gw.ledger_queue.write(row))
            self.gw.metrics.inc("meritorder_transcription_audio_seconds_total", {"backend": leg.backend.name}, seconds)
        if final and leg.release is not None:
            leg.release()
            leg.release = None

    async def stop(self) -> None:
        """The gateway is stopping: the open turn is committed, the client told where its audio stops being heard, and
        the session closed (1012) once its turns are transcribed (or the server's time to stop is over)."""
        if self.stopping:
            return
        self.stopping = True
        if self.current is not None and self.current.size:
            if self.vad_rest:
                self.current.add(self.vad_rest)
                self.vad_rest = b""
            item, self.current = self.current, None
            item.committed = True
            await self.committed(item)
        await self.send({"type": "meritorder.transcription.stopping", "audio_end_ms": int(self.audio_ms),
                         "message": "this gateway is stopping: the audio so far is being transcribed; reconnect with the same "
                                    f"{SESSION_HEADER} and send the audio from audio_end_ms on"})
        while any(not i.discarded for i in self.pending.values()) and not self.closed and (self.routed or not self.pending):
            await asyncio.sleep(0.05)
        try:
            async with self.lock:
                await self.ws.close(code=responses_ws.STOP_CODE, reason=responses_ws.STOP_REASON)
        except Exception:  # noqa: BLE001
            pass

