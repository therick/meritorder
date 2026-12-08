"""Follow-ups to the third audit that have no test file of their own: several replies under auto, Codex's models list,
sign-in beside a record SCIM turned off."""

from __future__ import annotations

import copy

import pytest
import yaml
from conftest import TEST_CONFIG, auth

from meritorder.config import load_config

U = {"role": "user", "content": "hi"}
L5 = {"x-route-floor": "general:5"}


@pytest.fixture
def cfg(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    # A level-5 model on a Chat Completions backend, dearer than Claude: auto picks Claude first.
    raw["models"]["large"] = {"quality": {"coding": 5, "general": 5}, "context_window": 400000,
                              "routes": [{"backend": "mock-openai", "model": "large-1", "price": {"input": 5, "output": 25}}]}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


# ------------------------------------------------------------------ several replies (n) under auto


async def test_auto_sends_a_request_for_several_replies_to_a_backend_that_writes_them(client, gateway):
    """Auto chose its model first and the request was refused after ("'n': 2 ... Claude writes one per request"), though
    another model at the level could have taken it."""
    r = await client.post("/v1/chat/completions", headers={**auth(), **L5}, json={"model": "auto", "messages": [U]})
    assert r.status_code == 200 and r.headers["x-meritorder-backend"] == "mock-anthropic"  # one reply: the cheaper Claude
    r = await client.post("/v1/chat/completions", headers={**auth(), **L5}, json={"model": "auto", "n": 2, "messages": [U]})
    assert r.status_code == 200, r.text
    assert r.headers["x-meritorder-backend"] == "mock-openai" and r.headers["x-meritorder-model"] == "large"
    # A model asked for by name is not swapped for another: refused, naming n.
    r = await client.post("/v1/chat/completions", headers=auth(), json={"model": "big", "n": 2, "messages": [U]})
    assert r.status_code == 400 and "'n': 2" in r.json()["error"]["message"]
    # /v1/messages has no n: a field of that name there changes nothing about the route.
    r = await client.post("/v1/messages", headers={**auth(), **L5}, json={"model": "auto", "max_tokens": 50, "messages": [U]})
    assert r.status_code == 200 and r.headers["x-meritorder-backend"] == "mock-anthropic"


async def test_auto_with_only_one_reply_backends_still_says_why(client, gateway):
    gateway.cfg.team("default").allowed_models = ["*", "!large"]
    r = await client.post("/v1/chat/completions", headers={**auth(), **L5}, json={"model": "auto", "n": 2, "messages": [U]})
    assert r.status_code == 400 and "'n': 2" in r.json()["error"]["message"]


async def test_a_session_kept_on_claude_moves_for_a_request_that_asks_for_several(client, gateway):
    h = {**auth(), **L5, "x-session-id": "s-n"}
    first = [U]
    r = await client.post("/v1/chat/completions", headers=h, json={"model": "auto", "messages": first})
    assert r.headers["x-meritorder-backend"] == "mock-anthropic"
    turn = [*first, {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "ls", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "a.py"}]
    r = await client.post("/v1/chat/completions", headers=h, json={"model": "auto", "n": 2, "messages": turn})
    assert r.status_code == 200 and r.headers["x-meritorder-backend"] == "mock-openai", r.text


# ------------------------------------------------------------------ Codex's models catalog


async def test_codex_gets_its_own_catalog_shape_and_everyone_else_the_openai_list(client):
    """Codex calls GET /v1/models?client_version=<its version> and reads {"models": [...]} (codex-rs, ModelsResponse).
    It got OpenAI's list and logged "failed to decode models response" twice at every start."""
    r = await client.get("/v1/models", params={"client_version": "0.167.0"}, headers=auth())
    assert r.status_code == 200 and r.json() == {"models": []}
    r = await client.get("/v1/models", headers=auth())
    assert r.json()["object"] == "list" and {"auto", "small", "big"} <= {m["id"] for m in r.json()["data"]}
    assert (await client.get("/v1/models", params={"client_version": "0.167.0"})).status_code == 401


# ------------------------------------------------------------------ the shipped prices for OpenAI's hosted tools


def test_the_shipped_openai_routes_price_web_search_file_search_and_code_interpreter():
    """With no price shipped, Codex's web search was dropped on every GPT turn until an admin wrote one (decision 107).
    The prices are OpenAI's published ones (config/meritorder.yaml says where and when they were read)."""
    from pathlib import Path

    from meritorder.formats.responses_tools import place_hosted

    shipped = load_config(Path(__file__).resolve().parents[1] / "config" / "meritorder.yaml")
    routes = [r for m in shipped.models if m.kind == "chat" for r in m.routes if r.backend == "openai"]
    assert len(routes) >= 4
    for r in routes:
        assert r.price is not None and r.price.hosted_tool_per_1k == {
            "web_search": 10, "file_search": 2.5,  # per 1,000 calls
            # per 1,000 containers, one 20-minute session each, by memory (decision 110)
            "code_interpreter": 30, "code_interpreter_4g": 120, "code_interpreter_16g": 480, "code_interpreter_64g": 1920}
        assert r.price.input > 0 and r.price.output > 0  # the live list's token prices are kept
    registry = {"hosted": [{"type": "web_search"}, {"type": "web_search_preview"}, {"type": "file_search"},
                           {"type": "code_interpreter", "container": {"type": "auto", "memory_limit": "16g"}},
                           {"type": "image_generation"}]}
    _, dropped = place_hosted(registry, "openai", "responses", priced=routes[0].price.hosted_tool_per_1k)
    assert [name for name, _ in dropped] == ["image_generation"]  # no per-call price published


async def test_the_route_listing_and_the_models_page_say_what_is_charged_on_top_of_tokens(client, gateway):
    """Neither showed a route's hosted-tool prices or its option multipliers: an admin couldn't see why a tool was sent
    to one route and dropped on another."""
    from meritorder.config import Price

    large = gateway.cfg.model("large")
    large.routes[0].price = Price(input=5, output=25, hosted_tool_per_1k={"web_search": 10}, option_multipliers={"speed": {"fast": 2}})
    routes = (await client.get("/v1/routes", headers=auth())).json()["routes"]
    listed = {m["model"]: m["routes"][0] for m in routes["frontier"]["candidates"]["general"]}
    assert listed["large"]["hosted_tool_per_1k"] == {"web_search": 10} and listed["large"]["option_multipliers"] == {"speed": {"fast": 2}}
    assert "hosted_tool_per_1k" not in listed["big"] and "option_multipliers" not in listed["big"]
    from conftest import ADMIN_KEY

    shown = (await client.get("/v1/admin/config", headers=auth(ADMIN_KEY))).json()  # what the Models page draws
    price = next(m for m in shown["models"] if m["name"] == "large")["routes"][0]["price"]
    assert price["hosted_tool_per_1k"] == {"web_search": 10} and price["option_multipliers"] == {"speed": {"fast": 2}}
