"""/v1/audio/speech: OpenAI's speech API through the gateway, on OpenAI-shaped servers, Mistral and Gemini (speech.py,
media.py, decision 86)."""

import base64
import copy
import json

import httpx
import pytest
import yaml
from conftest import TEST_CONFIG, TEST_KEY, auth, last_row

from meritorder import speech
from meritorder.app import build_gateway, create_app
from meritorder.config import build_config, load_config
from meritorder.state import MemoryState
from meritorder.store import MemoryStore
from meritorder.transcription import duration


@pytest.fixture
def cfg(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"]["mock-mistral"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0, "base_url": "https://api.mistral.ai/v1"}
    raw["models"]["voice"] = {"kind": "speech", "defaults": {"voice": "voice_1"},
                              "routes": [{"backend": "mock-mistral", "model": "voice-tts", "price": {"per_character": 0.000013}}]}
    raw["backends"]["off"] = {"kind": "api", "format": "openai", "base_url": "https://off.example/v1",
                              "auth": {"type": "api_key", "value_env": "MO_UNSET_KEY_FOR_TESTS"}}
    raw["models"]["cheap-but-off"] = {"kind": "speech", "routes": [{"backend": "off", "model": "x", "price": {"per_character": 0.000001}}]}
    raw["models"]["server-voice"] = {"kind": "speech", "routes": [{"backend": "mock-openai", "model": "kokoro", "price": {"per_second": 0.0002}}]}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


# --------------------------------------------------------------- pieces

def test_wav_and_its_length():
    audio = speech.wav(b"\0\0" * 24000 * 3)
    assert audio[:4] == b"RIFF" and duration(audio) == pytest.approx(3)
    assert speech.seconds_of(b"\0\0" * 48000, "pcm") == pytest.approx(2)


def test_requests_for_each_provider():
    body = {"input": "Hello there", "voice": "alloy", "response_format": "wav", "_default_voice": "en_paul_neutral"}
    # OpenAI's voice name isn't Mistral's: the model's default voice
    assert speech.mistral_request(body, "v") == {"model": "v", "input": "Hello there", "response_format": "wav", "voice_id": "en_paul_neutral"}
    with pytest.raises(speech.MediaError, match="needs a voice"):
        speech.mistral_request({"input": "Hello there"}, "v")
    assert speech.mistral_request({**body, "voice": "voice_3150"}, "v")["voice_id"] == "voice_3150"
    with pytest.raises(speech.MediaError, match="Mistral"):
        speech.mistral_request({**body, "response_format": "aac"}, "v")
    g = speech.gemini_request({**body, "voice": "Kore", "instructions": "Say it cheerfully"})
    assert g["contents"][0]["parts"][0]["text"] == "Say it cheerfully\n\nHello there"
    assert g["generationConfig"] == {"responseModalities": ["AUDIO"], "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Kore"}}}}
    with pytest.raises(speech.MediaError, match="wav or pcm"):
        speech.gemini_request({**body, "response_format": "mp3"})
    with pytest.raises(speech.MediaError, match="instructions"):
        speech.gemini_request({**body, "speed": 1.5})


def test_speech_tier_is_the_cheapest(cfg):
    # 1,000 characters: $0.013 at Voxtral's price, about a minute spoken ($0.012) on the server priced by the second; a
    # cheaper model whose backend is off (no key) isn't one.
    assert cfg.tier_model("speech").name == "server-voice"


# --------------------------------------------------------------- the endpoint

async def test_mistral_voice(client, gateway):
    r = await client.post("/v1/audio/speech", headers=auth(), json={"model": "voice", "input": "Hello there", "voice": "alloy"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "audio/mpeg" and r.content[:4] == b"RIFF"  # the mock makes WAV whatever is asked
    assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx(11 * 0.000013)
    row = await last_row(gateway)
    assert row["client_format"] == "speech" and row["units"] == 11 and row["upstream_model"] == "voice-tts"


async def test_openai_shaped_server_priced_by_the_second(client, gateway):
    r = await client.post("/v1/audio/speech", headers=auth(), json={"model": "server-voice", "input": "x" * 40, "response_format": "wav"})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/wav"
    assert (await last_row(gateway))["actual_cost"] == pytest.approx(2.0 * 0.0002)  # 40 characters, 2 seconds of audio


async def test_errors_and_limits(client, gateway):
    assert (await client.post("/v1/audio/speech", json={"model": "voice", "input": "hi"})).status_code == 401
    r = await client.post("/v1/audio/speech", headers=auth(), json={"model": "voice"})
    assert r.status_code == 400 and "'input' is required" in r.text
    r = await client.post("/v1/audio/speech", headers=auth(), json={"model": "voice", "input": "hi", "stream_format": "sse"})
    assert r.status_code == 400 and "sse" in r.text
    r = await client.post("/v1/audio/speech", headers=auth(), json={"model": "voice", "input": "hi", "pitch": 2})
    assert r.status_code == 400 and "unknown field" in r.text
    r = await client.post("/v1/audio/speech", headers=auth(), json={"model": "voice", "input": "hi", "response_format": "aac"})
    assert r.status_code == 400 and "response_format=aac isn't offered by Mistral's speech API" in r.text and "Models that can: server-voice" in r.text
    gateway.cfg.safeguards.max_request_usd = 0.01
    r = await client.post("/v1/audio/speech", headers=auth(), json={"model": "voice", "input": "x" * 1000})  # $0.013
    assert r.status_code == 400 and "per-request limit" in r.text


async def test_secrets_are_not_spoken(client, gateway):
    gateway.cfg.team("default").screening.secrets = "redact"
    key = "sk-ant-api03-" + "Z" * 93 + "AA"
    r = await client.post("/v1/audio/speech", headers=auth(), json={"model": "voice", "input": f"the key is {key}"})
    assert r.status_code == 200, r.text
    row = await last_row(gateway)
    assert row["tags"].get("screen_redacted") and row["units"] < len(key)  # the key went as a short marker


async def test_response_cache(client, gateway):
    gateway.cfg.team("default").response_cache.enabled = True
    first = await client.post("/v1/audio/speech", headers=auth(), json={"model": "voice", "input": "Welcome back"})
    await gateway.drain()
    again = await client.post("/v1/audio/speech", headers=auth(), json={"model": "voice", "input": "Welcome back"})
    assert again.headers["x-meritorder-backend"] == "response-cache" and again.content == first.content


# --------------------------------------------------------------- Gemini, through its own API

async def test_gemini_tts(monkeypatch):
    monkeypatch.setenv("MO_TEST_KEY", "k")
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"] = {"g": {"kind": "api", "format": "openai", "api": "gemini", "base_url": "https://gemini.example/v1beta",
                             "auth": {"type": "api_key", "header": "x-goog-api-key", "value_env": "MO_TEST_KEY"}}}
    raw["models"] = {"gtts": {"kind": "speech", "routes": [{"backend": "g", "model": "gemini-tts-x", "price": {"input": 0.5, "output": 9, "audio_output": 9}}]},
                     "chat": {"quality": {"coding": 3, "general": 3}, "routes": [{"backend": "g", "model": "c", "price": {"input": 1, "output": 1}}]}}
    raw["baseline_model"] = "chat"
    gw = build_gateway(build_config(raw, quiet=True), store=MemoryStore(), state=MemoryState())
    seen = []
    pcm = b"\1\0" * 24000

    def up(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "audio/L16;codec=pcm;rate=24000",
                                                                                               "data": base64.b64encode(pcm).decode()}}]}}],
                                         "usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 25}})

    gw.backends["g"].client = httpx.AsyncClient(transport=httpx.MockTransport(up))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw)), base_url="http://test") as client:
        r = await client.post("/v1/audio/speech", headers={"authorization": f"Bearer {TEST_KEY}"},
                              json={"model": "gtts", "input": "Good morning", "voice": "Puck", "instructions": "Warmly"})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "audio/wav" and duration(r.content) == pytest.approx(1)
        assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx((8 * 0.5 + 25 * 9) / 1e6)
        sent = json.loads(seen[0].content)
        assert seen[0].url.path.endswith("/models/gemini-tts-x:generateContent")
        assert sent["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Puck"
        r = await client.post("/v1/audio/speech", headers={"authorization": f"Bearer {TEST_KEY}"},
                              json={"model": "gtts", "input": "Good morning", "response_format": "pcm"})
        assert r.headers["content-type"] == "audio/pcm" and r.content == pcm
        # A provider's own option, as it is: merged into what Gemini gets.
        r = await client.post("/v1/audio/speech", headers={"authorization": f"Bearer {TEST_KEY}"},
                              json={"model": "gtts", "input": "Hi", "provider_options": {"safetySettings": [{"category": "x"}]}})
        assert r.status_code == 200 and json.loads(seen[-1].content)["safetySettings"] == [{"category": "x"}]
