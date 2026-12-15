"""/v1/ocr on every provider, one request and one reply (ocr_providers.py, decision 88): Mistral's OCR API, Azure
Document Intelligence, and a chat model reading the document; what each can do, checked before sending."""

import base64
import copy
import json

import httpx
import pytest
import yaml
from conftest import TEST_CONFIG, TEST_KEY, auth
from test_ocr import data_uri, pdf

from meritorder import ocr_providers as op
from meritorder.app import build_gateway, create_app
from meritorder.config import build_config, load_config
from meritorder.state import MemoryState
from meritorder.store import MemoryStore


@pytest.fixture
def cfg(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["models"]["reader"] = {"kind": "ocr", "routes": [{"backend": "mock-openai", "model": "reader-4-1", "price": {"per_page": 0.004}}]}
    raw["models"]["reader-plain"] = {"kind": "ocr", "features": ["pages", "urls", "tables"],
                                     "routes": [{"backend": "mock-openai", "model": "reader-3", "price": {"per_page": 0.002}}]}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


def doc(model="reader", **kw):
    return {"model": model, "document": {"type": "document_url", "document_url": data_uri(pdf(2))}, **kw}


# --------------------------------------------------------------- pieces

def test_what_a_request_asks_for():
    assert op.asked({}) == set()
    assert op.asked({"include_blocks": True, "include_words": True, "confidence_scores_granularity": "word", "pages": "0-1",
                     "table_format": "html", "extract_footer": True, "include_image_base64": True,
                     "document_annotation_format": {"type": "json_schema"}}) == \
        {"blocks", "words", "word_confidence", "pages", "tables", "header_footer", "images", "annotations"}
    assert op.asked({"confidence_scores_granularity": "page"}) == {"confidence"}


def test_bboxes_from_pixels_and_polygons():
    resp = {"pages": [{"dimensions": {"dpi": 200, "width": 1000, "height": 2000},
                       "blocks": [{"top_left_x": 100, "top_left_y": 200, "bottom_right_x": 500, "bottom_right_y": 400}]}]}
    assert op.add_bboxes(resp)["pages"][0]["blocks"][0]["bbox"] == [0.1, 0.1, 0.5, 0.2]
    # A polygon in inches on an 8.5 x 11 page: the pixel corners at 200 dpi, and the box from 0 to 1.
    got = op._from_polygon([0.85, 1.1, 4.25, 1.1, 4.25, 2.2, 0.85, 2.2], 8.5, 11, 200)
    assert got == {"top_left_x": 170, "top_left_y": 220, "bottom_right_x": 850, "bottom_right_y": 440, "bbox": [0.1, 0.1, 0.5, 0.2]}


def test_vision_pages():
    assert op.split_pages("<!-- page 1 -->\n# Invoice\n\n<!-- page 2 -->\nTotal: $5") == ["# Invoice", "Total: $5"]
    assert op.split_pages("just text") == ["just text"]


# --------------------------------------------------------------- what a model can do, checked

async def test_blocks_carry_bboxes(client):
    r = await client.post("/v1/ocr", headers=auth(), json=doc(include_blocks=True))
    assert r.status_code == 200, r.text
    block = r.json()["pages"][0]["blocks"][0]
    assert block["bbox"] == [round(100 / 1700, 5), round(100 / 2200, 5), round(1600 / 1700, 5), round(300 / 2200, 5)]
    assert r.headers["x-meritorder-ocr-features"] == "blocks" and r.headers["x-meritorder-ocr-provider"] == "mistral"


async def test_an_option_a_model_cant_do_is_refused_by_name(client):
    r = await client.post("/v1/ocr", headers=auth(), json=doc("reader-plain", include_blocks=True))
    assert r.status_code == 400 and "include_blocks isn't among this model's features" in r.text and "reader-plain" in r.text
    r = await client.post("/v1/ocr", headers=auth(), json=doc("reader-plain", include_words=True))
    assert r.status_code == 400 and "include_words isn't among this model's features" in r.text and "No other model configured here can" in r.text  # Mistral gives no word boxes
    assert (await client.post("/v1/ocr", headers=auth(), json=doc("reader-plain", table_format="html"))).status_code == 200


async def test_capabilities_list_each_models_features(client):
    caps = (await client.get("/v1/capabilities", headers=auth())).json()["capabilities"]["ocr_route"]
    assert caps["features"]["reader-plain"] == ["pages", "tables", "urls"] and "blocks" in caps["features"]["reader"]


# --------------------------------------------------------------- Azure Document Intelligence

DI_RESULT = {
    "content": "INVOICE 2026-117\n\nEspeto LLC\n\n| Item | Qty |\n\nPage 1",
    "pages": [{"pageNumber": 1, "width": 8.5, "height": 11, "unit": "inch", "spans": [{"offset": 0, "length": 52}],
               "words": [{"content": "INVOICE", "polygon": [0.85, 1.1, 4.25, 1.1, 4.25, 2.2, 0.85, 2.2], "confidence": 0.99,
                          "span": {"offset": 0, "length": 7}},
                         {"content": "2026-117", "polygon": [4.4, 1.1, 6.0, 1.1, 6.0, 2.2, 4.4, 2.2], "confidence": 0.9,
                          "span": {"offset": 8, "length": 8}}]}],
    "paragraphs": [{"role": "title", "content": "INVOICE 2026-117", "boundingRegions": [{"pageNumber": 1, "polygon": [0.85, 1.1, 6, 1.1, 6, 2.2, 0.85, 2.2]}]},
                   {"content": "Espeto LLC", "boundingRegions": [{"pageNumber": 1, "polygon": [0.85, 3, 3, 3, 3, 3.5, 0.85, 3.5]}]},
                   {"role": "pageFooter", "content": "Page 1", "boundingRegions": [{"pageNumber": 1, "polygon": [4, 10, 5, 10, 5, 10.5, 4, 10.5]}]}],
    "tables": [{"rowCount": 2, "columnCount": 2, "cells": [{"rowIndex": 0, "columnIndex": 0, "content": "Item"}, {"rowIndex": 0, "columnIndex": 1, "content": "Qty"},
                                                          {"rowIndex": 1, "columnIndex": 0, "content": "Setup"}, {"rowIndex": 1, "columnIndex": 1, "content": "1"}],
                "boundingRegions": [{"pageNumber": 1, "polygon": [0.85, 4, 6, 4, 6, 5, 0.85, 5]}]}],
}


def di_gateway(monkeypatch, seen: list):
    monkeypatch.setenv("MO_TEST_KEY", "k")
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"] = {"di": {"kind": "api", "format": "openai", "base_url": "https://x.services.ai.azure.com/documentintelligence",
                              "auth": {"type": "api_key", "header": "Ocp-Apim-Subscription-Key", "value_env": "MO_TEST_KEY"}}}
    raw["models"] = {"read": {"kind": "ocr", "routes": [{"backend": "di", "model": "prebuilt-read", "price": {"per_page": 0.0015}}]},
                     "layout": {"kind": "ocr", "routes": [{"backend": "di", "model": "prebuilt-layout", "price": {"per_page": 0.01}}]},
                     "chat": {"quality": {"coding": 3, "general": 3}, "routes": [{"backend": "di", "model": "c", "price": {"input": 1, "output": 1}}]}}
    raw["baseline_model"] = "chat"
    gw = build_gateway(build_config(raw, quiet=True), store=MemoryStore(), state=MemoryState())
    polls = {"n": 0}

    def up(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(202, headers={"operation-location": "https://x.services.ai.azure.com/documentintelligence/documentModels/m/analyzeResults/1"})
        polls["n"] += 1
        if polls["n"] == 1:
            return httpx.Response(200, json={"status": "running"})
        return httpx.Response(200, json={"status": "succeeded", "analyzeResult": DI_RESULT})

    gw.backends["di"].client = httpx.AsyncClient(transport=httpx.MockTransport(up))
    return gw


async def test_document_intelligence(monkeypatch):
    monkeypatch.setattr(op, "DI_POLL_SECONDS", 0)
    seen: list = []
    gw = di_gateway(monkeypatch, seen)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw)), base_url="http://test") as client:
        r = await client.post("/v1/ocr", headers={"authorization": f"Bearer {TEST_KEY}"},
                              json={**doc("layout"), "include_blocks": True, "include_words": True, "table_format": "markdown",
                                    "extract_footer": True, "confidence_scores_granularity": "word", "pages": [0],
                                    "provider_options": {"locale": "en-US"}})
        assert r.status_code == 200, r.text
        page = r.json()["pages"][0]
        start = seen[0]
        assert start.url.path.endswith("/documentModels/prebuilt-layout:analyze") and start.headers["ocp-apim-subscription-key"] == "k"
        q = dict(start.url.params)
        assert q["pages"] == "1" and q["locale"] == "en-US" and q["outputContentFormat"] == "markdown"
        assert "base64Source" in json.loads(start.content)
        assert page["dimensions"] == {"dpi": 200, "height": 2200, "width": 1700}
        assert [b["type"] for b in page["blocks"]] == ["title", "text", "table", "footer"]
        assert page["blocks"][0]["bbox"] == [0.1, 0.1, round(6 / 8.5, 5), 0.2]
        assert page["words"][0] == {"text": "INVOICE", "confidence": 0.99, "top_left_x": 170, "top_left_y": 220, "bottom_right_x": 850,
                                    "bottom_right_y": 440, "bbox": [0.1, 0.1, 0.5, 0.2]}
        assert page["tables"][0]["content"] == "| Item | Qty |\n|---|---|\n| Setup | 1 |" and page["footer"] == "Page 1"
        assert page["confidence_scores"]["minimum_page_confidence_score"] == 0.9
        assert page["confidence_scores"]["word_confidence_scores"][1] == {"text": "2026-117", "confidence": 0.9, "start_index": 8}
        assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx(0.01)
        # Read has no tables or headers: asked for, it's refused by name, not sent and left out.
        r = await client.post("/v1/ocr", headers={"authorization": f"Bearer {TEST_KEY}"}, json={**doc("read"), "table_format": "html"})
        assert r.status_code == 400 and "table_format isn't offered by Azure Document Intelligence's read model" in r.text


def test_the_poll_stays_on_the_providers_host():
    import asyncio

    from meritorder.backends import BackendError
    from meritorder.backends.http import OpenAIBackend
    from meritorder.backends.auth import make_auth
    from meritorder.config import BackendConfig

    cfg = BackendConfig(name="di", format="openai", base_url="https://x.services.ai.azure.com/documentintelligence")
    b = OpenAIBackend(cfg, make_auth(cfg.auth))
    with pytest.raises(BackendError, match="another host"):
        asyncio.run(b.get_media("https://evil.example/steal"))


# --------------------------------------------------------------- a chat model reading the document

async def test_a_vision_model_as_ocr(monkeypatch):
    monkeypatch.setenv("MO_TEST_KEY", "k")
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"] = {"claude": {"kind": "api", "format": "anthropic", "base_url": "https://api.anthropic.example",
                                  "auth": {"type": "api_key", "value_env": "MO_TEST_KEY"}}}
    raw["models"] = {"eyes": {"kind": "ocr", "routes": [{"backend": "claude", "model": "claude-x", "price": {"input": 1, "output": 5}}]},
                     "chat": {"quality": {"coding": 3, "general": 3}, "routes": [{"backend": "claude", "model": "c", "price": {"input": 1, "output": 1}}]}}
    raw["baseline_model"] = "chat"
    gw = build_gateway(build_config(raw, quiet=True), store=MemoryStore(), state=MemoryState())
    seen = []

    def up(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "m", "type": "message", "role": "assistant", "model": "claude-x", "stop_reason": "end_turn",
                                         "content": [{"type": "text", "text": "<!-- page 1 -->\n# Invoice\n<!-- page 2 -->\nTotal: $850"}],
                                         "usage": {"input_tokens": 3000, "output_tokens": 40}})

    gw.backends["claude"].client = httpx.AsyncClient(transport=httpx.MockTransport(up))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw)), base_url="http://test") as client:
        r = await client.post("/v1/ocr", headers={"authorization": f"Bearer {TEST_KEY}"}, json=doc("eyes"))
        assert r.status_code == 200, r.text
        assert [p["markdown"] for p in r.json()["pages"]] == ["# Invoice", "Total: $850"] and r.json()["text"] == "# Invoice\n\nTotal: $850"
        assert seen[0]["messages"][0]["content"][0]["type"] == "document" and "OCR engine" in seen[0]["system"]
        assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx((3000 * 1 + 40 * 5) / 1e6)
        assert r.headers["x-meritorder-pages"] == "2"
        r = await client.post("/v1/ocr", headers={"authorization": f"Bearer {TEST_KEY}"}, json=doc("eyes", include_blocks=True))
        assert r.status_code == 400 and "include_blocks isn't offered by a chat model reading the pages" in r.text
        url = {"model": "eyes", "document": {"type": "document_url", "document_url": "https://example.com/a.pdf"}}
        r = await client.post("/v1/ocr", headers={"authorization": f"Bearer {TEST_KEY}"}, json=url)
        assert r.status_code == 400 and "from the request itself" in r.text


def test_png_is_a_data_uri():
    assert base64.b64decode(data_uri(b"x")[len("data:application/pdf;base64,"):]) == b"x"


# --------------------------------------------------------------- every kind declares what its models can do

def test_every_feature_is_named_and_asked_for():
    from meritorder import capabilities

    for kind, dialects in capabilities.FEATURES.items():
        for d, feats in dialects.items():
            unnamed = feats - set(capabilities.OPTIONS[kind])
            assert not unnamed, (kind, d, unnamed)  # a feature a refusal couldn't name
    assert capabilities.asked("transcription", {"response_format": "srt", "prompt": "x"}) == {"timestamps", "prompt"}
    assert capabilities.asked("image", {"prompt": "x", "mask": {}, "output_format": "jpeg"}, edit=True) == {"edits", "mask", "format:jpeg"}
    assert capabilities.asked("speech", {"input": "x", "speed": 1.0, "response_format": "wav"}) == {"format:wav"}


def test_the_shipped_models_declare_what_providers_answered(tmp_path):
    from meritorder.config import load_config

    cfg = load_config("config/meritorder.yaml")
    assert "timestamps" not in cfg.model("gpt-transcribe").features  # json or text only, as OpenAI answered
    assert "prompt" not in cfg.model("gpt-4o-transcribe-diarize").features
    assert "blocks" not in cfg.model("mistral-ocr-3").features


async def test_provider_options_reach_the_provider_and_are_tagged(client, gateway):
    from conftest import last_row

    r = await client.post("/v1/ocr", headers=auth(), json=doc(provider_options={"an_option_of_the_providers": 3}))
    assert r.status_code == 200, r.text
    assert (await last_row(gateway))["tags"]["provider_options"] == "1"
    r = await client.post("/v1/ocr", headers=auth(), json=doc(provider_options="yes"))
    assert r.status_code == 400 and "must be an object" in r.text


def test_the_docs_name_every_standard_option():
    """The routing docs list every feature a kind declares, so the documented contract can't fall behind the code."""
    from pathlib import Path

    from meritorder import capabilities

    docs = Path(__file__).resolve().parents[1].joinpath("docs/guides/routing.md").read_text()
    missing = [f"{kind}:{f}" for kind, opts in capabilities.OPTIONS.items() for f in opts
               if f"`{f.split(':')[0] if f.startswith('format:') else f}" not in docs]
    assert not missing, missing


def test_vertex_takes_a_pdf_as_an_image_url():
    from meritorder.backends.http import files_as_image_urls

    body = {"messages": [{"role": "user", "content": [{"type": "file", "file": {"filename": "a.pdf", "file_data": "data:application/pdf;base64,JVBE"}},
                                                      {"type": "text", "text": "read it"}]}]}
    out = files_as_image_urls(body)
    assert out["messages"][0]["content"][0] == {"type": "image_url", "image_url": {"url": "data:application/pdf;base64,JVBE"}}
    assert out["messages"][0]["content"][1] == {"type": "text", "text": "read it"}
    plain = {"messages": [{"role": "user", "content": "hi"}]}
    assert files_as_image_urls(plain) is plain


# --------------------------------------------------------------- a PDF sent as an image_url

def pdf_as_image(mime: str = "application/pdf", model: str = "reader") -> dict:
    return {"model": model, "document": {"type": "image_url", "image_url": data_uri(pdf(2), mime)}}


async def test_mistral_gets_a_pdf_sent_as_an_image_url_as_a_document(client, gateway, monkeypatch):
    """Mistral refuses a PDF in an image_url (422: "Image content must be a URL ... or base64 encoded image"), so it's
    sent as the document_url it is; an image stays an image_url."""
    sent = []
    real = gateway.backends["mock-openai"].ocr

    async def ocr(body):
        sent.append(body["document"])
        return await real(body)

    monkeypatch.setattr(gateway.backends["mock-openai"], "ocr", ocr)
    r = await client.post("/v1/ocr", headers=auth(), json=pdf_as_image())
    assert r.status_code == 200 and r.headers["x-meritorder-pages"] == "2", r.text
    assert sent[-1] == {"type": "document_url", "document_url": data_uri(pdf(2))}
    # Called an image, in an image_url, and still a PDF by its bytes: sent as a PDF.
    assert (await client.post("/v1/ocr", headers=auth(), json=pdf_as_image("image/png"))).status_code == 200
    assert sent[-1] == {"type": "document_url", "document_url": data_uri(pdf(2))}
    image = {"type": "image_url", "image_url": data_uri(b"\x89PNG\r\n", "image/png")}
    assert (await client.post("/v1/ocr", headers=auth(), json={"model": "reader", "document": image})).status_code == 200
    assert sent[-1] == image
    assert op.mistral_document(doc()) == doc()["document"]  # a PDF sent as a document is left as it came
    at_url = {"type": "image_url", "image_url": "https://example.com/a.png"}
    assert op.mistral_document({"document": at_url}) == at_url


def test_other_providers_take_a_pdf_sent_as_an_image_url():
    path, req = op.di_request(pdf_as_image(), "prebuilt-read", layout=False)
    assert base64.b64decode(req["base64Source"]) == pdf(2)  # Document Intelligence gets the bytes, whatever they're called
    for mime in ("application/pdf", "image/png"):
        claude = op.vision_request(pdf_as_image(mime), "anthropic", "p", "m", 100)["messages"][0]["content"][0]
        assert claude["type"] == "document" and claude["source"]["media_type"] == "application/pdf"
        gpt = op.vision_request(pdf_as_image(mime), "openai", "p", "m")["messages"][1]["content"][0]
        assert gpt["type"] == "file" and gpt["file"]["file_data"] == data_uri(pdf(2))


# --------------------------------------------------------------- Document Intelligence's add-ons that cost extra

def test_which_add_ons_are_priced():
    assert op.di_priced_addons({}) == [] and op.di_priced_addons({"provider_options": {"locale": "en-US"}}) == []
    assert op.di_priced_addons({"provider_options": {"features": ["barcodes", "languages", "keyValuePairs"]}}) == []
    assert op.di_priced_addons({"provider_options": {"features": "ocrHighResolution, barcodes,formulas"}}) == ["formulas", "ocrHighResolution"]
    assert op.di_priced_addons({"provider_options": {"queryFields": ["Total"]}}) == ["queryFields"]
    assert op.di_priced_addons({"provider_options": {"features": ["somethingNew"]}}) == ["somethingNew"]  # not known to be free


async def test_a_priced_add_on_needs_a_price_on_the_route(monkeypatch):
    monkeypatch.setattr(op, "DI_POLL_SECONDS", 0)
    seen: list = []
    gw = di_gateway(monkeypatch, seen)
    headers = {"authorization": f"Bearer {TEST_KEY}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw)), base_url="http://test") as client:
        # No price declared: refused by name, nothing sent.
        r = await client.post("/v1/ocr", headers=headers, json=doc("read", provider_options={"features": ["ocrHighResolution", "barcodes"]}))
        assert r.status_code == 400 and "ocrHighResolution" in r.text and "per_page_addons" in r.text and "barcodes" not in r.text
        r = await client.post("/v1/ocr", headers=headers, json=doc("read", provider_options={"queryFields": "Total"}))
        assert r.status_code == 400 and "queryFields" in r.text
        assert not seen
        # A free add-on costs the page's price and goes through.
        r = await client.post("/v1/ocr", headers=headers, json=doc("read", provider_options={"features": ["barcodes"]}))
        assert r.status_code == 200 and float(r.headers["x-meritorder-cost-usd"]) == pytest.approx(0.0015), r.text
        assert dict(seen[0].url.params)["features"] == "barcodes"
        # Declared: its price is in what's charged, and in the bound the per-request limit checks.
        route = gw.cfg.model("read").routes[0]
        route.price = route.price.model_copy(update={"per_page_addons": {"ocrHighResolution": 0.006, "queryFields": 0.01}})
        opts = {"features": ["ocrHighResolution", "queryFields"], "queryFields": "Total"}
        r = await client.post("/v1/ocr", headers=headers, json=doc("read", provider_options=opts))
        assert r.status_code == 200 and float(r.headers["x-meritorder-cost-usd"]) == pytest.approx(0.0015 + 0.006 + 0.01), r.text
        gw.cfg.safeguards.max_request_usd = 0.02
        r = await client.post("/v1/ocr", headers=headers, json=doc("read", provider_options=opts))
        assert r.status_code == 400 and "$0.0350" in r.text  # 2 pages at $0.0175, where the page price alone would pass
        gw.cfg.safeguards.max_request_usd = None
        r = await client.post("/v1/ocr", headers=headers, json=doc("read", provider_options={"features": "formulas"}))
        assert r.status_code == 400 and "formulas" in r.text  # each add-on needs its own price


def test_add_on_prices_alone_keep_the_listed_page_price():
    raw = copy.deepcopy(TEST_CONFIG)
    raw["models"]["read"] = {"kind": "ocr", "routes": [{"backend": "mock-openai", "model": "prebuilt-read",
                                                        "price": {"per_page_addons": {"formulas": 0.006}}}]}
    listed = {"prices": {"mock-openai:prebuilt-read": {"input": 0, "output": 0, "per_page": 0.0015, "source": "litellm"}}}
    price = build_config(raw, prices_data=listed, quiet=True).model("read").routes[0].price
    assert price.per_page == 0.0015 and price.per_page_addons == {"formulas": 0.006} and price.source == "litellm"
    assert build_config(raw, prices_data={}, quiet=True).model("read").routes[0].price is None  # no page price known yet
    raw["models"]["read"]["routes"][0]["price"] = {"per_page": 0.001, "per_page_addons": {"formulas": -1}}
    with pytest.raises(ValueError):
        build_config(raw, quiet=True)
