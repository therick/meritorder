"""/v1/images/generations and /v1/images/edits: OpenAI's images API through the gateway, on OpenAI-shaped providers,
OpenRouter and Gemini (images.py, media.py, decision 86)."""

import base64
import copy
import json

import httpx
import pytest
import yaml
from conftest import TEST_CONFIG, TEST_KEY, auth, last_row

from meritorder import images
from meritorder.app import build_gateway, create_app
from meritorder.catalog import openrouter_image_price
from meritorder.config import Price, build_config, load_config
from meritorder.state import MemoryState
from meritorder.store import MemoryStore

PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()


@pytest.fixture
def cfg(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"]["mock-openrouter"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0, "base_url": "https://openrouter.ai/api/v1",
                                          "billed_cost": "reported"}  # as a real OpenRouter backend is: its replies' costs are its bills
    raw["models"]["painter"] = {"kind": "image", "routes": [{"backend": "mock-openai", "model": "painter-2",
                                                             "price": {"input": 5, "image_input": 8, "image_output": 30}}]}
    raw["models"]["flux"] = {"kind": "image", "routes": [{"backend": "mock-openrouter", "model": "bfl/flux", "price": {"per_image": 0.036}}]}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


# --------------------------------------------------------------- pieces

def test_cost_reported_by_token_or_per_image():
    p = Price(input=5, image_input=8, image_output=30)
    usage = {"input_tokens": 520, "input_tokens_details": {"text_tokens": 20, "image_tokens": 500}, "output_tokens": 1056}
    assert images.cost_of(p, usage, 1)[0] == pytest.approx((20 * 5 + 500 * 8 + 1056 * 30) / 1e6)
    assert images.cost_of(Price(per_image=0.04), {"cost": 0.008}, 1)[0] == 0.008  # the provider's own figure wins
    assert images.cost_of(Price(per_image=0.04), None, 3)[0] == pytest.approx(0.12)


def test_worst_case():
    p = Price(input=5, image_output=30)
    assert images.worst_cost(p, {"prompt": "x", "quality": "low", "size": "1024x1024"}, "openai") == pytest.approx((300 * 30 + 5 / 3) / 1e6)
    high = images.worst_cost(p, {"prompt": "x", "quality": "high", "size": "2048x2048", "n": 2}, "openai")
    assert high == pytest.approx(2 * (4200 * 4 * 30 + 5 / 3) / 1e6)
    assert images.worst_cost(Price(per_image=0.14), {"prompt": "x", "n": 3}, "openrouter") == pytest.approx(0.42)


def test_gemini_size_and_request():
    assert images.gemini_size("1536x1024") == {"aspectRatio": "3:2", "imageSize": "2K"}
    assert images.gemini_size("1024x1024") == {"aspectRatio": "1:1", "imageSize": "1K"}
    assert images.gemini_size("3840x2160") == {"aspectRatio": "16:9", "imageSize": "4K"}
    req = images.gemini_request({"prompt": "make it blue", "images": [{"image_url": PNG}], "size": "1024x1024"}, True)
    assert req["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "image/png"
    assert req["generationConfig"] == {"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": "1:1", "imageSize": "1K"}}
    with pytest.raises(images.MediaError, match="in the request itself"):
        images.gemini_request({"prompt": "x", "images": [{"image_url": "https://example.com/a.png"}]}, True)
    with pytest.raises(images.MediaError, match="background"):
        images.gemini_request({"prompt": "x", "background": "transparent"}, False)


def test_openrouter_edit_is_a_generation_with_references():
    path, req = images.openai_request({"prompt": "x", "images": [{"image_url": PNG}]}, "m", True, "openrouter")
    assert path == "images/generations" and req["input_references"] == [{"type": "image_url", "image_url": {"url": PNG}}]
    assert images.openai_request({"prompt": "x", "images": [{"image_url": PNG}]}, "m", True, "openai")[0] == "images/edits"


def test_openrouter_image_prices():
    endpoints = [{"pricing": [{"billable": "output_image", "unit": "image", "cost_usd": 0.008, "variant": "768"},
                              {"billable": "output_image", "unit": "image", "cost_usd": 0.036, "variant": "4k"},
                              {"billable": "input_image", "unit": "image", "cost_usd": 0.008}]}]
    assert openrouter_image_price(endpoints) == {"input": 0.0, "output": 0.0, "per_image": 0.036}
    assert openrouter_image_price([{"pricing": [{"billable": "output_image", "unit": "token", "cost_usd": 3e-05}]}])["image_output"] == 30.0
    assert openrouter_image_price([]) is None


# --------------------------------------------------------------- the endpoints

async def test_generate(client, gateway):
    r = await client.post("/v1/images/generations", headers=auth(), json={"model": "painter", "prompt": "a lighthouse", "n": 2, "quality": "medium"})
    assert r.status_code == 200, r.text
    assert len(r.json()["data"]) == 2 and r.headers["x-meritorder-images"] == "2"
    assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx((20 * 5 + 2 * 1056 * 30) / 1e6)
    row = await last_row(gateway)
    assert row["client_format"] == "image" and row["units"] == 2 and row["output_tokens"] == 2112


async def test_openrouter_cost_is_what_it_reports(client, gateway):
    r = await client.post("/v1/images/generations", headers=auth(), json={"model": "flux", "prompt": "a lighthouse", "resolution": "1K"})
    assert r.status_code == 200, r.text
    assert (await last_row(gateway))["actual_cost"] == pytest.approx(0.008)


async def test_edit_json_and_multipart(client, gateway):
    r = await client.post("/v1/images/edits", headers=auth(), json={"model": "painter", "prompt": "make it night", "images": [{"image_url": PNG}]})
    assert r.status_code == 200, r.text
    row = await last_row(gateway)
    assert row["tags"]["image_edit"] == "1" and row["input_tokens"] == 520
    files = [("image[]", ("a.png", b"\x89PNG\r\n\x1a\none", "image/png")), ("image[]", ("b.png", b"\x89PNG\r\n\x1a\ntwo", "image/png"))]
    r = await client.post("/v1/images/edits", headers=auth(), files=files, data={"model": "painter", "prompt": "combine them"})
    assert r.status_code == 200, r.text
    assert (await last_row(gateway))["input_tokens"] == 1020  # two images in
    r = await client.post("/v1/images/edits", headers=auth(), json={"model": "painter", "prompt": "x", "images": [{"file_id": "file-1"}]})
    assert r.status_code == 400 and "file id" in r.text


async def test_errors_and_limits(client, gateway):
    assert (await client.post("/v1/images/generations", json={"prompt": "x"})).status_code == 401
    r = await client.post("/v1/images/generations", headers=auth(), json={"model": "painter"})
    assert r.status_code == 400 and "'prompt' is required" in r.text
    r = await client.post("/v1/images/generations", headers=auth(), json={"model": "painter", "prompt": "x", "stream": True})
    assert r.status_code == 400 and "stream" in r.text
    r = await client.post("/v1/images/generations", headers=auth(), json={"model": "painter", "prompt": "x", "n": 11})
    assert r.status_code == 400
    r = await client.post("/v1/images/generations", headers=auth(), json={"model": "gpt-4o", "prompt": "x"})
    assert r.status_code == 404  # a chat model isn't an image model
    r = await client.post("/v1/images/edits", headers=auth(), json={"model": "painter", "prompt": "x"})
    assert r.status_code == 400 and "'images' is required" in r.text
    gateway.cfg.safeguards.max_request_usd = 0.5
    r = await client.post("/v1/images/generations", headers=auth(), json={"model": "painter", "prompt": "x", "n": 4, "quality": "high", "size": "2048x2048"})
    assert r.status_code == 400 and "per-request limit" in r.text  # 4 x 16,800 tokens at $30/M: $2


async def test_no_model_is_the_tier(client):
    r = await client.post("/v1/images/generations", headers=auth(), json={"prompt": "a lighthouse"})
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "painter"  # 1,100 tokens at $30/M ($0.033) < $0.036


# --------------------------------------------------------------- Gemini, through its own API

async def test_gemini_images(monkeypatch):
    monkeypatch.setenv("MO_TEST_KEY", "k")
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"] = {"g": {"kind": "api", "format": "openai", "api": "gemini", "base_url": "https://gemini.example/v1beta",
                             "auth": {"type": "api_key", "header": "x-goog-api-key", "value_env": "MO_TEST_KEY"}}}
    raw["models"] = {"banana": {"kind": "image", "routes": [{"backend": "g", "model": "nano", "price": {"input": 1.5, "output": 7.5, "image_output": 30}}]},
                     "chat": {"quality": {"coding": 3, "general": 3}, "routes": [{"backend": "g", "model": "c", "price": {"input": 1, "output": 1}}]}}
    raw["baseline_model"] = "chat"
    gw = build_gateway(build_config(raw, quiet=True), store=MemoryStore(), state=MemoryState())
    seen = []

    def up(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": "iVBORw0K"}}]}}],
                                         "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 1120, "thoughtsTokenCount": 1000,
                                                           "candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 1120}]}})

    gw.backends["g"].client = httpx.AsyncClient(transport=httpx.MockTransport(up))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw)), base_url="http://test") as client:
        r = await client.post("/v1/images/generations", headers={"authorization": f"Bearer {TEST_KEY}"},
                              json={"model": "banana", "prompt": "a lighthouse", "n": 2, "size": "1536x1024"})
        assert r.status_code == 200, r.text
        assert [d["b64_json"] for d in r.json()["data"]] == ["iVBORw0K", "iVBORw0K"] and len(seen) == 2  # one request an image
        assert seen[0]["generationConfig"]["imageConfig"] == {"aspectRatio": "3:2", "imageSize": "2K"}
        # Each: 10 text tokens in, 1,120 image tokens out at $30/M, 1,000 thinking tokens at the text price ($7.5/M).
        assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx(2 * (10 * 1.5 + 1120 * 30 + 1000 * 7.5) / 1e6)
        r = await client.post("/v1/images/generations", headers={"authorization": f"Bearer {TEST_KEY}"},
                              json={"model": "banana", "prompt": "x", "output_format": "jpeg"})
        assert r.status_code == 400 and "output_format=jpeg isn't offered by Gemini's API" in r.text
