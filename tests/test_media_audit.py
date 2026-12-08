"""The media endpoints and OCR, where an audit found them wrong: provider_options replacing what the gateway sets,
requests that cost nothing on the ledger, replies cut short or thrown away, and worst cases that weren't (media.py,
speech.py, transcription.py, images.py, rerank.py, ocr.py, ocr_providers.py, chat_images.py; decisions 86 and 88)."""

import base64
import copy
import json
import struct
import time

import httpx
import pytest
import yaml
from conftest import TEST_CONFIG, TEST_KEY, auth, last_row
from test_ocr import data_uri, pdf
from test_transcription import wav

from meritorder import chat_images, images, media, ocr, rerank, speech, transcription
from meritorder import ocr_providers as op
from meritorder.app import build_gateway, create_app
from meritorder.backends import BackendError
from meritorder.backends.mock import MockBackend
from meritorder.config import build_config, load_config
from meritorder.state import MemoryState
from meritorder.store import MemoryStore

H = {"authorization": f"Bearer {TEST_KEY}"}
PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 32).decode()


@pytest.fixture
def cfg(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"]["mock-mistral"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0, "base_url": "https://api.mistral.ai/v1"}
    raw["backends"]["mock-voyage"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0, "base_url": "https://api.voyageai.com/v1"}
    m = raw["models"]
    m["server-voice"] = {"kind": "speech", "routes": [{"backend": "mock-openai", "model": "kokoro", "price": {"per_second": 0.0002}}]}
    m["tok-voice"] = {"kind": "speech", "routes": [{"backend": "mock-openai", "model": "tts-tok", "price": {"input": 0.6, "output": 12, "audio_output": 12}}]}
    m["voice"] = {"kind": "speech", "defaults": {"voice": "voice_1"},
                  "routes": [{"backend": "mock-mistral", "model": "voice-tts", "price": {"per_character": 0.000013}}]}
    m["whisper"] = {"kind": "transcription", "routes": [{"backend": "mock-openai", "model": "whisper-1", "price": {"per_second": 0.0001}}]}
    m["pic"] = {"kind": "image", "routes": [{"backend": "mock-openai", "model": "pic-1", "price": {"input": 5, "output": 10, "image_input": 10, "image_output": 30}}]}
    m["reader"] = {"kind": "ocr", "routes": [{"backend": "mock-openai", "model": "reader-4", "price": {"per_page": 0.004, "per_annotated_page": 0.02}}]}
    m["rr"] = {"kind": "rerank", "routes": [{"backend": "mock-openai", "model": "rr-1", "price": {"input": 0.05, "output": 0}}]}
    m["rr-voyage"] = {"kind": "rerank", "routes": [{"backend": "mock-voyage", "model": "rr-v", "price": {"input": 0.05, "output": 0}}]}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


@pytest.fixture
def sent(monkeypatch):
    """What the mock providers were sent: (path, body)."""
    seen = []
    orig_pm, orig_ocr = MockBackend.post_media, MockBackend.ocr

    async def pm(self, path, body=None, files=None):
        seen.append((path, dict(body or {})))
        return await orig_pm(self, path, body, files)

    async def oc(self, body):
        seen.append(("ocr", dict(body)))
        return await orig_ocr(self, body)

    monkeypatch.setattr(MockBackend, "post_media", pm)
    monkeypatch.setattr(MockBackend, "ocr", oc)
    return seen


def one_backend(monkeypatch, backend: dict, models: dict, up) -> "tuple":
    """A gateway with one real (HTTP) backend answered by ``up``, and a client for it."""
    monkeypatch.setenv("MO_TEST_KEY", "k")
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"] = {"b": {"kind": "api", "auth": {"type": "api_key", "value_env": "MO_TEST_KEY"}, **backend}}
    raw["models"] = {**models, "chat": {"quality": {"coding": 3, "general": 3}, "routes": [{"backend": "b", "model": "c", "price": {"input": 1, "output": 1}}]}}
    raw["baseline_model"] = "chat"
    gw = build_gateway(build_config(raw, quiet=True), store=MemoryStore(), state=MemoryState())
    gw.backends["b"].client = httpx.AsyncClient(transport=httpx.MockTransport(up))
    return gw, httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw)), base_url="http://test")


# --------------------------------------------------------------- provider_options never replace what the gateway sets

def test_provider_options_checked_and_merged_under_the_gateways_fields():
    reserved = media.reserved_fields({"model", "input", "provider_options"}, voice_id="voice", stream="")
    assert media.check_provider_options({"seed": 7}, reserved) == {"seed": 7}
    with pytest.raises(media.MediaError, match="can't set 'model'.*the request's own 'model'"):
        media.check_provider_options({"model": "dear"}, reserved)
    with pytest.raises(media.MediaError, match="can't set 'voice_id'.*the request's own 'voice'"):
        media.check_provider_options({"voice_id": "x"}, reserved)
    with pytest.raises(media.MediaError, match="can't set 'stream': the gateway sets it itself"):
        media.check_provider_options({"stream": True}, reserved)
    with pytest.raises(media.MediaError, match=r"can't set 'input\[\]'"):  # a list field's bracketed name is the same field
        media.check_provider_options({"input[]": "x"}, reserved)
    with pytest.raises(media.MediaError, match="generationConfig.candidateCount.*'n'"):
        media.check_provider_options({"generationConfig": {"candidateCount": 4}}, {})
    # Defence in depth: whatever gets past the check goes under the gateway's own fields, never over them.
    assert media.with_options({"model": "dear", "seed": 7}, {"model": "kokoro", "input": "hi"}) == {"model": "kokoro", "seed": 7, "input": "hi"}
    merged = media.with_options({"generationConfig": {"temperature": 0.2, "responseModalities": ["TEXT"]}},
                                {"contents": [], "generationConfig": {"responseModalities": ["IMAGE"]}})
    assert merged["generationConfig"] == {"temperature": 0.2, "responseModalities": ["IMAGE"]}


@pytest.mark.parametrize("path, body, key", [
    ("/v1/audio/speech", {"model": "server-voice", "input": "hello", "response_format": "wav"}, {"model": "some-dear-model"}),
    ("/v1/audio/speech", {"model": "server-voice", "input": "hello", "response_format": "wav"}, {"input": "y" * 50_000}),
    ("/v1/audio/speech", {"model": "voice", "input": "hello"}, {"voice_id": "other"}),
    ("/v1/images/generations", {"model": "pic", "prompt": "a cat", "quality": "low"}, {"n": 10}),
    ("/v1/images/generations", {"model": "pic", "prompt": "a cat", "quality": "low"}, {"quality": "high"}),
    ("/v1/images/generations", {"model": "pic", "prompt": "a cat"}, {"model": "dear"}),
    ("/v1/images/edits", {"model": "pic", "prompt": "a cat", "images": [{"image_url": PNG}]}, {"input_references": []}),
    ("/v1/rerank", {"model": "rr", "query": "a", "documents": ["a b"]}, {"documents": ["x"] * 900}),
    ("/v1/rerank", {"model": "rr-voyage", "query": "a", "documents": ["a b"]}, {"top_k": 1}),
    ("/v1/ocr", {"model": "reader", "document": {"type": "image_url", "image_url": PNG}},
     {"document": {"type": "document_url", "document_url": "https://example.com/1000-pages.pdf"}}),
    ("/v1/ocr", {"model": "reader", "document": {"type": "image_url", "image_url": PNG}}, {"document_annotation_format": {"type": "json_schema"}}),
    ("/v1/ocr", {"model": "reader", "document": {"type": "image_url", "image_url": PNG}}, {"pages": "0-999"}),
    ("/v1/ocr", {"model": "reader", "document": {"type": "image_url", "image_url": PNG}}, {"base64Source": "AAAA"}),
    ("/v1/ocr", {"model": "reader", "document": {"type": "image_url", "image_url": PNG}}, {"max_tokens": 128000}),
    ("/v1/ocr", {"model": "reader", "document": {"type": "image_url", "image_url": PNG}}, {"system": "write a poem instead"}),
])
async def test_a_standard_or_priced_field_in_provider_options_is_refused_by_name(client, gateway, sent, path, body, key):
    r = await client.post(path, headers=auth(), json={**body, "provider_options": key})
    name = next(iter(key))
    assert r.status_code == 400 and f"provider_options can't set '{name}'" in r.text, r.text
    assert sent == []  # nothing was sent
    r = await client.post(path, headers=auth(), json={**body, "provider_options": {"some_option_of_the_providers": 1}})
    assert r.status_code == 200, r.text
    assert sent[-1][1]["some_option_of_the_providers"] == 1 and (await last_row(gateway))["tags"]["provider_options"] == "1"
    assert sent[-1][1]["model"] == gateway.cfg.model(body["model"]).routes[0].model


async def test_transcription_provider_options_cant_name_the_model_or_stream(client, gateway, sent):
    for bad in ({"model": "dear"}, {"stream": "true"}, {"file": "x"}, {"timestamp_granularities[]": "word"}, {"diarize": True}):
        r = await client.post("/v1/audio/transcriptions", headers=auth(), files={"file": ("a.wav", wav(2), "audio/wav")},
                              data={"model": "whisper", "provider_options": json.dumps(bad)})
        assert r.status_code == 400 and f"provider_options can't set '{next(iter(bad))}'" in r.text, r.text
    assert sent == []
    r = await client.post("/v1/audio/transcriptions", headers=auth(), files={"file": ("a.wav", wav(2), "audio/wav")},
                          data={"model": "whisper", "provider_options": json.dumps({"vad_filter": True})})
    assert r.status_code == 200 and sent[-1][1]["model"] == "whisper-1" and sent[-1][1]["vad_filter"] is True


async def test_chat_image_config_provider_options_are_checked_too(client, sent):
    r = await client.post("/v1/chat/completions", headers=auth(), json={
        "model": "pic", "messages": [{"role": "user", "content": "a cat"}], "image_config": {"provider_options": {"n": 10}}})
    assert r.status_code == 400 and "provider_options can't set 'n'" in r.text and sent == []


def test_document_intelligence_options_cant_replace_the_document_or_add_query_parameters():
    body = {"document": {"type": "document_url", "document_url": data_uri(pdf(2))}, "pages": [0],
            "provider_options": {"locale": "en-US&pages=1-2000&api-version=1", "features": ["ocrHighResolution", "formulas"],
                                 "base64Source": "AAAA", "stringIndexType": "utf16CodeUnit"}}
    path, req = op.di_request(body, "prebuilt-read", layout=False)
    query = path.split("?", 1)[1].split("&")
    assert "pages=1" in query and "locale=en-US%26pages%3D1-2000%26api-version%3D1" in query and "features=ocrHighResolution,formulas" in query
    assert sum(q.startswith("pages=") for q in query) == 1 and sum(q.startswith("api-version=") for q in query) == 1
    assert req["base64Source"] != "AAAA" and req["stringIndexType"] == "utf16CodeUnit"  # the gateway's document, the provider's option


# --------------------------------------------------------------- nothing is free: estimates where the provider reports nothing

async def test_audio_whose_length_cant_be_read_is_charged_by_its_size(client, gateway):
    webm = b"\x1a\x45\xdf\xa3" + b"\x00" * 2_000_000  # a WebM (EBML) file: tinytag reads no length
    assert transcription.duration(webm) is None
    r = await client.post("/v1/audio/transcriptions", headers=auth(), files={"file": ("a.webm", webm, "audio/webm")},
                          data={"model": "whisper", "response_format": "text"})  # a text reply reports no length either
    assert r.status_code == 200, r.text
    row = await last_row(gateway)
    seconds = len(webm) / transcription.MIN_BYTES_PER_SECOND  # the bound the per-request limit used
    assert row["actual_cost"] == pytest.approx(seconds * 0.0001, abs=1e-6) and row["units"] == pytest.approx(seconds)
    assert row["tags"]["usage"] == "estimated" and float(r.headers["x-meritorder-audio-seconds"]) == pytest.approx(seconds, abs=0.1)
    # A file whose length is read, or reported by the provider, isn't an estimate.
    r = await client.post("/v1/audio/transcriptions", headers=auth(), files={"file": ("a.wav", wav(10), "audio/wav")},
                          data={"model": "whisper", "response_format": "text"})
    row = await last_row(gateway)
    assert row["actual_cost"] == pytest.approx(0.001) and "usage" not in row["tags"]


async def test_token_priced_speech_with_no_tokens_reported_is_estimated(client, gateway):
    r = await client.post("/v1/audio/speech", headers=auth(), json={"model": "tok-voice", "input": "x" * 400, "response_format": "wav"})
    assert r.status_code == 200, r.text
    row = await last_row(gateway)
    # The mock's audio is a twentieth of a second a character: 20 seconds, 25 audio tokens a second; the text at 3 characters a token.
    assert row["output_tokens"] == 500 and row["input_tokens"] == 134
    assert row["actual_cost"] == pytest.approx((134 * 0.6 + 500 * 12) / 1e6, abs=1e-6) and row["tags"]["usage"] == "estimated"
    assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx((134 * 0.6 + 500 * 12) / 1e6)
    # And it's under what the per-request limit took it to cost at most.
    gateway.cfg.safeguards.max_request_usd = row["actual_cost"]
    r = await client.post("/v1/audio/speech", headers=auth(), json={"model": "tok-voice", "input": "x" * 400, "response_format": "wav"})
    assert r.status_code == 400 and "per-request limit" in r.text


# --------------------------------------------------------------- Gemini images: what was made is returned and charged

def gemini_image_gateway(monkeypatch, decline):
    calls = []
    usage = {"promptTokenCount": 10, "candidatesTokenCount": 1120, "thoughtsTokenCount": 1000}

    def up(request):
        calls.append(1)
        if decline(len(calls)) == "error":
            return httpx.Response(500, json={"error": {"message": "boom"}})
        if decline(len(calls)):  # declined: no image, and its thinking is still charged
            return httpx.Response(200, json={"candidates": [{"finishReason": "IMAGE_SAFETY", "content": {"parts": []}}],
                                             "usageMetadata": {"promptTokenCount": 10, "thoughtsTokenCount": 1000}})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": "iVBORw0K"}}]}}],
                                         "usageMetadata": usage})

    gw, client = one_backend(monkeypatch, {"format": "openai", "api": "gemini", "base_url": "https://gemini.example/v1beta",
                                           "auth": {"type": "api_key", "header": "x-goog-api-key", "value_env": "MO_TEST_KEY"}},
                             {"banana": {"kind": "image", "routes": [{"backend": "b", "model": "nano", "price": {"input": 1.5, "output": 7.5, "image_output": 30}}]}},
                             up)
    return gw, client, calls


async def test_gemini_returns_and_charges_the_images_that_were_made(monkeypatch):
    gw, client, calls = gemini_image_gateway(monkeypatch, lambda i: "error" if i == 2 else i == 4)
    gw.cfg.team("default").response_cache.enabled = True
    async with client:
        r = await client.post("/v1/images/generations", headers=H, json={"model": "banana", "prompt": "a lighthouse", "n": 4})
        assert r.status_code == 200, r.text
        assert len(r.json()["data"]) == 2 and len(calls) == 4
        assert (r.headers["x-meritorder-images"], r.headers["x-meritorder-images-declined"], r.headers["x-meritorder-images-failed"]) == ("2", "1", "1")
        made, declined = (10 * 1.5 + 1120 * 30 + 1000 * 7.5) / 1e6, (10 * 1.5 + 1000 * 7.5) / 1e6
        row = await last_row(gw)
        assert row["actual_cost"] == pytest.approx(2 * made + declined) and row["units"] == 2 and row["status"] == 200
        assert gw.backends["b"].healthy(time.time(), "nano")
        # Fewer images than asked for isn't an answer to keep: the same request is made again, not served from the cache.
        await client.post("/v1/images/generations", headers=H, json={"model": "banana", "prompt": "a lighthouse", "n": 4})
        assert len(calls) == 8


async def test_gemini_declining_every_image_is_a_400_on_the_ledger_not_a_backend_failure(monkeypatch):
    gw, client, calls = gemini_image_gateway(monkeypatch, lambda i: True)
    async with client:
        for _ in range(4):  # as many as would trip the backend's breaker, were a decline a failure
            r = await client.post("/v1/images/generations", headers=H, json={"model": "banana", "prompt": "something it won't draw", "n": 2})
            assert r.status_code == 400 and "content policy (IMAGE_SAFETY)" in r.json()["error"]["message"], r.text
        assert len(calls) == 8  # each request's two, once: not made again on another attempt
        row = await last_row(gw)
        cost = 2 * (10 * 1.5 + 1000 * 7.5) / 1e6  # what the provider charged for trying
        assert row["status"] == 400 and row["actual_cost"] == pytest.approx(cost) and float(r.headers["x-meritorder-cost-usd"]) == pytest.approx(cost)
        assert gw.backends["b"].healthy(time.time(), "nano") and gw.backends["b"].skipped(time.time(), "nano") is None
        # A chat request for an image gets the same answer, in its own format.
        r = await client.post("/v1/messages", headers=H, json={"model": "banana", "max_tokens": 100, "messages": [{"role": "user", "content": "x"}]})
        assert r.status_code == 400 and r.json()["type"] == "error" and "content policy" in r.json()["error"]["message"]


def test_gemini_takes_no_response_format_url():
    with pytest.raises(images.MediaError, match="response_format=url isn't something this model's provider"):
        images.gemini_request({"prompt": "x", "response_format": "url"}, edit=False)
    assert images.gemini_request({"prompt": "x", "response_format": "b64_json"}, edit=False)["contents"]


# --------------------------------------------------------------- a chat model as OCR: its own output limit, and a cut-off reply

def vision_gateway(monkeypatch, seen: list, stop: str, model: dict | None = None):
    def up(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "m", "type": "message", "role": "assistant", "model": "x", "stop_reason": stop,
                                         "content": [{"type": "text", "text": "<!-- page 1 -->\nfirst\n<!-- page 2 -->\nsecond, cut off mid-sent"}],
                                         "usage": {"input_tokens": 300_000, "output_tokens": 64_000}})

    return one_backend(monkeypatch, {"format": "anthropic", "base_url": "https://api.anthropic.example"},
                       {"eyes": {"kind": "ocr", **(model or {}), "routes": [{"backend": "b", "model": "claude-cheap", "price": {"input": 1, "output": 5}}]}}, up)


async def test_vision_ocr_asks_for_the_models_own_output_limit(monkeypatch):
    seen: list = []
    gw, client = vision_gateway(monkeypatch, seen, "end_turn", {"max_output_tokens": 64_000})
    doc = {"type": "document_url", "document_url": data_uri(pdf(100))}
    async with client:
        r = await client.post("/v1/ocr", headers=H, json={"model": "eyes", "document": doc, "provider_options": {"temperature": 0}})
        assert r.status_code == 200, r.text
        assert seen[-1]["max_tokens"] == 64_000 and seen[-1]["temperature"] == 0 and seen[-1]["model"] == "claude-cheap"
        gw.cfg.model("eyes").max_output_tokens = None  # not known: Anthropic's API needs a limit, the configuration's default
        await client.post("/v1/ocr", headers=H, json={"model": "eyes", "document": doc})
        assert seen[-1]["max_tokens"] == gw.cfg.default_max_tokens
    # OpenAI's format: the model's limit when it's known, under the backend's name for it; else none, the provider's own.
    body = {"document": doc}
    assert "max_tokens" not in op.vision_request(body, "openai", "p", "m")
    assert op.vision_request(body, "openai", "p", "m", 128_000, "max_completion_tokens")["max_completion_tokens"] == 128_000


async def test_vision_ocr_cut_off_at_the_output_limit_is_an_error_naming_the_page(monkeypatch):
    seen: list = []
    gw, client = vision_gateway(monkeypatch, seen, "max_tokens", {"max_output_tokens": 64_000})
    async with client:
        r = await client.post("/v1/ocr", headers=H, json={"model": "eyes", "document": {"type": "document_url", "document_url": data_uri(pdf(100))}})
        assert r.status_code == 400, r.text
        msg = r.json()["error"]["message"]
        assert "reached the most it can write in one reply (64,000 tokens) on page 2 of 100" in msg and "Send it in parts" in msg
        row = await last_row(gw)
        cost = (300_000 * 1 + 64_000 * 5) / 1e6  # the provider charged for it
        assert row["status"] == 400 and row["actual_cost"] == pytest.approx(cost) and len(seen) == 1
        assert gw.backends["b"].healthy(time.time(), "claude-cheap")
    assert op._reply_text({"choices": [{"finish_reason": "length", "message": {"content": "x"}}]}, "openai")[3] is True
    assert op._reply_text({"choices": [{"finish_reason": "stop", "message": {"content": "x"}}]}, "openai")[3] is False


# --------------------------------------------------------------- the form OpenAI's SDK sends

async def test_chunking_strategy_as_the_sdk_sends_it_and_long_speaker_references(client, gateway, sent):
    # OpenAI's SDK writes an object field as a part per key: chunking_strategy[type], chunking_strategy[silence_duration_ms].
    r = await client.post("/v1/audio/transcriptions", headers=auth(), files={"file": ("a.wav", wav(2), "audio/wav")},
                          data={"model": "whisper", "chunking_strategy[type]": "server_vad", "chunking_strategy[silence_duration_ms]": "500",
                                "chunking_strategy[threshold]": "0.5"})
    assert r.status_code == 400 and "chunking_strategy isn't offered by an OpenAI-style transcription API" in r.text  # read, and checked like the JSON form: Whisper has none
    gateway.cfg.model("whisper").features = ["chunking", "known_speakers"]
    r = await client.post("/v1/audio/transcriptions", headers=auth(), files={"file": ("a.wav", wav(2), "audio/wav")},
                          data={"model": "whisper", "chunking_strategy[type]": "server_vad", "chunking_strategy[silence_duration_ms]": "500",
                                "chunking_strategy[threshold]": "0.5"})
    assert r.status_code == 200, r.text
    assert sent[-1][1]["chunking_strategy"] == {"type": "server_vad", "silence_duration_ms": 500, "threshold": 0.5}
    # A speaker's reference clip is a data URI of a few seconds of audio: over the megabyte another field may be.
    ref = "data:audio/wav;base64," + "A" * (2 * 1024 * 1024)
    r = await client.post("/v1/audio/transcriptions", headers=auth(), files={"file": ("a.wav", wav(2), "audio/wav")},
                          data={"model": "whisper", "known_speaker_names[]": "amy", "known_speaker_references[]": ref})
    assert r.status_code == 200, r.text
    assert sent[-1][1]["known_speaker_references[]"] == [ref]
    r = await client.post("/v1/audio/transcriptions", headers=auth(), files={"file": ("a.wav", wav(2), "audio/wav")},
                          data={"model": "whisper", "prompt": "p" * (transcription.MAX_FIELD_BYTES + 1)})
    assert r.status_code == 400 and "'prompt' is too long" in r.text
    r = await client.post("/v1/audio/transcriptions", headers=auth(), files={"file": ("a.wav", wav(2), "audio/wav")},
                          data={"model": "whisper", "chunking_strategy": "[1]"})
    assert r.status_code == 400 and "JSON object" in r.text


# --------------------------------------------------------------- worst cases that bound

def tiff(pages: int, big: bool = False) -> bytes:
    """A TIFF of ``pages`` empty image directories, chained as a reader walks them."""
    if big:
        out = b"II" + struct.pack("<HHHQ", 43, 8, 0, 16)
        for i in range(pages):
            out += struct.pack("<Q", 0) + struct.pack("<Q", len(out) + 16 if i + 1 < pages else 0)
        return out
    out = b"II*\x00" + struct.pack("<I", 8)
    for i in range(pages):
        out += struct.pack("<H", 0) + struct.pack("<I", len(out) + 6 if i + 1 < pages else 0)
    return out


def test_pages_are_counted_by_what_the_file_is_not_what_its_called():
    as_image = {"document": {"type": "image_url", "image_url": data_uri(pdf(500))}}
    assert ocr.pages_to_read(as_image) == 500  # a PDF sent as an image is still 500 pages
    assert ocr.pages_to_read({"document": {"type": "image_url", "image_url": data_uri(pdf(500), "image/png")}}) == 500
    assert ocr.pages_to_read({"document": {"type": "document_url", "document_url": data_uri(b"\n\n" + pdf(3), "image/jpeg")}}) == 3
    assert ocr.tiff_pages(tiff(7)) == 7 and ocr.tiff_pages(tiff(4, big=True)) == 4 and ocr.tiff_pages(b"II*\x00\xff\xff\xff\x7f") is None
    assert ocr.pages_to_read({"document": {"type": "image_url", "image_url": data_uri(tiff(40), "image/tiff")}}) == 40
    loop = b"II*\x00" + struct.pack("<I", 8) + struct.pack("<H", 0) + struct.pack("<I", 8)  # a page list that points at itself
    assert ocr.tiff_pages(loop) is None and ocr.pages_to_read({"document": {"type": "image_url", "image_url": data_uri(loop, "image/tiff")}}) is None
    assert ocr.pages_to_read({"document": {"type": "image_url", "image_url": data_uri(b"PK\x03\x04word/", "image/png")}}) is None  # an Office file
    assert ocr.pages_to_read({"document": {"type": "image_url", "image_url": PNG}}) == 1


def test_pdf_pages_with_escaped_names_are_counted():
    tricky = b"%PDF-1.4\n1 0 obj<</Type /Page>>endobj\n" + b"".join(b"%d 0 obj<</Type /P#61ge>>endobj\n" % i for i in range(2, 301))
    tricky += b"".join(b"%d 0 obj<</T#79pe/#50age>>endobj\n" % i for i in range(301, 501))
    assert ocr.pdf_pages(tricky) == 500
    assert ocr.pdf_pages(b"%PDF-1.4\n1 0 obj<</Type /P#61ges /Count 1>>endobj\n2 0 obj<</Type /Page>>endobj") == 1  # /Pages isn't a page


async def test_a_pdf_called_an_image_meets_the_per_request_limit(client, gateway):
    gateway.cfg.safeguards.max_request_usd = 1.0  # 500 pages at $0.004 is $2
    r = await client.post("/v1/ocr", headers=auth(), json={"model": "reader", "document": {"type": "image_url", "image_url": data_uri(pdf(500))}})
    assert r.status_code == 400 and "could cost $2.0000" in r.text


async def test_speech_bound_counts_instructions_and_what_takes_long_to_say(client, gateway, monkeypatch):
    assert speech.seconds_bound("Hello there.") == pytest.approx(1.2)
    assert speech.seconds_bound("1234567890") == pytest.approx(6.0)  # ten digits are ten words or more
    assert speech.seconds_bound("$%&") > speech.seconds_bound("abc") and speech.seconds_bound("你好") == pytest.approx(1.2)
    worst = {}
    real = media.run

    async def run(gw, principal, headers, job, t0, fmt="openai"):
        worst["usd"] = job.worst(gw.cfg.model(job.requested).routes[0])
        return await real(gw, principal, headers, job, t0, fmt)

    monkeypatch.setattr(media, "run", run)
    say = {"model": "tok-voice", "input": "7" * 100, "response_format": "wav"}
    await client.post("/v1/audio/speech", headers=auth(), json=say)
    digits = worst["usd"]
    assert digits == pytest.approx((100 / 3 * 0.6 + 100 * 0.6 * 30 * 12) / 1e6)
    await client.post("/v1/audio/speech", headers=auth(), json={**say, "instructions": "9" * 1000})
    assert worst["usd"] == pytest.approx(11 * digits)  # ten times the text again, in the bound
    await client.post("/v1/audio/speech", headers=auth(), json={"model": "server-voice", "input": "7" * 100, "response_format": "wav", "speed": 0.5})
    assert worst["usd"] == pytest.approx(100 * 0.6 / 0.5 * 0.0002)
    r = await client.post("/v1/audio/speech", headers=auth(), json={**say, "instructions": "x" * speech.MAX_CHARACTERS})
    assert r.status_code == 400 and "'input' and 'instructions' are 20,100 characters together" in r.text


def test_rerank_bound_counts_the_chunks_of_long_documents():
    assert rerank.searches_bound("q", ["short"] * 100) == 1 and rerank.searches_bound("q", ["short"] * 101) == 2
    long = "x" * 30_000  # 10,000 tokens at the worst: 21 chunks of the 499 tokens left beside the query
    assert rerank.searches_bound("q", [long] * 10) == 3
    assert rerank.searches_bound("q", [long] * 10, per_doc=400) == 1  # cut to 400 tokens before it's chunked
    assert rerank.searches_bound("q" * 3000, ["x" * 3000]) == 1  # a long query leaves a small chunk, never none


async def test_rerank_per_search_limit_sees_long_documents(client, gateway):
    gateway.cfg.model("rr").routes[0].price.per_query = 0.002
    gateway.cfg.safeguards.max_request_usd = 0.009  # the tokens are $0.005 at most; one search more is $0.007, three $0.011
    r = await client.post("/v1/rerank", headers=auth(), json={"model": "rr", "query": "q", "documents": ["x" * 30_000] * 10})
    assert r.status_code == 400 and "could cost $0.0110" in r.text


# --------------------------------------------------------------- tags, and options no longer dropped

async def test_provider_options_tag_survives_secret_scanning(client, gateway):
    gateway.cfg.team("default").screening.secrets = "redact"
    key = "ghp_" + "a1B2" * 9
    for path, body in (("/v1/audio/speech", {"model": "server-voice", "input": f"hello {key}", "response_format": "wav"}),
                       ("/v1/images/generations", {"model": "pic", "prompt": f"a cat {key}"}),
                       ("/v1/rerank", {"model": "rr", "query": "a", "documents": [f"a b {key}"]})):
        r = await client.post(path, headers=auth(), json={**body, "provider_options": {"x": 1}})
        assert r.status_code == 200, r.text
        tags = (await last_row(gateway))["tags"]
        assert tags.get("provider_options") == "1" and tags.get("screen_redacted"), (path, tags)


async def test_rerank_refuses_what_it_would_drop(client, sent):
    r = await client.post("/v1/rerank", headers=auth(), json={"model": "rr", "query": "a", "documents": [{"text": "a b"}], "rank_fields": ["title"]})
    assert r.status_code == 400 and "'rank_fields'" in r.text and "isn't supported" in r.text
    r = await client.post("/v1/rerank", headers=auth(), json={"model": "rr", "query": "a", "documents": [{"text": "a b", "title": "t"}]})
    assert r.status_code == 400 and "a document takes only 'text' (found 'title')" in r.text and sent == []
    r = await client.post("/v1/rerank", headers=auth(), json={"model": "rr-voyage", "query": "a", "documents": ["a b"],
                                                              "provider_options": {"truncation": False}})
    assert r.status_code == 200 and sent[-1][1]["truncation"] is False  # the provider's own option, and the caller's to set


def test_a_chat_message_with_more_images_than_an_edit_takes_is_refused_not_cut():
    content = [{"type": "text", "text": "merge these"}, *({"type": "image_url", "image_url": {"url": PNG}} for _ in range(17))]
    req, edit = chat_images.image_request({"messages": [{"role": "user", "content": content}]})
    assert edit and len(req["images"]) == 17
    with pytest.raises(images.MediaError, match="up to 16 images"):
        images.check(req, edit=True)


async def test_speech_cache_key_follows_the_models_default_voice(client, gateway, sent):
    gateway.cfg.team("default").response_cache.enabled = True
    say = {"model": "voice", "input": "Hello there"}
    await client.post("/v1/audio/speech", headers=auth(), json=say)
    await gateway.drain()
    r = await client.post("/v1/audio/speech", headers=auth(), json=say)
    assert r.headers["x-meritorder-backend"] == "response-cache"
    gateway.cfg.model("voice").defaults["voice"] = "voice_2"  # the admin changes the default voice
    r = await client.post("/v1/audio/speech", headers=auth(), json=say)
    assert r.headers["x-meritorder-backend"] == "mock-mistral" and sent[-1][1]["voice_id"] == "voice_2"


# --------------------------------------------------------------- health: a model's own cool-down on a backend

async def test_a_model_in_its_own_cool_down_isnt_sent_to(client, gateway, monkeypatch):
    b = gateway.backends["mock-openai"]
    calls = []

    async def post_media(path, *a, **kw):
        calls.append(path)
        raise BackendError(429, "rate limited", retryable=True, retry_after=120)

    monkeypatch.setattr(b, "post_media", post_media)
    upload = {"file": ("a.wav", wav(1), "audio/wav")}
    r = await client.post("/v1/audio/transcriptions", headers=auth(), files=upload, data={"model": "whisper"})
    assert r.status_code == 429 and len(calls) == 1
    out = b.skipped(time.time(), "whisper-1")
    assert out is not None and out.capacity and b.healthy(time.time())  # the model there, not the whole backend
    # Its only route is over capacity: tried as a last resort rather than refused, as embeddings are.
    r = await client.post("/v1/audio/transcriptions", headers=auth(), files=upload, data={"model": "whisper"})
    assert r.status_code == 429 and len(calls) == 2
    # With another route that's well, the one cooling down is skipped.
    gateway.cfg.model("whisper").routes.append(gateway.cfg.model("whisper").routes[0].model_copy(update={"backend": "mock-mistral", "model": "other"}))
    r = await client.post("/v1/audio/transcriptions", headers=auth(), files=upload, data={"model": "whisper"})
    assert r.status_code == 200 and r.headers["x-meritorder-backend"] == "mock-mistral" and len(calls) == 2
    # A backend that isn't available (its GPUs are stopped) isn't a route.
    gateway.backends["mock-mistral"].available = False
    r = await client.post("/v1/audio/transcriptions", headers=auth(), files=upload, data={"model": "whisper"})
    assert r.status_code == 429 and len(calls) == 3
