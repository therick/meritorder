"""Routing by what a chat request carries besides text: images, PDFs, audio, video (modalities.py, decision 87)."""

import copy

import pytest
import yaml
from conftest import TEST_CONFIG, auth, last_row

from meritorder import modalities
from meritorder.catalog import litellm_inputs, openrouter_inputs
from meritorder.config import load_config

PNG = "data:image/png;base64,iVBORw0KGgo="


@pytest.fixture
def cfg(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["models"]["small"]["inputs"] = ["text", "pdf"]  # reads PDFs, not images
    raw["models"]["big"]["inputs"] = ["text", "image", "pdf"]
    raw["models"]["ocr-ish"] = {"kind": "ocr", "routes": [{"backend": "mock-openai", "model": "o", "price": {"per_page": 0.001}}]}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


def test_needs_in_every_format():
    assert modalities.needs({"messages": [{"role": "user", "content": "hi"}]}) == set()
    anthropic = {"messages": [{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "data": "x"}},
                                                           {"type": "document", "source": {"type": "base64", "media_type": "application/pdf"}}]}]}
    assert modalities.needs(anthropic) == {"image", "pdf"}
    # A document of plain text reads as text.
    assert modalities.needs({"messages": [{"role": "user", "content": [{"type": "document", "source": {"type": "text", "data": "x"}}]}]}) == set()
    openai = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": PNG}},
                                                        {"type": "input_audio", "input_audio": {"data": "x", "format": "wav"}}]}]}
    assert modalities.needs(openai) == {"image", "audio"}
    responses = {"input": [{"role": "user", "content": [{"type": "input_file", "file_data": "data:application/pdf;base64,x"}]}]}
    assert modalities.needs(responses) == {"pdf"}
    # An image in a tool result, turns ago, still needs a model that reads images.
    tool = {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t",
                                                       "content": [{"type": "image", "source": {"type": "base64", "data": "x"}}]}]},
                         {"role": "user", "content": "and now?"}]}
    assert modalities.needs(tool) == {"image"}


def test_inputs_from_the_lists():
    assert litellm_inputs({"supports_vision": True, "supports_pdf_input": True, "supports_audio_input": False}) == {"image", "pdf"}
    assert openrouter_inputs({"architecture": {"input_modalities": ["text", "image", "file"]}}) == {"image", "pdf"}


async def test_auto_skips_models_that_cant_read_an_image(client, gateway):
    body = {"model": "auto", "max_tokens": 50, "messages": [{"role": "user", "content": "hello"}]}
    r = await client.post("/v1/chat/completions", headers=auth(), json=body)
    assert r.headers["x-meritorder-model"] == "small"  # the cheapest, for text
    body["messages"][0]["content"] = [{"type": "text", "text": "what's in this picture?"}, {"type": "image_url", "image_url": {"url": PNG}}]
    r = await client.post("/v1/chat/completions", headers=auth(), json=body)
    assert r.status_code == 200, r.text
    assert r.headers["x-meritorder-model"] == "big"
    assert "ruled out small (no image input)" in (await last_row(gateway))["route_reason"]


async def test_a_named_model_is_sent_anyway(client, gateway):
    body = {"model": "small", "max_tokens": 50, "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": PNG}}]}]}
    r = await client.post("/v1/chat/completions", headers=auth(), json=body)
    assert r.headers["x-meritorder-model"] == "small"
    assert "isn't known to read image" in (await last_row(gateway))["route_reason"]


async def test_a_media_model_on_a_chat_endpoint_names_its_endpoint(client):
    r = await client.post("/v1/chat/completions", headers=auth(), json={"model": "ocr-ish", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 400 and "an ocr model; use /v1/ocr" in r.text


def test_pi_is_told_which_models_read_images():
    from meritorder.harness import pi_provider

    models = [{"id": "auto"}, {"id": "qwen3-coder", "inputs": ["text"]}, {"id": "claude-haiku", "inputs": ["text", "image", "pdf"]}]
    got = {e["id"]: e["input"] for e in pi_provider("http://gw", models)["models"]}
    assert got == {"auto": ["text", "image"], "qwen3-coder": ["text"], "claude-haiku": ["text", "image"]}


def test_inputs_are_kept_when_a_list_fails():
    from meritorder.live_prices import PRICE_SECTIONS

    assert "inputs" in PRICE_SECTIONS  # a change in what models read is stored, and reaches every gateway
