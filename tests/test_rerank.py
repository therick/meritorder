"""/v1/rerank and /v2/rerank: the Cohere-shaped rerank API through the gateway (rerank.py, media.py, decision 86)."""

import copy

import pytest
import yaml
from conftest import TEST_CONFIG, auth, last_row

from meritorder import rerank
from meritorder.catalog import litellm_price
from meritorder.config import Price, load_config

DOCS = ["Berlin is the capital of Germany.", "Paris is the capital of France.", "France is in Europe."]


@pytest.fixture
def cfg(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"]["mock-openrouter"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0, "base_url": "https://openrouter.ai/api/v1"}
    raw["backends"]["mock-voyage"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0, "base_url": "https://api.voyageai.com/v1"}
    raw["backends"]["mock-cohere"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0, "base_url": "https://api.cohere.com"}
    raw["models"]["ranker"] = {"kind": "rerank", "routes": [{"backend": "mock-openrouter", "model": "cohere/rerank-5-fast", "price": {"input": 0.02}}]}
    raw["models"]["voyager"] = {"kind": "rerank", "routes": [{"backend": "mock-voyage", "model": "rerank-3", "price": {"input": 0.05}}]}
    raw["models"]["searcher"] = {"kind": "rerank", "routes": [{"backend": "mock-cohere", "model": "rerank-v3.5", "price": {"per_query": 0.002}}]}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


def test_requests_for_each_provider():
    body = {"query": "capital of France", "documents": DOCS, "top_n": 2}
    assert rerank.upstream(body, DOCS, "m", "cohere-api")[0] == "v2/rerank"
    path, req = rerank.upstream(body, DOCS, "m", "voyage")
    assert path == "rerank" and req["top_k"] == 2 and "top_n" not in req
    assert rerank.upstream(body, DOCS, "m", "cohere") == ("rerank", {"model": "m", "query": "capital of France", "documents": DOCS, "top_n": 2})


def test_cost():
    assert rerank.cost_of(Price(input=0.02), {"cost": 8e-07, "total_tokens": 40}, 3) == 8e-07
    assert rerank.cost_of(Price(per_query=0.002), {}, 250) == pytest.approx(0.006)  # three searches: 100 documents each
    assert rerank.cost_of(Price(input=0.05), {"total_tokens": 1000}, 3) == pytest.approx(0.00005)
    assert litellm_price({"mode": "rerank", "input_cost_per_query": 0.002, "input_cost_per_token": 0.0}) == \
        {"input": 0.0, "output": 0.0, "per_query": 0.002}


async def test_rerank_both_paths(client, gateway):
    for path in ("/v1/rerank", "/v2/rerank"):
        r = await client.post(path, headers=auth(), json={"model": "ranker", "query": "capital of France", "documents": DOCS, "top_n": 2})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["model"] == "ranker" and [x["index"] for x in body["results"]] == [1, 0]  # most relevant first
        assert "document" not in body["results"][0]
    row = await last_row(gateway)
    assert row["client_format"] == "rerank" and row["units"] == 3
    assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx(body["usage"]["cost"])  # what OpenRouter reported


async def test_documents_back_and_objects_in(client):
    r = await client.post("/v1/rerank", headers=auth(), json={"model": "ranker", "query": "capital of France", "return_documents": True,
                                                              "documents": [{"text": d} for d in DOCS]})
    assert r.json()["results"][0]["document"] == {"text": DOCS[1]}


async def test_voyage_and_per_search(client, gateway):
    r = await client.post("/v1/rerank", headers=auth(), json={"model": "voyager", "query": "capital of France", "documents": DOCS, "top_n": 1})
    assert r.status_code == 200 and [x["index"] for x in r.json()["results"]] == [1]
    r = await client.post("/v2/rerank", headers=auth(), json={"model": "searcher", "query": "capital of France", "documents": DOCS})
    assert r.status_code == 200 and (await last_row(gateway))["actual_cost"] == pytest.approx(0.002)


async def test_errors_and_limits(client, gateway):
    assert (await client.post("/v1/rerank", json={"query": "q", "documents": ["a"]})).status_code == 401
    r = await client.post("/v1/rerank", headers=auth(), json={"model": "ranker", "documents": ["a"]})
    assert r.status_code == 400 and "'query' is required" in r.text
    r = await client.post("/v1/rerank", headers=auth(), json={"model": "ranker", "query": "q", "documents": [1]})
    assert r.status_code == 400
    r = await client.post("/v1/rerank", headers=auth(), json={"model": "ranker", "query": "q", "documents": ["a"], "top_k": 1})
    assert r.status_code == 400 and "unknown field" in r.text
    gateway.cfg.safeguards.max_request_usd = 0.0001
    r = await client.post("/v1/rerank", headers=auth(), json={"model": "ranker", "query": "q", "documents": ["x" * 30_000] * 2})
    assert r.status_code == 400 and "per-request limit" in r.text  # 20,000 tokens at $0.02/M is $0.0004


async def test_no_model_is_the_tier(client):
    r = await client.post("/v1/rerank", headers=auth(), json={"query": "capital of France", "documents": DOCS})
    # 6,000 tokens: $0.00012 at $0.02/M, $0.0003 at $0.05/M; a search at $0.002
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "ranker"


async def test_an_option_a_model_cant_honour_is_refused_in_plain_words_naming_the_models_that_can(client, gateway):
    """The refusal read "(mock-openrouter: no max_tokens_per_doc on cohere)": the gateway's own name for the Cohere-style
    API other providers serve, which reads as if Cohere had no such option. It names the option, whose API lacks it, and
    the models that take it."""
    body = {"query": "capital of France", "documents": DOCS, "max_tokens_per_doc": 100}
    r = await client.post("/v2/rerank", headers=auth(), json={**body, "model": "ranker"})
    assert r.status_code == 400, r.text
    msg = r.json()["error"]["message"]
    assert "'ranker' can't take this request as asked: on backend 'mock-openrouter', max_tokens_per_doc isn't offered by a Cohere-style " \
           "rerank API as other providers serve it" in msg
    assert msg.endswith("Models that can: searcher") and " on cohere" not in msg
    assert (await client.post("/v2/rerank", headers=auth(), json={**body, "model": "searcher"})).status_code == 200
    # With no model that can, it says so; and a model whose own features leave the option out is told that.
    searcher = gateway.cfg.model("searcher")
    searcher.features = ["none-of-them"]
    r = await client.post("/v2/rerank", headers=auth(), json={**body, "model": "searcher"})
    msg = r.json()["error"]["message"]
    assert r.status_code == 400 and "isn't among this model's features" in msg and msg.endswith("No other model configured here can")
