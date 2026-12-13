"""The live transcription adapters (realtime_upstreams.py) against fake providers on localhost, each speaking its
protocol as documented: OpenAI's Realtime API in transcription mode, vLLM's /v1/realtime, Amazon Transcribe Medical's
event stream WebSocket, and Deepgram's /v1/listen. Then a whole session (realtime.py) that starts on a self-hosted vLLM,
loses it mid-turn, and goes on at OpenAI with the turn replayed and each billed for its own seconds."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from conftest import TEST_CONFIG, ledger
from test_realtime import Socket, silence, tone
from websockets.asyncio.server import serve

from meritorder import realtime
from meritorder import realtime_upstreams as ru
from meritorder.app import build_gateway
from meritorder.backends import build_backends
from meritorder.config import load_config
from meritorder.realtime_upstreams import (
    Delta,
    Done,
    Segment,
    Settings,
    UpstreamError,
    eventstream_message,
    eventstream_parse,
)
from meritorder.state import MemoryState
from meritorder.store import MemoryStore


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(realtime, "TICK", 0.02)
    for cls in (ru.Timed, ru.TranscribeMedical, ru.Deepgram):
        monkeypatch.setattr(cls, "SETTLE", 0.5)  # short, but long enough for a loaded CI runner
    monkeypatch.setattr(ru.Timed, "TICK", 0.02)
    monkeypatch.setenv("FAKE_KEY", "test-key")
    from meritorder import responses_ws

    monkeypatch.setitem(responses_ws._stop, "stopping", False)


async def server(handler):
    srv = await serve(handler, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1]


def config(tmp_path, backends: dict, models: dict):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"].update(backends)
    raw["models"].update(models)
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


def backend(tmp_path, name: str, spec: dict):
    cfg = config(tmp_path, {name: spec}, {})
    return build_backends(cfg)[name]


class Collect:
    def __init__(self):
        self.events: list = []
        self.changed = asyncio.Event()

    async def __call__(self, event):
        self.events.append(event)
        self.changed.set()

    async def until(self, kind, n: int = 1, timeout: float = 5):
        async def wait():
            while sum(isinstance(e, kind) for e in self.events) < n:
                self.changed.clear()
                await self.changed.wait()
        await asyncio.wait_for(wait(), timeout)
        return [e for e in self.events if isinstance(e, kind)]


# --------------------------------------------------------------- fakes

def fake_openai(seen: dict):
    """OpenAI's Realtime API, transcription mode (GA): session.created, session.update -> session.updated, and for each
    commit: committed (its own item id), deltas, completed with token usage."""
    async def handler(ws):
        seen["path"], seen["auth"] = ws.request.path, ws.request.headers.get("authorization")
        await ws.send(json.dumps({"type": "session.created", "event_id": "e0", "session": {"type": "transcription"}}))
        heard, n = 0, 0
        async for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "session.update":
                seen["session"] = msg["session"]
                await ws.send(json.dumps({"type": "session.updated", "session": msg["session"]}))
            elif msg["type"] == "input_audio_buffer.append":
                heard += len(base64.b64decode(msg["audio"]))
            elif msg["type"] == "input_audio_buffer.commit":
                n += 1
                up = f"item_up{n}"
                if heard == 0:
                    await ws.send(json.dumps({"type": "error", "error": {"code": "input_audio_buffer_commit_empty", "message": "empty"}}))
                    continue
                await ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": up, "previous_item_id": None}))
                text = f"openai heard {heard / 48000:.1f}s"
                for w in text.split(" "):
                    await ws.send(json.dumps({"type": "conversation.item.input_audio_transcription.delta", "item_id": up, "delta": w + " "}))
                await ws.send(json.dumps({"type": "conversation.item.input_audio_transcription.completed", "item_id": up, "content_index": 0,
                                          "transcript": text, "usage": {"type": "tokens", "input_tokens": 100, "output_tokens": 5}}))
                heard = 0
    return handler


def fake_vllm(seen: dict, drop_after_appends: int | None = None):
    """vLLM's /v1/realtime as vllm/entrypoints/speech_to_text/realtime/connection.py has it: session.created, then a commit
    starts a generation over the audio appended until a commit with final: true; transcription.delta as audio arrives,
    transcription.done at the end."""
    async def handler(ws):
        seen.setdefault("connections", 0)
        seen["connections"] += 1
        await ws.send(json.dumps({"type": "session.created", "id": "sess-1", "created": 0}))
        generating, heard, appends = False, 0, 0
        async for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "session.update":
                seen["update"] = msg
            elif msg["type"] == "input_audio_buffer.append":
                appends += 1
                if drop_after_appends is not None and appends > drop_after_appends:
                    await ws.close(1011, "preempted")
                    return
                data = base64.b64decode(msg["audio"])
                heard += len(data)
                seen["bytes"] = seen.get("bytes", 0) + len(data)
                if generating:
                    await ws.send(json.dumps({"type": "transcription.delta", "delta": "w"}))
            elif msg["type"] == "input_audio_buffer.commit":
                if msg.get("final"):
                    await ws.send(json.dumps({"type": "transcription.done", "text": f"vllm heard {heard / 32000:.1f}s",
                                              "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}}))
                    generating, heard = False, 0
                else:
                    generating = True
    return handler


# --------------------------------------------------------------- OpenAI

async def test_openai_adapter(tmp_path):
    seen: dict = {}
    srv, port = await server(fake_openai(seen))
    async with srv:
        b = backend(tmp_path, "oai", {"format": "openai", "base_url": f"http://127.0.0.1:{port}/v1", "realtime": "openai",
                                      "auth": {"type": "api_key", "value_env": "FAKE_KEY"}})
        got = Collect()
        up = ru.make(b, "gpt-transcribe", Settings(language="en", prompt="dental visit", keywords=["molar"]), got)
        await up.open()
        assert seen["path"] == "/v1/realtime?intent=transcription" and seen["auth"] == "Bearer test-key"
        tr = seen["session"]["audio"]["input"]["transcription"]
        assert seen["session"]["type"] == "transcription" and seen["session"]["audio"]["input"]["turn_detection"] is None
        assert tr == {"model": "gpt-transcribe", "language": "en", "prompt": "dental visit", "keywords": ["molar"]}
        runner = asyncio.create_task(up.run())
        await up.audio("item_a", tone(1.0))
        await up.commit("item_a")
        await up.commit("item_empty")  # nothing sent since: the provider says the buffer is empty
        await up.audio("item_b", tone(0.5))
        await up.commit("item_b")
        done = await got.until(Done, 3)
        assert [(d.item_id, d.text) for d in done] == [("item_a", "openai heard 1.0s"), ("item_empty", ""), ("item_b", "openai heard 0.5s")]
        assert done[0].usage["type"] == "tokens"
        assert "".join(e.text for e in got.events if isinstance(e, Delta) and e.item_id == "item_a").strip() == "openai heard 1.0s"
        await up.close()
        await asyncio.wait_for(runner, 2)  # our close: a normal end


async def test_openai_refuses_the_settings(tmp_path):
    async def handler(ws):
        await ws.send(json.dumps({"type": "session.created"}))
        await ws.recv()
        await ws.send(json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": "Invalid model"}}))
        await ws.wait_closed()

    srv, port = await server(handler)
    async with srv:
        b = backend(tmp_path, "oai", {"format": "openai", "base_url": f"http://127.0.0.1:{port}/v1", "realtime": "openai"})
        up = ru.make(b, "nope", Settings(), Collect())
        with pytest.raises(UpstreamError) as e:
            await up.open()
        assert e.value.status == 400 and "Invalid model" in e.value.message and not e.value.retryable
        await up.close()


# --------------------------------------------------------------- vLLM

async def test_vllm_adapter(tmp_path):
    seen: dict = {}
    srv, port = await server(fake_vllm(seen))
    async with srv:
        b = backend(tmp_path, "gpu", {"kind": "self_hosted", "format": "openai", "base_url": f"http://127.0.0.1:{port}/v1"})
        assert ru.dialect(b) == "vllm"
        got = Collect()
        up = ru.make(b, "mistralai/Voxtral-Mini-4B-Realtime-2602", Settings(language="en"), got)
        await up.open()
        runner = asyncio.create_task(up.run())
        await up.audio("item_a", tone(1.0))
        await up.commit("item_a")
        await up.audio("item_b", tone(0.5))  # held until item_a's done: vLLM empties its queue after each
        await up.commit("item_b")
        done = await got.until(Done, 2)
        assert [(d.item_id, d.text) for d in done] == [("item_a", "vllm heard 1.0s"), ("item_b", "vllm heard 0.5s")]
        assert done[0].usage == {"type": "tokens", "input_tokens": 10, "output_tokens": 3}
        assert seen["update"] == {"type": "session.update", "model": "mistralai/Voxtral-Mini-4B-Realtime-2602", "language": "en"}
        assert seen["bytes"] == 48000  # 1.5 s at 16 kHz: resampled from 24 kHz
        assert any(isinstance(e, Delta) and e.item_id == "item_b" for e in got.events)
        await up.commit("item_c")  # nothing of it was sent: done at once, empty
        assert (await got.until(Done, 3))[-1].text == ""
        await up.close()
        await asyncio.wait_for(runner, 2)


async def test_vllm_drop_is_a_failure(tmp_path):
    srv, port = await server(fake_vllm({}, drop_after_appends=1))
    async with srv:
        b = backend(tmp_path, "gpu", {"kind": "self_hosted", "format": "openai", "base_url": f"http://127.0.0.1:{port}/v1"})
        up = ru.make(b, "voxtral", Settings(), Collect())
        await up.open()
        runner = asyncio.create_task(up.run())
        await up.audio("item_a", tone(0.1))
        await up.audio("item_a", tone(0.1))
        with pytest.raises(UpstreamError) as e:
            await asyncio.wait_for(runner, 2)
        assert e.value.status in (502, 503)


# --------------------------------------------------------------- Amazon Transcribe Medical

def test_eventstream_round_trip():
    msg = eventstream_message({":message-type": "event", ":event-type": "AudioEvent", ":content-type": "application/octet-stream"}, b"\x01\x02")
    headers, payload = eventstream_parse(msg)
    assert headers == {":message-type": "event", ":event-type": "AudioEvent", ":content-type": "application/octet-stream"}
    assert payload == b"\x01\x02"
    with pytest.raises(ValueError):
        eventstream_parse(msg[:-1] + bytes([msg[-1] ^ 1]))


def test_presigned_url(monkeypatch, tmp_path):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testkeyid")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testsecret")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    b = backend(tmp_path, "tm", {"format": "openai", "realtime": "transcribe-medical",
                                 "base_url": "https://transcribestreaming.us-east-1.amazonaws.com:8443",
                                 "auth": {"type": "aws_sigv4", "service": "transcribe", "region": "us-east-1"}})
    assert ru.dialect(b) == "transcribe-medical"
    up = ru.make(b, "medical", Settings(diarization=True), Collect())
    url = up.url()
    assert url.startswith("wss://transcribestreaming.us-east-1.amazonaws.com:8443/medical-stream-transcription-websocket?")
    q = parse_qs(urlsplit(url).query)
    assert q["language-code"] == ["en-US"] and q["sample-rate"] == ["16000"] and q["specialty"] == ["PRIMARYCARE"]
    assert q["show-speaker-label"] == ["true"] and q["type"] == ["CONVERSATION"]
    signed = parse_qs(urlsplit(ru.presign_transcribe(url, b.auth)).query)
    assert signed["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"] and signed["X-Amz-Expires"] == ["300"]
    assert "/us-east-1/transcribe/aws4_request" in signed["X-Amz-Credential"][0] and signed["X-Amz-Signature"]
    assert signed["language-code"] == ["en-US"]


def transcribe_event(results: list[dict]) -> bytes:
    return eventstream_message({":message-type": "event", ":event-type": "TranscriptEvent", ":content-type": "application/json"},
                               json.dumps({"Transcript": {"Results": results}}).encode())


def fake_transcribe(seen: dict):
    """Transcribe Medical's WebSocket: AudioEvents in; for each second of audio, a partial result and then a final one,
    timed from the start of the stream, with speakers."""
    async def handler(ws):
        seen["query"] = parse_qs(urlsplit(ws.request.path).query)
        heard = 0.0
        async for raw in ws:
            headers, payload = eventstream_parse(raw)
            assert headers[":event-type"] == "AudioEvent"
            if not payload:
                break
            before, heard = heard, heard + len(payload) / 32000
            if int(heard * 2) != int(before * 2):  # every half second of audio: a result for that half second
                start = int(heard * 2) / 2 - 0.5
                await ws.send(transcribe_event([{"ResultId": "r", "StartTime": start, "EndTime": start + 0.5, "IsPartial": True,
                                                 "Alternatives": [{"Transcript": "part", "Items": []}]}]))
                await ws.send(transcribe_event([{"ResultId": "r", "StartTime": start, "EndTime": start + 0.5, "IsPartial": False,
                                                 "Alternatives": [{"Transcript": f"words at {start:g}", "Items": [
                                                     {"StartTime": start, "EndTime": start + 0.2, "Content": "words", "Type": "pronunciation",
                                                      "Speaker": "0"},
                                                     {"StartTime": start + 0.2, "EndTime": start + 0.5, "Content": f"at {start:g}",
                                                      "Type": "pronunciation", "Speaker": "1"}]}]}]))
    return handler


async def test_transcribe_medical_adapter(tmp_path):
    seen: dict = {}
    srv, port = await server(fake_transcribe(seen))
    async with srv:
        b = backend(tmp_path, "tm", {"format": "openai", "base_url": f"http://127.0.0.1:{port}", "realtime": "transcribe-medical"})
        assert ru.live_only(b)
        got = Collect()
        up = ru.make(b, "medical", Settings(language="en", diarization=True, provider_options={"specialty": "CARDIOLOGY"}), got)
        await up.open()
        runner = asyncio.create_task(up.run())
        await up.audio("item_a", tone(1.0))
        await up.commit("item_a")
        await up.audio("item_b", tone(0.5))
        await up.commit("item_b")
        done = await got.until(Done, 2)
        assert [(d.item_id, d.text) for d in done] == [("item_a", "words at 0 words at 0.5"), ("item_b", "words at 1")]
        segs = [e for e in got.events if isinstance(e, Segment) and e.item_id == "item_b"]
        assert [(s.speaker, s.text) for s in segs] == [("0", "words"), ("1", "at 1")]
        assert segs[0].start == pytest.approx(0.0)  # times within the turn
        assert seen["query"]["specialty"] == ["CARDIOLOGY"] and seen["query"]["media-encoding"] == ["pcm"]
        await up.close()
        await asyncio.wait_for(runner, 2)


async def test_transcribe_exception_is_a_failure(tmp_path):
    async def handler(ws):
        await ws.recv()
        await ws.send(eventstream_message({":message-type": "exception", ":exception-type": "LimitExceededException",
                                           ":content-type": "application/json"}, b'{"Message": "too many streams"}'))
        await ws.wait_closed()

    srv, port = await server(handler)
    async with srv:
        b = backend(tmp_path, "tm", {"format": "openai", "base_url": f"http://127.0.0.1:{port}", "realtime": "transcribe-medical"})
        up = ru.make(b, "medical", Settings(), Collect())
        await up.open()
        runner = asyncio.create_task(up.run())
        await up.audio("item_a", tone(0.2))
        with pytest.raises(UpstreamError) as e:
            await asyncio.wait_for(runner, 2)
        assert e.value.status == 429 and "too many streams" in e.value.message
        await up.close()


# --------------------------------------------------------------- Deepgram

def fake_deepgram(seen: dict):
    async def handler(ws):
        seen["query"] = parse_qs(urlsplit(ws.request.path).query)
        seen["auth"] = ws.request.headers.get("authorization")
        heard, reported = 0.0, 0.0
        async for raw in ws:
            if isinstance(raw, bytes):
                heard += len(raw) / 32000
                continue
            msg = json.loads(raw)
            seen.setdefault("control", []).append(msg["type"])
            if msg["type"] == "Finalize":
                await ws.send(json.dumps({"type": "Results", "start": reported, "duration": heard - reported, "is_final": True,
                                          "from_finalize": True, "channel": {"alternatives": [{"transcript": f"to {heard:.1f}", "words": [
                                              {"word": "to", "start": reported, "end": heard, "speaker": 0, "punctuated_word": f"to {heard:.1f}"}]}]}}))
                reported = heard
            elif msg["type"] == "CloseStream":
                await ws.close()
                return
    return handler


async def test_deepgram_adapter(tmp_path):
    seen: dict = {}
    srv, port = await server(fake_deepgram(seen))
    async with srv:
        b = backend(tmp_path, "dg", {"format": "openai", "base_url": f"http://127.0.0.1:{port}/v1", "realtime": "deepgram",
                                     "auth": {"type": "api_key", "value_env": "FAKE_KEY", "prefix": "Token "}})
        got = Collect()
        up = ru.make(b, "nova-3-medical", Settings(language="en", diarization=True, keywords=["amoxicillin", "molar"]), got)
        await up.open()
        runner = asyncio.create_task(up.run())
        await up.audio("item_a", tone(1.0))
        await up.commit("item_a")
        await up.audio("item_b", tone(0.5))
        await up.commit("item_b")
        done = await got.until(Done, 2)
        assert [(d.item_id, d.text) for d in done] == [("item_a", "to 1.0"), ("item_b", "to 1.5")]
        assert seen["auth"] == "Token test-key"
        q = seen["query"]
        assert q["model"] == ["nova-3-medical"] and q["encoding"] == ["linear16"] and q["sample_rate"] == ["16000"]
        assert q["diarize"] == ["true"] and q["keyterm"] == ["amoxicillin", "molar"] and q["interim_results"] == ["false"]
        assert any(isinstance(e, Segment) and e.speaker == "speaker_0" for e in got.events)
        await up.close()
        await asyncio.wait_for(runner, 2)
        assert seen["control"][-1] == "CloseStream"


# --------------------------------------------------------------- pieces

def test_resampler_keeps_the_length():
    r = ru.Resampler(24000, 16000)
    out = b"".join(r(tone(0.1)) for _ in range(10))
    assert abs(len(out) - 32000) <= 4  # a second at 16 kHz, give or take a sample at the joins
    assert ru.Resampler(24000, 24000)(b"\x01\x00") == b"\x01\x00"
    assert ru.level(silence(0.02)) == 0.0 and ru.level(tone(0.02)) > 0.1


def test_dialects(tmp_path):
    cfg = config(tmp_path, {
        "oa": {"format": "openai", "base_url": "https://api.openai.com/v1", "auth": {"type": "api_key", "value_env": "FAKE_KEY"}},
        "az": {"format": "openai", "base_url": "https://x.openai.azure.com/openai/v1", "auth": {"type": "api_key", "value_env": "FAKE_KEY"}},
        "dg": {"format": "openai", "base_url": "https://api.deepgram.com/v1", "auth": {"type": "api_key", "value_env": "FAKE_KEY"}},
        "mi": {"format": "openai", "base_url": "https://api.mistral.ai/v1", "auth": {"type": "api_key", "value_env": "FAKE_KEY"}},
        "an": {"format": "anthropic", "base_url": "https://api.anthropic.com", "auth": {"type": "api_key", "value_env": "FAKE_KEY"}},
    }, {})
    bs = build_backends(cfg)
    assert {n: ru.dialect(bs[n]) for n in ("oa", "az", "dg", "mi", "an")} == {
        "oa": "openai", "az": "openai", "dg": "deepgram", "mi": "none", "an": "none"}
    from meritorder import transcription

    assert not transcription.serves(bs["dg"]) and transcription.serves(bs["oa"])  # Deepgram here is for live sessions only


# --------------------------------------------------------------- a whole session: GPU first, then the API

async def test_gpu_first_then_failover_to_the_api(tmp_path, monkeypatch):
    vllm_seen, oai_seen = {}, {}
    vsrv, vport = await server(fake_vllm(vllm_seen, drop_after_appends=0))
    osrv, oport = await server(fake_openai(oai_seen))
    async with vsrv, osrv:
        cfg = config(tmp_path, {
            "gpu": {"kind": "self_hosted", "format": "openai", "base_url": f"http://127.0.0.1:{vport}/v1", "max_concurrency": 4},
            "oai": {"format": "openai", "base_url": f"http://127.0.0.1:{oport}/v1", "realtime": "openai",
                    "auth": {"type": "api_key", "value_env": "FAKE_KEY"}},
        }, {
            "voxtral-realtime": {"kind": "transcription", "features": ["realtime", "language"],
                                 "routes": [{"backend": "gpu", "model": "mistralai/Voxtral-Mini-4B-Realtime-2602"}]},
            "gpt-transcribe": {"kind": "transcription", "features": ["realtime", "language", "prompt", "keywords"],
                               "routes": [{"backend": "oai", "model": "gpt-transcribe", "price": {"per_second": 0.000075}}]},
        })
        gw = build_gateway(cfg, store=MemoryStore(), state=MemoryState())
        from meritorder.app import create_app

        ws = await Socket(create_app(gateway=gw), {"authorization": "Bearer mo-test-key"}).open()
        await ws.recv()
        await ws.configure(language="en")  # the tier: every model that takes live sessions, the GPU with room first
        first = (await ws.until("meritorder.transcription.backend"))[-1]
        assert first["backend"] == "gpu" and first["model"] == "voxtral-realtime"
        await ws.audio(tone(1.0), chunk=12000)  # the "GPU" is taken back at its first append
        await ws.send({"type": "input_audio_buffer.commit"})
        events = await ws.until("conversation.item.input_audio_transcription.completed")
        moved = next(e for e in events if e["type"] == "meritorder.transcription.backend")
        assert moved["backend"] == "oai" and moved["reason"] == "failover"
        done = events[-1]
        committed = next(e for e in events if e["type"] == "input_audio_buffer.committed")
        assert done["item_id"] == committed["item_id"] and done["transcript"] == "openai heard 1.0s"  # replayed whole
        assert not [e for e in events if e["type"] == "meritorder.transcription.gap"]
        deltas = [e for e in events if e["type"].endswith(".delta")]
        assert all(d["item_id"] == done["item_id"] for d in deltas)
        await ws.close()
        rows = await ledger(gw)
        by = {r["backend"]: r for r in rows}
        assert set(by) == {"gpu", "oai"}
        assert by["oai"]["units"] == pytest.approx(1.0) and by["oai"]["actual_cost"] == pytest.approx(1.0 * 0.000075)
        assert by["oai"]["input_tokens"] == 100 and by["gpu"]["actual_cost"] == 0
        assert 0 < by["gpu"]["units"] <= 1.0 and by["gpu"]["error"]
        assert gw.inflight.count("gpu") == 0 and gw.inflight.count("oai") == 0
        await gw.drain()


async def test_a_full_gpu_overflows_to_the_api(tmp_path):
    vsrv, vport = await server(fake_vllm({}))
    osrv, oport = await server(fake_openai({}))
    async with vsrv, osrv:
        cfg = config(tmp_path, {
            "gpu": {"kind": "self_hosted", "format": "openai", "base_url": f"http://127.0.0.1:{vport}/v1", "max_concurrency": 1},
            "oai": {"format": "openai", "base_url": f"http://127.0.0.1:{oport}/v1", "realtime": "openai",
                    "auth": {"type": "api_key", "value_env": "FAKE_KEY"}},
        }, {
            "live": {"kind": "transcription", "features": ["realtime"],
                     "routes": [{"backend": "gpu", "model": "voxtral"},
                                {"backend": "oai", "model": "gpt-transcribe", "price": {"per_second": 0.000075}}]},
        })
        gw = build_gateway(cfg, store=MemoryStore(), state=MemoryState())
        from meritorder.app import create_app

        app = create_app(gateway=gw)
        one = await Socket(app, {"authorization": "Bearer mo-test-key"}).open()
        await one.recv()
        await one.configure(model="live")
        assert (await one.until("meritorder.transcription.backend"))[-1]["backend"] == "gpu"
        two = await Socket(app, {"authorization": "Bearer mo-test-key"}).open()
        await two.recv()
        await two.configure(model="live")
        assert (await two.until("meritorder.transcription.backend"))[-1]["backend"] == "oai"  # the GPU's one slot is taken
        await one.close()
        await two.close()
        await gw.drain()


async def test_a_session_returns_to_the_gpu_when_it_has_room(tmp_path):
    vsrv, vport = await server(fake_vllm({}))
    osrv, oport = await server(fake_openai({}))
    async with vsrv, osrv:
        cfg = config(tmp_path, {
            "gpu": {"kind": "self_hosted", "format": "openai", "base_url": f"http://127.0.0.1:{vport}/v1", "max_concurrency": 1},
            "oai": {"format": "openai", "base_url": f"http://127.0.0.1:{oport}/v1", "realtime": "openai",
                    "auth": {"type": "api_key", "value_env": "FAKE_KEY"}},
        }, {
            "live": {"kind": "transcription", "features": ["realtime"],
                     "routes": [{"backend": "gpu", "model": "voxtral"},
                                {"backend": "oai", "model": "gpt-transcribe", "price": {"per_second": 0.000075}}]},
        })
        cfg.realtime.return_after_seconds = 0.0
        gw = build_gateway(cfg, store=MemoryStore(), state=MemoryState())
        from meritorder.app import create_app

        app = create_app(gateway=gw)
        one = await Socket(app, {"authorization": "Bearer mo-test-key"}).open()
        await one.recv()
        await one.configure(model="live")
        await one.until("meritorder.transcription.backend")
        two = await Socket(app, {"authorization": "Bearer mo-test-key"}).open()
        await two.recv()
        await two.configure(model="live")
        assert (await two.until("meritorder.transcription.backend"))[-1]["backend"] == "oai"
        await two.audio(tone(0.3))
        await two.send({"type": "input_audio_buffer.commit"})
        events = await two.until("conversation.item.input_audio_transcription.completed")
        assert not [e for e in events if e["type"] == "meritorder.transcription.backend"]  # the GPU is still full
        await one.close()  # the GPU has room now
        await two.audio(tone(0.3))
        await two.send({"type": "input_audio_buffer.commit"})
        events = await two.until("conversation.item.input_audio_transcription.completed")
        events += await two.until("meritorder.transcription.backend")
        back = events[-1]
        assert back["backend"] == "gpu" and back["reason"] == "returned"
        await two.audio(tone(0.3))
        await two.send({"type": "input_audio_buffer.commit"})
        assert (await two.until("conversation.item.input_audio_transcription.completed"))[-1]["transcript"].startswith("vllm heard")
        await two.close()
        await gw.drain()


# --------------------------------------------------------------- failures and edges, per protocol

async def test_connections_that_fail(tmp_path):
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    async def refuse(connection, request):
        return Response(429, "Too Many Requests", Headers(), b"busy")

    srv = await serve(lambda ws: None, "127.0.0.1", 0, process_request=refuse)
    port = srv.sockets[0].getsockname()[1]
    async with srv:
        b = backend(tmp_path, "oai", {"format": "openai", "base_url": f"http://127.0.0.1:{port}/v1", "realtime": "openai"})
        with pytest.raises(UpstreamError) as e:
            await ru.make(b, "m", Settings(), Collect()).open()
        assert e.value.status == 429 and e.value.retryable
    b = backend(tmp_path, "oai", {"format": "openai", "base_url": f"http://127.0.0.1:{port}/v1", "realtime": "openai"})
    with pytest.raises(UpstreamError) as e:  # nothing listens there now
        await ru.make(b, "m", Settings(), Collect()).open()
    assert e.value.status == 502 and "couldn't connect" in e.value.message


async def test_openai_mid_session(tmp_path):
    """A turn the provider couldn't transcribe, its own time limit (a normal end), and an error (a failure)."""
    script = []

    async def handler(ws):
        await ws.send(json.dumps({"type": "session.created"}))
        msg = json.loads(await ws.recv())
        script.append(msg["session"]["audio"]["input"]["transcription"])
        await ws.send(json.dumps({"type": "session.updated"}))
        async for raw in ws:
            msg = json.loads(raw)
            if msg["type"] != "input_audio_buffer.commit":
                continue
            await ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "up1"}))
            await ws.send(json.dumps({"type": "conversation.item.input_audio_transcription.failed", "item_id": "up1",
                                      "error": {"code": "audio_unintelligible", "message": "couldn't hear it"}}))
            await ws.send(json.dumps({"type": "error", "error": {"code": script[-1].get("end", "session_expired"), "message": "over"}}))

    srv, port = await server(handler)
    async with srv:
        b = backend(tmp_path, "oai", {"format": "openai", "base_url": f"http://127.0.0.1:{port}/v1", "realtime": "openai"})
        got = Collect()
        up = ru.make(b, "gpt-live-transcribe", Settings(language="en"), got)
        await up.open()
        assert script[0] == {"model": "gpt-live-transcribe", "languages": ["en"]}  # it takes a list, and only that
        runner = asyncio.create_task(up.run())
        await up.audio("item_a", tone(0.1))
        await up.commit("item_a")
        failed = await got.until(ru.Failed)
        assert failed[0].message == "couldn't hear it" and failed[0].code == "audio_unintelligible"
        await asyncio.wait_for(runner, 2)  # session_expired: ended, not failed
        await up.close()

        up = ru.make(b, "gpt-transcribe", Settings(provider_options={"end": "server_error"}), Collect())
        await up.open()
        runner = asyncio.create_task(up.run())
        await up.audio("item_a", tone(0.1))
        await up.commit("item_a")
        with pytest.raises(UpstreamError) as e:
            await asyncio.wait_for(runner, 2)
        assert "over" in e.value.message
        await up.close()


async def test_vllm_edges(tmp_path):
    async def wrong(ws):
        await ws.send(json.dumps({"type": "hello"}))
        await ws.wait_closed()

    srv, port = await server(wrong)
    async with srv:
        b = backend(tmp_path, "gpu", {"kind": "self_hosted", "format": "openai", "base_url": f"http://127.0.0.1:{port}/v1"})
        up = ru.make(b, "voxtral", Settings(), Collect())
        with pytest.raises(UpstreamError) as e:
            await up.open()
        assert "expected session.created" in e.value.message
        await up.close()

    seen: dict = {}

    async def failing(ws):
        await ws.send(json.dumps({"type": "session.created"}))
        seen["update"] = json.loads(await ws.recv())
        await ws.recv()
        await ws.send(json.dumps({"type": "error", "error": "Invalid audio data", "code": "invalid_audio"}))
        await ws.wait_closed()

    srv, port = await server(failing)
    async with srv:
        b = backend(tmp_path, "gpu", {"kind": "self_hosted", "format": "openai", "base_url": f"http://127.0.0.1:{port}/v1"})
        up = ru.make(b, "voxtral", Settings(prompt="names: Ann", provider_options={"temperature": 0}), Collect())
        await up.open()
        runner = asyncio.create_task(up.run())
        await up.audio("item_a", tone(0.1))
        with pytest.raises(UpstreamError) as e:
            await asyncio.wait_for(runner, 2)
        assert "Invalid audio data" in e.value.message
        assert seen["update"] == {"type": "session.update", "model": "voxtral", "prompt": "names: Ann", "temperature": 0}
        await up.close()


async def test_vllm_holds_turns_behind_the_one_finishing(tmp_path):
    """Two turns committed while the first is still being transcribed: the second's audio and commit wait, in order."""
    seen: dict = {}
    srv, port = await server(fake_vllm(seen))
    async with srv:
        b = backend(tmp_path, "gpu", {"kind": "self_hosted", "format": "openai", "base_url": f"http://127.0.0.1:{port}/v1"})
        got = Collect()
        up = ru.make(b, "voxtral", Settings(), got)
        await up.open()
        await up.audio("a", tone(0.2))
        await up.commit("a")
        await up.audio("b", tone(0.2))
        await up.commit("b")
        await up.audio("c", tone(0.2))
        await up.commit("c")
        runner = asyncio.create_task(up.run())
        done = await got.until(Done, 3)
        assert [d.item_id for d in done] == ["a", "b", "c"] and all(d.text == "vllm heard 0.2s" for d in done)
        await up.close()
        await asyncio.wait_for(runner, 2)


async def test_deepgram_errors_and_keepalive(tmp_path, monkeypatch):
    seen: dict = {}

    async def handler(ws):
        async for raw in ws:
            if isinstance(raw, str):
                msg = json.loads(raw)
                seen.setdefault("control", []).append(msg["type"])
                if msg["type"] == "KeepAlive":
                    await ws.send(json.dumps({"type": "Metadata", "request_id": "r"}))
                    await ws.send(json.dumps({"type": "Error", "description": "bad keyterm"}))

    srv, port = await server(handler)
    async with srv:
        b = backend(tmp_path, "dg", {"format": "openai", "base_url": f"http://127.0.0.1:{port}/v1", "realtime": "deepgram"})
        up = ru.make(b, "nova-3", Settings(), Collect())
        await up.open()
        up.last_sent -= 10  # idle for a while: a KeepAlive goes
        with pytest.raises(UpstreamError) as e:
            await asyncio.wait_for(up.run(), 2)
        assert seen["control"] == ["KeepAlive"] and "bad keyterm" in e.value.message
        await up.close()


async def test_transcribe_keepalive_and_odd_messages(tmp_path):
    seen: dict = {"audio": 0}

    async def handler(ws):
        async for raw in ws:
            _, payload = eventstream_parse(raw)
            seen["audio"] += len(payload)
            await ws.send(eventstream_message({":message-type": "event", ":event-type": "Other"}, b"{}"))
            await ws.send(eventstream_message({":message-type": "exception", ":exception-type": "BadRequestException"}, b"not json"))

    srv, port = await server(handler)
    async with srv:
        b = backend(tmp_path, "tm", {"format": "openai", "base_url": f"http://127.0.0.1:{port}", "realtime": "transcribe-medical"})
        up = ru.make(b, "medical", Settings(), Collect())
        await up.open()
        up.last_sent -= 10
        with pytest.raises(UpstreamError) as e:
            await asyncio.wait_for(up.run(), 2)
        assert seen["audio"] == 3200 and e.value.status == 400 and not e.value.retryable  # 100 ms of 16 kHz silence kept it open
        await up.close()

    async def garbled(ws):
        await ws.recv()
        await ws.send(b"\x00" * 20)
        await ws.wait_closed()

    srv, port = await server(garbled)
    async with srv:
        b = backend(tmp_path, "tm", {"format": "openai", "base_url": f"http://127.0.0.1:{port}", "realtime": "transcribe-medical"})
        up = ru.make(b, "medical", Settings(), Collect())
        await up.open()
        await up.audio("a", tone(0.05))
        with pytest.raises(UpstreamError) as e:
            await asyncio.wait_for(up.run(), 2)
        assert "unreadable" in e.value.message
        await up.close()


def test_eventstream_and_runs_edges():
    with pytest.raises(ValueError, match="too short"):
        eventstream_parse(b"\x00" * 4)
    msg = bytearray(eventstream_message({":event-type": "x"}, b"p"))
    msg[9] ^= 1
    with pytest.raises(ValueError, match="bad prelude"):
        eventstream_parse(bytes(msg))
    assert ru._runs([(0, 1, "0", "Hello", False), (1, 1.1, "0", ",", True), (1.1, 2, "1", "hi", False)]) == [
        (0, 1.1, "0", "Hello,"), (1.1, 2, "1", "hi")]
    assert ru._json("nope") == {} and ru._json(None) == {} and ru._json("[1]") == {}
