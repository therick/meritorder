"""Live speech to text (realtime.py, decision 111): OpenAI's Realtime API in transcription mode at /v1/realtime, on mock
backends here (the adapters, against fake providers on localhost, are in test_realtime_upstreams.py): the session's
settings and refusals, server VAD and commits, the ledger per backend, limits, failover with replay and gap events, and
a gateway that stops."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import math
import struct

import pytest
import yaml
from conftest import TEST_CONFIG, TEST_KEY, ledger

from meritorder import datapolicy, realtime, realtime_upstreams
from meritorder.app import create_app
from meritorder.config import load_config
from meritorder.realtime_upstreams import BYTES_PER_SECOND, UpstreamError


@pytest.fixture
def cfg(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"]["mock-b"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0}
    raw["backends"]["mock-mistral"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0, "base_url": "https://api.mistral.ai/v1",
                                       "realtime": "none"}
    raw["models"]["live"] = {"kind": "transcription", "features": ["realtime", "language", "prompt", "keywords", "timestamps", "stream"],
                             "routes": [{"backend": "mock-openai", "model": "live-1", "price": {"per_second": 0.0001}},
                                        {"backend": "mock-b", "model": "live-b", "price": {"per_second": 0.0002}}]}
    raw["models"]["medical"] = {"kind": "transcription", "languages": ["en-US"],
                                "features": ["realtime", "language", "diarization", "medical"],
                                "routes": [{"backend": "mock-b", "model": "medical-1", "price": {"per_second": 0.00125}}]}
    # HIPAA: mock-c is stated as covered by a BAA; the clinic team's data policy requires it.
    raw["backends"]["mock-c"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0, "hipaa": True}
    raw["models"]["covered"] = {"kind": "transcription", "features": ["realtime", "language"],
                                "routes": [{"backend": "mock-b", "model": "covered-b", "price": {"per_second": 0.0002}},
                                           {"backend": "mock-c", "model": "covered-c", "price": {"per_second": 0.0003}}]}
    raw["teams"]["clinic"] = {"budget_usd_month": 100, "data_policy": {"hipaa": "required"}}
    raw["auth"]["static_keys"].append({"key": CLINIC_KEY, "user": "dee", "team": "clinic", "role": "user"})
    raw["models"]["files-only"] = {"kind": "transcription",
                                   "routes": [{"backend": "mock-mistral", "model": "voxtral", "price": {"per_second": 0.00001}}]}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(realtime, "TICK", 0.02)
    from meritorder import responses_ws

    monkeypatch.setitem(responses_ws._stop, "stopping", False)


CLINIC_KEY = "mo-clinic-key"


def tone(seconds: float, amplitude: int = 8000) -> bytes:
    n = int(realtime_upstreams.RATE * seconds)
    return b"".join(struct.pack("<h", int(amplitude * math.sin(i / 8))) for i in range(n))


def silence(seconds: float) -> bytes:
    return bytes(int(BYTES_PER_SECOND * seconds))


class Socket:
    """A WebSocket client driving the ASGI app directly, in the test's own event loop."""

    def __init__(self, app, headers: dict[str, str], query: str = "intent=transcription", subprotocols: list[str] | None = None):
        self.app, self.inbox, self.outbox = app, asyncio.Queue(), asyncio.Queue()
        self.scope = {"type": "websocket", "asgi": {"version": "3.0"}, "path": "/v1/realtime", "raw_path": b"/v1/realtime",
                      "root_path": "", "query_string": query.encode(), "scheme": "ws", "server": ("test", 80), "client": ("127.0.0.1", 1),
                      "subprotocols": subprotocols or [], "extensions": {"websocket.http.response": {}},
                      "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
        self.accepted: dict | None = None
        self.denied: dict | None = None
        self.closed: dict | None = None

    async def open(self) -> Socket:
        self.task = asyncio.create_task(self.app(self.scope, self.inbox.get, self.outbox.put))
        await self.inbox.put({"type": "websocket.connect"})
        first = await asyncio.wait_for(self.outbox.get(), 5)
        if first["type"] == "websocket.accept":
            self.accepted = first
        elif first["type"] == "websocket.http.response.start":
            body = await asyncio.wait_for(self.outbox.get(), 5)
            self.denied = {"status": first["status"], "body": json.loads(body["body"])}
        else:
            self.denied = first
        return self

    async def send(self, value) -> None:
        await self.inbox.put({"type": "websocket.receive", "text": value if isinstance(value, str) else json.dumps(value)})

    async def audio(self, pcm: bytes, chunk: int = 9600) -> None:
        for i in range(0, len(pcm), chunk):
            await self.send({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm[i:i + chunk]).decode()})

    async def recv(self, timeout: float = 5) -> dict:
        msg = await asyncio.wait_for(self.outbox.get(), timeout)
        if msg["type"] == "websocket.close":
            self.closed = msg
            raise EOFError(msg)
        assert msg["type"] == "websocket.send", msg
        return json.loads(msg["text"])

    async def until(self, kind: str, timeout: float = 5) -> list[dict]:
        events = []
        while not events or events[-1]["type"] != kind:
            events.append(await self.recv(timeout))
        return events

    async def configure(self, **transcription) -> list[dict]:
        turn = transcription.pop("turn_detection", None)
        await self.send({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
            "format": {"type": "audio/pcm", "rate": 24000}, "transcription": transcription, "turn_detection": turn}}}})
        return await self.until("session.updated")

    async def close(self) -> None:
        await self.inbox.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 5)


def connect(gateway, key: str = TEST_KEY, query: str = "intent=transcription", **headers) -> Socket:
    return Socket(create_app(gateway=gateway), {"authorization": f"Bearer {key}", **headers}, query)


def kinds(events: list[dict]) -> list[str]:
    return [e["type"] for e in events]


# --------------------------------------------------------------- a session

async def test_a_turn_committed_by_the_client(gateway):
    ws = await connect(gateway, **{"x-meritorder-session": "visit-42"}).open()
    assert ws.accepted and (b"x-meritorder-session", b"visit-42") in ws.accepted["headers"]
    created = await ws.recv()
    assert created["type"] == "session.created" and created["session"]["type"] == "transcription"
    assert created["session"]["id"] == "visit-42" and created["event_id"].startswith("event_")
    updated = await ws.configure(model="live")
    assert updated[-1]["session"]["audio"]["input"]["transcription"]["model"] == "live"
    assert updated[-1]["session"]["audio"]["input"]["turn_detection"] is None
    chosen = await ws.until("meritorder.transcription.backend")
    assert chosen[-1]["backend"] == "mock-openai" and chosen[-1]["model"] == "live" and chosen[-1]["session_id"] == "visit-42"
    await ws.audio(tone(1.5))
    await ws.send({"type": "input_audio_buffer.commit"})
    events = await ws.until("conversation.item.input_audio_transcription.completed")
    committed = next(e for e in events if e["type"] == "input_audio_buffer.committed")
    deltas = [e for e in events if e["type"] == "conversation.item.input_audio_transcription.delta"]
    done = events[-1]
    assert committed["previous_item_id"] is None and committed["item_id"] == done["item_id"]
    assert "".join(d["delta"] for d in deltas) == done["transcript"] == "[live-1] heard 1.5 seconds"
    assert done["usage"] == {"type": "duration", "seconds": 1.5} and done["content_index"] == 0
    await ws.close()
    rows = await ledger(gateway)
    assert len(rows) == 1
    row = rows[0]
    assert row["client_format"] == "transcription" and row["stream"] and row["session_id"] == "visit-42"
    assert row["backend"] == "mock-openai" and row["upstream_model"] == "live-1" and row["served_model"] == "live"
    assert row["units"] == pytest.approx(1.5) and row["actual_cost"] == pytest.approx(1.5 * 0.0001)
    assert "heard" not in json.dumps(row, default=str)  # no transcript text on the ledger


async def test_server_vad_finds_the_turns(gateway):
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.send({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
        "transcription": {"model": "live"}, "turn_detection": {"type": "server_vad", "silence_duration_ms": 400, "prefix_padding_ms": 200}}}}})
    await ws.until("session.updated")
    await ws.audio(silence(1.0) + tone(1.0) + silence(0.6) + tone(0.5) + silence(0.6))
    events = await ws.until("conversation.item.input_audio_transcription.completed")
    events += await ws.until("conversation.item.input_audio_transcription.completed")
    started = [e for e in events if e["type"] == "input_audio_buffer.speech_started"]
    stopped = [e for e in events if e["type"] == "input_audio_buffer.speech_stopped"]
    committed = [e for e in events if e["type"] == "input_audio_buffer.committed"]
    assert len(started) == len(stopped) == len(committed) == 2
    assert started[0]["audio_start_ms"] == 800  # 200 ms of padding before the speech at 1000 ms
    assert 2400 <= stopped[0]["audio_end_ms"] <= 2420  # the speech ends at 2000 ms, and 400 ms of quiet ends the turn
    assert committed[1]["previous_item_id"] == committed[0]["item_id"]
    done = [e for e in events if e["type"].endswith(".completed")]
    assert [d["item_id"] for d in done] == [c["item_id"] for c in committed]
    await ws.close()
    rows = await ledger(gateway)
    # Only the turns' audio went upstream: 0.2 + 1.0 + 0.4 seconds, then 0.2 + 0.5 + 0.4: the silence between isn't paid for.
    assert sum(r["units"] for r in rows) == pytest.approx(2.7, abs=0.05)


async def test_beta_shape_and_the_tier(gateway):
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.send({"type": "transcription_session.update", "session": {"input_audio_format": "pcm16",
                                                                       "input_audio_transcription": {"language": "en"},
                                                                       "turn_detection": None}})
    updated = (await ws.until("transcription_session.updated"))[-1]
    assert updated["session"]["input_audio_transcription"]["language"] == "en" and updated["session"]["turn_detection"] is None
    chosen = (await ws.until("meritorder.transcription.backend"))[-1]
    assert chosen["model"] == "live"  # the tier: the transcription models that take live sessions, cheapest first
    await ws.audio(tone(0.2))
    await ws.send({"type": "input_audio_buffer.commit"})
    assert (await ws.until("conversation.item.input_audio_transcription.completed"))[-1]["transcript"].startswith("[live-1]")
    await ws.close()


async def test_refusals_by_name(gateway):
    ws = await connect(gateway).open()
    await ws.recv()

    async def refused(session: dict) -> dict:
        await ws.send({"type": "session.update", "session": session})
        e = await ws.recv()
        assert e["type"] == "error", e
        return e["error"]

    assert (await refused({"type": "realtime"}))["param"] == "session.type"
    e = await refused({"type": "transcription", "audio": {"input": {"format": {"type": "audio/pcmu"}}}})
    assert e["param"] == "session.audio.input.format"
    e = await refused({"type": "transcription", "audio": {"input": {"turn_detection": {"type": "semantic_vad"}}}})
    assert "semantic_vad" in e["message"]
    e = await refused({"type": "transcription", "audio": {"input": {"noise_reduction": {"type": "near_field"}}}})
    assert "noise reduction" in e["message"]
    e = await refused({"type": "transcription", "audio": {"input": {"transcription": {"model": "live", "delay": "low"}}}})
    assert e["param"] == "session.audio.input.transcription.delay" and "provider_options" in e["message"]
    e = await refused({"type": "transcription", "audio": {"input": {"transcription": {"provider_options": {"model": "x"}}}}})
    assert "can't set 'model'" in e["message"]
    e = await refused({"type": "transcription", "include": ["item.input_audio_transcription.logprobs"]})
    assert e["param"] == "session.include"
    # A model with no live route, one not configured, and an option no route of the model has: refused by name.
    await ws.send({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {"transcription": {"model": "nope"}}}}})
    e = (await ws.until("error"))[-1]["error"]
    assert e["code"] == "model_not_found"
    await ws.send({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
        "transcription": {"model": "live", "domain": "medical"}}}}})
    e = (await ws.until("error"))[-1]["error"]
    assert "transcription.domain=medical" in e["message"] and "Models that can: medical" in e["message"]
    await ws.send({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
        "transcription": {"model": "medical", "language": "fr"}}}}})
    e = (await ws.until("error"))[-1]["error"]
    assert "language 'fr' isn't among this model's languages (en-US)" in e["message"]
    await ws.send({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
        "transcription": {"model": "files-only"}}}}})
    e = (await ws.until("error"))[-1]["error"]
    assert "realtime" in e["message"] or "live" in e["message"]
    await ws.send({"type": "input_audio_buffer.commit"})
    assert (await ws.until("error"))[-1]["error"]["code"] == "input_audio_buffer_commit_empty"
    await ws.send({"type": "conversation.item.create"})
    assert (await ws.until("error"))[-1]["error"]["code"] == "unknown_event"
    await ws.send("not json")
    assert (await ws.until("error"))[-1]["error"]["code"] == "invalid_json"
    await ws.send({"type": "input_audio_buffer.append", "audio": "***"})
    assert (await ws.until("error"))[-1]["error"]["code"] == "invalid_audio"
    await ws.close()


async def test_handshake_refusals(gateway):
    ws = await connect(gateway, key="wrong").open()
    assert ws.denied["status"] == 401
    ws = await connect(gateway, query="model=gpt-realtime").open()
    assert ws.denied["status"] == 400 and "intent=transcription" in ws.denied["body"]["error"]["message"]
    # OpenAI's browser form: the key as a subprotocol.
    sock = Socket(create_app(gateway=gateway), {}, subprotocols=["realtime", f"openai-insecure-api-key.{TEST_KEY}"])
    await sock.open()
    assert sock.accepted and sock.accepted.get("subprotocol") == "realtime"
    await sock.close()


async def test_data_policy_applies(gateway):
    ws = await connect(gateway, **{"x-meritorder-allowed-providers": "anthropic"}).open()
    await ws.recv()
    await ws.configure(model="live")
    e = (await ws.until("error"))[-1]["error"]
    assert "data_policy" in e["message"]
    await ws.close()


async def test_medical_options_and_segments(gateway):
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="medical", language="en", diarization=True, domain="medical")
    await ws.until("meritorder.transcription.backend")
    await ws.audio(tone(0.5))
    await ws.send({"type": "input_audio_buffer.commit"})
    events = await ws.until("conversation.item.input_audio_transcription.completed")
    seg = next(e for e in events if e["type"] == "conversation.item.input_audio_transcription.segment")
    assert seg["speaker"] == "speaker_0" and seg["end"] == pytest.approx(0.5)
    await ws.close()


async def test_clear_drops_the_turn(gateway):
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    await ws.until("meritorder.transcription.backend")
    await ws.audio(tone(0.3))
    await ws.send({"type": "input_audio_buffer.clear"})
    await ws.until("input_audio_buffer.cleared")
    await ws.audio(tone(0.2))
    await ws.send({"type": "input_audio_buffer.commit"})
    events = await ws.until("conversation.item.input_audio_transcription.completed")
    done = [e for e in events if e["type"].endswith(".completed")]
    assert len(done) == 1 and done[0]["transcript"] == "[live-1] heard 0.2 seconds"
    await ws.close()


# --------------------------------------------------------------- failover

def failing_after(gateway, backend: str, turns: int, clean: bool = False):
    """The mock backend's upstream fails (or ends normally) once it has been sent ``turns`` commits."""
    original = realtime_upstreams.MockRealtime.commit

    async def commit(self, item_id):
        if self.backend.name == backend:
            self.commits = getattr(self, "commits", 0) + 1
            if self.commits > turns:
                await self.queue.put(None if clean else UpstreamError(503, f"{backend}: the GPU went away"))
                return
        await original(self, item_id)

    return commit


async def test_failover_replays_the_untranscribed_turn(gateway, monkeypatch):
    monkeypatch.setattr(realtime_upstreams.MockRealtime, "commit", failing_after(gateway, "mock-openai", 1))
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    await ws.until("meritorder.transcription.backend")
    await ws.audio(tone(1.0))
    await ws.send({"type": "input_audio_buffer.commit"})
    first = (await ws.until("conversation.item.input_audio_transcription.completed"))[-1]
    await ws.audio(tone(2.0))
    await ws.send({"type": "input_audio_buffer.commit"})
    events = await ws.until("conversation.item.input_audio_transcription.completed")
    moved = next(e for e in events if e["type"] == "meritorder.transcription.backend")
    assert moved["backend"] == "mock-b" and moved["reason"] == "failover"
    committed = next(e for e in events if e["type"] == "input_audio_buffer.committed")
    done = events[-1]
    assert done["item_id"] == committed["item_id"] != first["item_id"]  # the same turn, on the next backend
    assert done["transcript"] == "[live-b] heard 2.0 seconds"
    assert not [e for e in events if e["type"] == "meritorder.transcription.gap"]  # all of it was held, and replayed
    await ws.close()
    rows = await ledger(gateway)
    by = {r["backend"]: r for r in rows}
    # Each backend is paid for what it was sent: the failed one both turns, the next the replayed one.
    assert by["mock-openai"]["units"] == pytest.approx(3.0) and by["mock-b"]["units"] == pytest.approx(2.0)
    assert "GPU went away" in by["mock-openai"]["error"]


async def test_a_backend_that_ends_its_session_is_renewed(gateway, monkeypatch):
    monkeypatch.setattr(realtime_upstreams.MockRealtime, "commit", failing_after(gateway, "mock-openai", 0, clean=True))
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    await ws.until("meritorder.transcription.backend")
    await ws.audio(tone(0.5))
    await ws.send({"type": "input_audio_buffer.commit"})
    events = await ws.until("meritorder.transcription.backend")
    assert events[-1]["backend"] == "mock-openai"  # not failed: the same backend again, first
    await ws.close()


async def test_audio_beyond_the_buffer_is_reported_missing(gateway, monkeypatch):
    gateway.cfg.realtime.buffer_seconds = 1.0
    started = asyncio.Event()

    async def never(self):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(realtime_upstreams.MockRealtime, "open", never)
    monkeypatch.setattr(realtime_upstreams, "OPEN_TIMEOUT", 0.05)
    monkeypatch.setattr(realtime, "OPEN_TIMEOUT", 0.05)
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    await ws.audio(tone(2.5))
    gaps = []
    while not gaps:
        e = await ws.recv()
        if e["type"] == "meritorder.transcription.gap":
            gaps.append(e)
    assert gaps[0]["reason"] == "buffer_full" and gaps[0]["audio_start_ms"] == 0 and gaps[0]["audio_end_ms"] > 0
    await ws.close()


# --------------------------------------------------------------- limits and the ledger

async def test_rows_as_it_goes_and_the_cost_limit(gateway):
    gateway.cfg.realtime.ledger_seconds = 0.05
    gateway.cfg.safeguards.max_request_usd = 0.0003  # 3 seconds at 0.0001
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    chosen = (await ws.until("meritorder.transcription.backend"))[-1]
    assert chosen["max_audio_seconds"] == pytest.approx(3.0)
    await ws.audio(tone(2.0))
    await ws.send({"type": "input_audio_buffer.commit"})
    await ws.until("conversation.item.input_audio_transcription.completed")
    await asyncio.sleep(0.1)
    assert (await ledger(gateway))  # a row before the session ends
    await ws.audio(tone(1.5))
    events = []
    with pytest.raises(EOFError):
        while True:
            events.append(await ws.recv())
    assert events[-1]["type"] == "error" and events[-1]["error"]["code"] == "session_cost_limit"
    assert ws.closed["code"] == 1008
    await ws.close()
    rows = await ledger(gateway)
    assert sum(r["units"] for r in rows) == pytest.approx(3.5)


async def test_the_session_time_limit(gateway):
    gateway.cfg.realtime.max_session_seconds = 0.2
    ws = await connect(gateway).open()
    await ws.recv()
    events = []
    with pytest.raises(EOFError):
        while True:
            events.append(await ws.recv())
    assert events[-1]["error"]["code"] == "session_time_limit"
    await ws.close()


async def test_a_revoked_key_ends_the_session(gateway, monkeypatch):
    gateway.cfg.realtime.ledger_seconds = 0.05
    ws = await connect(gateway).open()
    await ws.recv()
    from meritorder.auth import AuthError

    async def revoked(headers):
        raise AuthError(401, "this key was revoked")

    monkeypatch.setattr(gateway.authn, "authenticate", revoked)
    events = []
    with pytest.raises(EOFError):
        while True:
            events.append(await ws.recv())
    assert events[-1]["error"]["code"] == "authentication_error"
    await ws.close()


async def test_a_spent_budget_refuses_the_session(gateway):
    gateway.cfg.team("default").budget_usd_month = 0.0
    ws = await connect(gateway).open()
    assert ws.denied["status"] == 429


# --------------------------------------------------------------- stopping

async def test_a_stopping_gateway_finishes_the_turns_then_closes(gateway):
    from meritorder import responses_ws

    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    await ws.until("meritorder.transcription.backend")
    await ws.audio(tone(0.8))
    await asyncio.sleep(0.05)
    responses_ws.stop_all()
    events = []
    with pytest.raises(EOFError):
        while True:
            events.append(await ws.recv())
    assert ws.closed["code"] == 1012
    names = kinds(events)
    assert "input_audio_buffer.committed" in names and "meritorder.transcription.stopping" in names
    assert names[-1] == "conversation.item.input_audio_transcription.completed"
    stopping = next(e for e in events if e["type"] == "meritorder.transcription.stopping")
    assert stopping["audio_end_ms"] == 800
    await ws.close()
    assert not realtime.SESSIONS
    assert (await ledger(gateway))[0]["units"] == pytest.approx(0.8)


async def test_metrics(gateway, client):
    ws = await connect(gateway).open()
    await ws.recv()
    text = (await client.get("/metrics")).text
    assert "meritorder_transcription_sessions_open 1" in text
    await ws.close()


def test_capabilities_name_live_sessions(gateway):
    from meritorder import capabilities

    assert "realtime" in capabilities.model_features("transcription", gateway.cfg.model("live"), gateway.backends)
    assert "realtime" not in capabilities.model_features("transcription", gateway.cfg.model("files-only"), gateway.backends)
    assert capabilities.describe()["realtime"]["medical"] == "transcription.domain=medical"


# --------------------------------------------------------------- the session's settings, refused by name

GA = "session.audio.input.transcription"


@pytest.mark.parametrize("session, param", [
    ("nope", "session"),
    ({"type": "transcription", "audio": "x"}, "session.audio"),
    ({"type": "transcription", "audio": {"input": "x"}}, "session.audio.input"),
    ({"type": "transcription", "audio": {"input": {"echo": 1}}}, "session.audio.input.echo"),
    ({"type": "transcription", "voice": "alloy"}, "session.voice"),
    ({"type": "transcription", "audio": {"input": {"transcription": "x"}}}, GA),
    ({"type": "transcription", "audio": {"input": {"transcription": {"languages": "en"}}}}, f"{GA}.languages"),
    ({"type": "transcription", "audio": {"input": {"transcription": {"languages": ["en", "fr"]}}}}, f"{GA}.languages"),
    ({"type": "transcription", "audio": {"input": {"transcription": {"language": "en", "languages": ["fr"]}}}}, f"{GA}.languages"),
    ({"type": "transcription", "audio": {"input": {"transcription": {"prompt": 3}}}}, f"{GA}.prompt"),
    ({"type": "transcription", "audio": {"input": {"transcription": {"keywords": "a"}}}}, f"{GA}.keywords"),
    ({"type": "transcription", "audio": {"input": {"transcription": {"diarization": "yes"}}}}, f"{GA}.diarization"),
    ({"type": "transcription", "audio": {"input": {"transcription": {"domain": "legal"}}}}, f"{GA}.domain"),
    ({"type": "transcription", "audio": {"input": {"transcription": {"provider_options": "x"}}}}, f"{GA}.provider_options"),
    ({"type": "transcription", "audio": {"input": {"turn_detection": "on"}}}, "session.audio.input.turn_detection"),
    ({"type": "transcription", "audio": {"input": {"turn_detection": {"idle_timeout_ms": 5}}}},
     "session.audio.input.turn_detection.idle_timeout_ms"),
    ({"type": "transcription", "audio": {"input": {"turn_detection": {"threshold": 2}}}}, "session.audio.input.turn_detection.threshold"),
    ({"type": "transcription", "audio": {"input": {"turn_detection": {"silence_duration_ms": True}}}},
     "session.audio.input.turn_detection.silence_duration_ms"),
])
def test_settings_refused(session, param):
    with pytest.raises(realtime.Refused) as e:
        realtime.parse_update({"type": "session.update", "session": session}, realtime.Settings(), None)
    assert e.value.param == param


def test_settings_taken():
    s, turn, beta = realtime.parse_update({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
        "transcription": {"model": "m", "languages": ["en"], "keywords": ["molar"], "diarization": True, "domain": "general",
                          "provider_options": {"specialty": "CARDIOLOGY"}},
        "turn_detection": {"type": "server_vad", "threshold": 0.2, "create_response": True}}}}}, realtime.Settings(), None)
    assert (s.model, s.language, s.keywords, s.diarization, s.domain) == ("m", "en", ["molar"], True, None)
    assert s.asks() == {"realtime", "language", "keywords", "diarization"}
    assert turn["threshold"] == 0.2 and turn["silence_duration_ms"] == 500 and not beta
    with pytest.raises(realtime.Refused):
        realtime.parse_update({"type": "transcription_session.update", "session": {"input_audio_format": "g711_ulaw"}}, s, None)
    with pytest.raises(realtime.Refused) as e:
        realtime.parse_update({"type": "transcription_session.update", "session": {"input_audio_noise_reduction": {"type": "far_field"}}}, s, None)
    assert e.value.param == "session.input_audio_noise_reduction"


# --------------------------------------------------------------- more of a session

async def test_settings_change_mid_session_moves_the_session(gateway):
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    await ws.until("meritorder.transcription.backend")
    await ws.audio(tone(0.4))
    await ws.configure(model="medical")  # the open turn goes on, at a backend that takes the new settings
    moved = (await ws.until("meritorder.transcription.backend"))[-1]
    assert moved["model"] == "medical" and moved["reason"] == "settings"
    await ws.audio(tone(0.2))
    await ws.send({"type": "input_audio_buffer.commit"})
    done = (await ws.until("conversation.item.input_audio_transcription.completed"))[-1]
    assert done["transcript"] == "[medical-1] heard 0.6 seconds"  # the whole turn, replayed there
    # A change no route can take is refused, and the session stays where it is.
    await ws.send({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
        "transcription": {"model": "medical", "language": "de"}}}}})
    assert "language 'de'" in (await ws.until("error"))[-1]["error"]["message"]
    await ws.close()


async def test_a_turn_the_backend_fails(gateway, monkeypatch):
    async def commit(self, item_id):
        await self.queue.put(realtime_upstreams.Failed(item_id, "audio too noisy", "transcription_failed"))

    monkeypatch.setattr(realtime_upstreams.MockRealtime, "commit", commit)
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    await ws.audio(tone(0.2))
    await ws.send({"type": "input_audio_buffer.commit"})
    failed = (await ws.until("conversation.item.input_audio_transcription.failed"))[-1]
    assert failed["error"]["message"] == "audio too noisy" and failed["error"]["code"] == "transcription_failed"
    await ws.close()


async def test_a_stalled_backend_is_left(gateway, monkeypatch):
    gateway.cfg.realtime.stall_seconds = 0.1
    calls = []
    original = realtime_upstreams.MockRealtime.commit

    async def silent(self, item_id):
        calls.append(self.backend.name)
        if self.backend.name == "mock-b":
            await original(self, item_id)

    monkeypatch.setattr(realtime_upstreams.MockRealtime, "commit", silent)
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    await ws.audio(tone(0.2))
    await ws.send({"type": "input_audio_buffer.commit"})
    events = await ws.until("conversation.item.input_audio_transcription.completed")
    assert [e["backend"] for e in events if e["type"] == "meritorder.transcription.backend"] == ["mock-openai", "mock-b"]
    assert calls == ["mock-openai", "mock-b"]
    await ws.close()
    assert "no transcript for 0.1 seconds" in {r["backend"]: r for r in await ledger(gateway)}["mock-openai"]["error"]


async def test_a_send_that_fails_moves_the_session(gateway, monkeypatch):
    async def broken(self, item_id, pcm):
        if self.backend.name == "mock-openai":
            raise UpstreamError(502, "mock-openai: the connection dropped")
        self.heard[item_id] = self.heard.get(item_id, 0) + len(pcm)

    monkeypatch.setattr(realtime_upstreams.MockRealtime, "audio", broken)
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    await ws.audio(tone(0.3))
    await ws.send({"type": "input_audio_buffer.commit"})
    done = (await ws.until("conversation.item.input_audio_transcription.completed"))[-1]
    assert done["transcript"] == "[live-b] heard 0.3 seconds"
    await ws.close()


async def test_nothing_reachable_is_said_once_and_retried(gateway, monkeypatch):
    async def down(self):
        raise UpstreamError(503, f"{self.backend.name}: unavailable")

    monkeypatch.setattr(realtime_upstreams.MockRealtime, "open", down)
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    e = (await ws.until("error"))[-1]["error"]
    assert e["code"] == "backend_unavailable" and e["type"] == "server_error"
    await ws.close()


async def test_a_budget_spent_mid_session_ends_it(gateway, monkeypatch):
    from meritorder.proxy import GatewayError

    gateway.cfg.realtime.ledger_seconds = 0.05
    ws = await connect(gateway).open()
    await ws.recv()

    async def spent(*a, **kw):
        raise GatewayError(429, "team 'default' reached its monthly budget", "rate_limit_error")

    monkeypatch.setattr(gateway, "admit", spent)
    events = []
    with pytest.raises(EOFError):
        while True:
            events.append(await ws.recv())
    assert events[-1]["error"]["code"] == "budget_exceeded"
    await ws.close()


async def test_a_model_the_team_cant_use(gateway):
    gateway.cfg.team("default").allowed_models = ["big"]
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    e = (await ws.until("error"))[-1]["error"]
    assert e["code"] == "permission_error"
    await ws.configure()  # the tier: none of the live models is the team's
    assert (await ws.until("error"))[-1]["error"]["code"] == "model_not_found"
    await ws.close()


async def test_clear_after_audio_went_upstream(gateway):
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure(model="live")
    await ws.until("meritorder.transcription.backend")
    await ws.audio(tone(0.3))
    await asyncio.sleep(0.05)  # sent upstream by now
    await ws.send({"type": "input_audio_buffer.clear"})
    await ws.until("input_audio_buffer.cleared")
    await ws.audio(tone(0.1))
    await ws.send({"type": "input_audio_buffer.commit"})
    done = [e for e in await ws.until("conversation.item.input_audio_transcription.completed") if e["type"].endswith(".completed")]
    assert [d["transcript"] for d in done] == ["[live-1] heard 0.1 seconds"]  # the cleared turn's text was dropped
    await ws.close()
    assert sum(r["units"] for r in await ledger(gateway)) == pytest.approx(0.4)  # though its audio was paid for


async def test_a_session_opened_as_the_gateway_stops(gateway, monkeypatch):
    from meritorder import responses_ws

    monkeypatch.setitem(responses_ws._stop, "stopping", True)
    ws = await connect(gateway).open()
    events = []
    with pytest.raises(EOFError):
        while True:
            events.append(await ws.recv())
    assert ws.closed["code"] == 1012 and "meritorder.transcription.stopping" in kinds(events)
    await ws.close()


# --------------------------------------------------------------- HIPAA: the team's data policy holds for the whole session

async def test_a_hipaa_team_reaches_only_covered_backends(gateway):
    """The clinic team's sessions go only to hipaa: true backends: at the start (mock-b is cheaper, and isn't covered), and
    a model with no covered route is refused with the data policy named."""
    ws = await connect(gateway, key=CLINIC_KEY).open()
    await ws.recv()
    await ws.configure(model="covered")
    assert (await ws.until("meritorder.transcription.backend"))[-1]["backend"] == "mock-c"
    await ws.audio(tone(0.3))
    await ws.send({"type": "input_audio_buffer.commit"})
    assert (await ws.until("conversation.item.input_audio_transcription.completed"))[-1]["transcript"].startswith("[covered-c]")
    await ws.send({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {"transcription": {"model": "live"}}}}})
    e = (await ws.until("error"))[-1]["error"]
    assert "data_policy" in e["message"] and "hipaa" in e["message"].lower()
    await ws.close()


async def test_a_hipaa_session_fails_over_only_to_covered_backends(gateway, monkeypatch):
    """mock-c drops; mock-b serves the same model but isn't covered, so the session waits for a covered backend instead,
    and the provider's words are withheld from the ledger."""
    monkeypatch.setattr(realtime_upstreams.MockRealtime, "commit", failing_after(gateway, "mock-c", 0))
    opened = []
    original = realtime_upstreams.MockRealtime.open

    async def open_(self):
        opened.append(self.backend.name)
        await original(self)

    monkeypatch.setattr(realtime_upstreams.MockRealtime, "open", open_)
    ws = await connect(gateway, key=CLINIC_KEY).open()
    await ws.recv()
    await ws.configure(model="covered")
    await ws.until("meritorder.transcription.backend")
    await ws.audio(tone(0.3))
    await ws.send({"type": "input_audio_buffer.commit"})
    await asyncio.sleep(1.2)  # it fails each time, and the session waits longer each time before trying again
    await ws.close()
    assert opened[0] == "mock-c" and len(opened) >= 2 and set(opened) == {"mock-c"}  # never mock-b, though it's up and cheaper
    assert len(opened) <= 4  # no spinning: half a second, then a second, ...
    rows = await ledger(gateway)
    assert {r["backend"] for r in rows} == {"mock-c"} and all(r["error"] == datapolicy.WITHHELD for r in rows)


async def test_a_header_cant_loosen_the_teams_policy_and_can_tighten_another(gateway):
    ws = await connect(gateway, key=CLINIC_KEY, **{"x-meritorder-hipaa": "optional", "x-meritorder-allowed-providers": "mock"}).open()
    await ws.recv()
    await ws.configure(model="covered")
    assert (await ws.until("meritorder.transcription.backend"))[-1]["backend"] == "mock-c"
    await ws.close()
    ws = await connect(gateway, **{"x-meritorder-hipaa": "required"}).open()  # another team, asking for HIPAA itself
    await ws.recv()
    await ws.configure(model="covered")
    assert (await ws.until("meritorder.transcription.backend"))[-1]["backend"] == "mock-c"
    await ws.close()


async def test_a_hipaa_streamed_upload_is_held_to_the_policy(gateway, client):
    r = await client.post("/v1/audio/transcriptions", headers={"authorization": f"Bearer {CLINIC_KEY}"},
                          files={"file": ("a.wav", wav(1.0), "audio/wav")}, data={"model": "live", "stream": "true"})
    assert r.status_code == 403 and "data_policy" in r.text


def wav(seconds: float) -> bytes:
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\0\0" * int(8000 * seconds))
    return buf.getvalue()


# --------------------------------------------------------------- where a session fails over to

async def fail_both(monkeypatch):
    """mock-openai drops after its first commit, and mock-b can't be reached: live's routes are gone."""
    monkeypatch.setattr(realtime_upstreams.MockRealtime, "commit", failing_after(None, "mock-openai", 0))
    original = realtime_upstreams.MockRealtime.open

    async def open_(self):
        if self.backend.name == "mock-b":
            raise UpstreamError(503, "mock-b: unavailable")
        await original(self)

    monkeypatch.setattr(realtime_upstreams.MockRealtime, "open", open_)


async def test_failover_across_the_tier(gateway, monkeypatch):
    await fail_both(monkeypatch)
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure()  # the tier
    assert (await ws.until("meritorder.transcription.backend"))[-1]["model"] == "live"
    await ws.audio(tone(0.3))
    await ws.send({"type": "input_audio_buffer.commit"})
    moved = (await ws.until("meritorder.transcription.backend"))[-1]
    assert moved["model"] != "live" and moved["reason"] == "failover"
    await ws.close()


@pytest.mark.parametrize("where", ["gateway", "team"])
async def test_failover_within_the_model(gateway, monkeypatch, where):
    if where == "gateway":
        gateway.cfg.realtime.failover = "same_model"
    else:
        gateway.cfg.team("default").realtime_failover = "same_model"
    await fail_both(monkeypatch)
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.configure()
    assert (await ws.until("meritorder.transcription.backend"))[-1]["model"] == "live"
    await ws.audio(tone(0.3))
    await ws.send({"type": "input_audio_buffer.commit"})
    e = (await ws.until("error"))[-1]["error"]
    assert e["code"] == "backend_unavailable"  # live's own routes are down: no other model is tried
    await ws.close()


# --------------------------------------------------------------- long turns, and the rate limits

async def test_a_long_turn_is_split_at_its_quietest_point(gateway):
    gateway.cfg.realtime.max_turn_seconds = 2.0
    ws = await connect(gateway).open()
    await ws.recv()
    await ws.send({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
        "transcription": {"model": "live"}, "turn_detection": {"type": "server_vad"}}}}})
    await ws.until("session.updated")
    # 1.5 s of speech, 100 ms quieter (still speech), then speech on: the turn reaches 2 s with no pause.
    await ws.audio(tone(1.5) + tone(0.1, amplitude=3000) + tone(1.0) + silence(0.6))
    events = await ws.until("conversation.item.input_audio_transcription.completed")
    events += await ws.until("conversation.item.input_audio_transcription.completed")
    stopped = [e for e in events if e["type"] == "input_audio_buffer.speech_stopped"]
    started = [e for e in events if e["type"] == "input_audio_buffer.speech_started"]
    assert 1500 <= stopped[0]["audio_end_ms"] <= 1600 and started[1]["audio_start_ms"] == stopped[0]["audio_end_ms"]
    done = [e for e in events if e["type"].endswith(".completed")]
    assert done[0]["transcript"] == f"[live-1] heard {stopped[0]['audio_end_ms'] / 1000:.1f} seconds"
    await ws.close()
    assert sum(r["units"] for r in await ledger(gateway)) == pytest.approx(3.1, abs=0.05)  # every byte once (the last 0.1 s of quiet ends no turn)


async def test_periodic_checks_dont_count_against_rate_limits(gateway):
    gateway.cfg.team("default").rate_limits.user_rpm = 1
    gateway.cfg.realtime.ledger_seconds = 0.02
    ws = await connect(gateway).open()
    await ws.recv()
    await asyncio.sleep(0.3)  # a dozen checks: none counts
    await ws.configure(model="live")
    await ws.audio(tone(0.2))
    await ws.send({"type": "input_audio_buffer.commit"})
    events = await ws.until("conversation.item.input_audio_transcription.completed")
    assert not [e for e in events if e["type"] == "error"]
    await ws.close()
    late = await connect(gateway).open()  # a second session start in the same minute does count
    assert late.denied["status"] == 429


def test_transcribe_medical_is_off_unless_turned_on():
    from meritorder.config import default_config_path

    shipped = {b.name: b for b in load_config(default_config_path()).backends}
    assert shipped["aws-transcribe-medical"].enabled is False and shipped["aws-transcribe-medical"].hipaa is None
