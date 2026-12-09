"""Structured output as a declared chat capability: routing filters on it, a model that can't give it is refused by name,
and every format carries the schema to the backend."""

import copy

from conftest import TEST_CONFIG, auth, last_row

from meritorder import catalog
from meritorder.backends.base import Backend
from meritorder.capabilities import structured_asked
from meritorder.config import BackendConfig, Config, ModelConfig, Price, Route, build_config
from meritorder.formats.gemini_upstream import chat_to_gemini_request
from meritorder.formats.responses import responses_to_chat
from meritorder.formats.responses_upstream import chat_to_responses_request
from meritorder.formats.translate import (JSON_OBJECT_INSTRUCTION, anthropic_to_openai_request, modern_output_format,
                                          openai_to_anthropic_request, strict_schema)
from meritorder.proxy import Gateway
from meritorder.router import Candidate

STRICT = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"], "additionalProperties": False}
LOOSE = {"type": "object", "properties": {"city": {"type": "string"}, "note": {"type": "string"}}, "required": ["city"],
         "additionalProperties": False}
SCHEMA = {"type": "json_schema", "json_schema": {"name": "place", "schema": STRICT, "strict": True}}


def chat(text="what is the capital of France?", model="auto", **kw):
    return {"model": model, "max_tokens": 20, "messages": [{"role": "user", "content": text}], **kw}


# ------------------------------------------------------------------ what a request asks for


def test_what_each_client_format_asks_for():
    assert structured_asked(chat(response_format=SCHEMA)) == "schema"
    assert structured_asked(chat(response_format={"type": "json_object"})) == "json"
    assert structured_asked(chat(response_format={"type": "json_schema", "json_schema": {"name": "x"}})) == "json"  # no schema given
    assert structured_asked(chat(response_format={"type": "text"})) is None and structured_asked(chat()) is None
    assert structured_asked({"output_config": {"format": {"type": "json_schema", "schema": STRICT}}}) == "schema"
    assert structured_asked({"output_format": {"type": "json_schema", "schema": STRICT}}) == "schema"  # deprecated, still read
    assert structured_asked({"output_config": {"effort": "low"}}) is None
    responses = responses_to_chat({"model": "auto", "input": "hi", "text": {"format": {"type": "json_schema", "name": "p", "schema": STRICT}}})
    assert structured_asked(responses) == "schema"
    assert structured_asked(responses_to_chat({"model": "auto", "input": "hi", "text": {"format": {"type": "json_object"}}})) == "json"


# ------------------------------------------------------------------ routing


async def test_auto_rules_out_a_model_known_not_to_take_a_schema(client, gateway):
    h = {**auth(), "x-route-floor": "general:3"}
    r = await client.post("/v1/chat/completions", headers=h, json=chat(response_format=SCHEMA))
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "small"  # unknown is never ruled out
    gateway.cfg.model("small").structured_output = "none"
    r = await client.post("/v1/chat/completions", headers=h, json=chat(response_format=SCHEMA))
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "big"
    assert "ruled out small (no JSON schema)" in (await last_row(gateway))["route_reason"]
    r = await client.post("/v1/chat/completions", headers=h, json=chat())
    assert r.headers["x-meritorder-model"] == "small"  # no schema asked for: nothing ruled out


async def test_json_mode_is_less_than_a_schema(client, gateway):
    h = {**auth(), "x-route-floor": "general:3"}
    gateway.cfg.model("small").structured_output = "json"
    r = await client.post("/v1/chat/completions", headers=h, json=chat(response_format={"type": "json_object"}))
    assert r.headers["x-meritorder-model"] == "small"  # JSON mode is what it gives
    r = await client.post("/v1/chat/completions", headers=h, json=chat(response_format=SCHEMA))
    assert r.headers["x-meritorder-model"] == "big"  # a schema isn't


async def test_auto_goes_past_the_level_for_a_model_that_gives_it(client, gateway):
    gateway.cfg.model("big").structured_output = "none"
    gateway.cfg.model("small").structured_output = "schema"
    r = await client.post("/v1/chat/completions", headers={**auth(), "x-route-floor": "general:5"}, json=chat(response_format=SCHEMA))
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "small"  # only big is at level 5, and it can't
    assert "big gives no JSON schema: using small" in (await last_row(gateway))["route_reason"]


async def test_a_schema_no_model_gives_is_refused_by_name(client, gateway):
    gateway.cfg.model("big").structured_output = "none"
    gateway.cfg.model("small").structured_output = "json"
    r = await client.post("/v1/chat/completions", headers=auth(), json=chat(response_format=SCHEMA))
    assert r.status_code == 400 and "a JSON schema for the reply" in r.text and "no model this team may use is known to" in r.text
    # Anthropic's format too, asked of Claude's API.
    body = {"model": "auto", "max_tokens": 20, "messages": [{"role": "user", "content": "hi"}],
            "output_config": {"format": {"type": "json_schema", "schema": STRICT}}}
    r = await client.post("/v1/messages", headers=auth(), json=body)
    assert r.status_code == 400 and "output_config.format" in r.text


async def test_a_named_model_that_cant_is_refused_naming_the_ones_that_can(client, gateway):
    gateway.cfg.model("small").structured_output = "none"
    r = await client.post("/v1/chat/completions", headers=auth(), json=chat(model="small", response_format=SCHEMA))
    assert r.status_code == 400
    assert "small doesn't take a JSON schema for the reply" in r.text and "models that may (their lists don't say): big" in r.text
    r = await client.post("/v1/chat/completions", headers=auth(), json=chat(model="small"))
    assert r.status_code == 200  # nothing asked of it that it lacks
    gateway.cfg.model("small").structured_output = None
    r = await client.post("/v1/chat/completions", headers=auth(), json=chat(model="small", response_format=SCHEMA))
    assert r.status_code == 200  # not known either way: the caller's choice


async def test_the_capability_is_listed(client, gateway):
    gateway.cfg.model("small").structured_output = "json"
    models = {m["id"]: m for m in (await client.get("/v1/models", headers=auth())).json()["data"]}
    assert models["small"]["structured_output"] == "json" and "structured_output" not in models["big"]
    caps = (await client.get("/v1/capabilities", headers=auth())).json()["capabilities"]["structured_output"]
    assert caps["models"] == {"small": "json"} and set(caps["levels"]) == {"schema", "json", "none"}


# ------------------------------------------------------------------ the catalog


def test_the_catalog_records_it_from_openrouter_and_litellm(cfg):
    cfg.backends.append(BackendConfig(name="or", kind="api", format="openai", base_url="https://openrouter.ai/api/v1"))
    for name, mid in (("a", "x/a"), ("b", "x/b"), ("c", "x/c")):
        cfg.models.append(ModelConfig(name=name, quality={"general": 3}, routes=[Route(backend="or", model=mid)]))
    price = {"prompt": "0.000001", "completion": "0.000002"}
    listed = {"data": [{"id": "x/a", "pricing": price, "supported_parameters": ["structured_outputs", "response_format"]},
                       {"id": "x/b", "pricing": price, "supported_parameters": ["response_format", "tools"]},
                       {"id": "x/c", "pricing": price, "supported_parameters": ["tools"]}]}
    data = catalog.refresh_prices(cfg, catalog=listed, write=False, litellm={})[3]
    assert data["structured_output"] == {"a": "schema", "b": "json", "c": "none"}
    raw = {**copy.deepcopy(TEST_CONFIG), "models": {**TEST_CONFIG["models"],
                                                    "c": {"quality": {"general": 3}, "routes": [{"backend": "mock-openai", "model": "x/c",
                                                                                                "price": {"input": 1, "output": 2}}]},
                                                    "b": {"quality": {"general": 3}, "structured_output": "schema", "routes": [
                                                        {"backend": "mock-openai", "model": "x/b", "price": {"input": 1, "output": 2}}]}}}
    loaded = build_config(raw, prices_data=data, quiet=True)
    assert loaded.model("c").structured_output == "none" and loaded.model("small").structured_output is None
    assert loaded.model("b").structured_output == "schema"  # the config's own wins


def test_the_shipped_chat_models_say_what_they_give():
    from meritorder.config import load_config

    cfg = load_config("config/meritorder.yaml")
    for name in ("claude-opus", "claude-haiku", "gpt-terra", "gemini-carbon", "grok", "qwen3-coder-next", "gpt-oss-20b"):
        assert cfg.model(name).structured_output == "schema", name


# ------------------------------------------------------------------ translation, each way


def test_a_chat_schema_reaches_claude_as_output_config_format():
    up = openai_to_anthropic_request(chat(response_format=SCHEMA), 1000, "claude-x")
    assert up["output_config"]["format"] == {"type": "json_schema", "schema": STRICT}
    assert not any(JSON_OBJECT_INSTRUCTION in b["text"] for b in up.get("system") or [])
    # JSON mode, or a json_schema that gives no schema (dropped before): asked for in words, Claude has no JSON mode.
    for rf in ({"type": "json_object"}, {"type": "json_schema", "json_schema": {"name": "x"}}):
        up = openai_to_anthropic_request(chat(response_format=rf), 1000, "claude-x")
        assert "format" not in (up.get("output_config") or {}) and up["system"][-1]["text"] == JSON_OBJECT_INSTRUCTION


def test_an_anthropic_schema_reaches_chat_completions_strict_where_openai_takes_it():
    body = {"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
    up = anthropic_to_openai_request({**body, "output_config": {"format": {"type": "json_schema", "schema": STRICT}}})
    assert up["response_format"] == {"type": "json_schema", "json_schema": {"name": "output", "schema": STRICT, "strict": True}}
    up = anthropic_to_openai_request({**body, "output_config": {"format": {"type": "json_schema", "schema": LOOSE}}})
    assert up["response_format"]["json_schema"]["strict"] is False  # an optional property: strict mode would refuse it
    # The deprecated top-level output_format was dropped before.
    up = anthropic_to_openai_request({**body, "output_format": {"type": "json_schema", "schema": STRICT}})
    assert up["response_format"]["json_schema"]["schema"] == STRICT


def test_strict_schema():
    assert strict_schema(STRICT) and not strict_schema(LOOSE)
    assert not strict_schema({"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]})  # open object
    nested = {**STRICT, "properties": {"city": {"type": "array", "items": {"type": "object", "properties": {"x": {"type": "integer"}}}}}}
    assert not strict_schema(nested)


def test_the_deprecated_output_format_goes_to_claude_as_output_config():
    up = modern_output_format({"model": "m", "output_format": {"type": "json_schema", "schema": STRICT}, "output_config": {"effort": "low"}})
    assert "output_format" not in up and up["output_config"] == {"effort": "low", "format": {"type": "json_schema", "schema": STRICT}}
    assert modern_output_format({"model": "m"}) == {"model": "m"}


def test_a_schema_reaches_the_responses_api_and_gemini():
    up = chat_to_responses_request(chat(response_format=SCHEMA))
    assert up["text"]["format"] == {"type": "json_schema", "name": "place", "schema": STRICT, "strict": True}
    # A json_schema that gives no schema is JSON mode, not an empty schema.
    assert chat_to_responses_request(chat(response_format={"type": "json_schema", "json_schema": {"name": "x"}}))["text"]["format"] == {"type": "json_object"}
    gen = chat_to_gemini_request(chat(response_format=SCHEMA))["generationConfig"]
    assert gen["responseMimeType"] == "application/json" and gen["responseJsonSchema"] == STRICT
    # An Anthropic client's schema, through Chat Completions, to Gemini's own API.
    a = anthropic_to_openai_request({"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}],
                                     "output_config": {"format": {"type": "json_schema", "schema": STRICT}}})
    assert chat_to_gemini_request(a)["generationConfig"]["responseJsonSchema"] == STRICT


def candidate(fmt: str, base_url: str):
    bc = BackendConfig(name="b", format=fmt, kind="api", base_url=base_url)
    m = ModelConfig(name="m", max_output_tokens=1000, context_window=100_000, routes=[Route(backend="b", model="m-1", price=Price(input=1, output=2))])
    gw = Gateway(Config(backends=[bc], models=[m]), None, None, {}, None, None)
    return gw, Candidate(model=m, route=m.routes[0], backend=Backend(bc), cost=0, warm=False, quality=5)


def test_openrouter_is_told_to_use_only_providers_that_take_the_schema():
    gw, cand = candidate("openai", "https://openrouter.ai/api/v1")
    up, _ = gw.build_upstream(chat(response_format=SCHEMA), "openai", cand, "s")
    assert up["provider"] == {"require_parameters": True} and up["response_format"] == SCHEMA
    up, _ = gw.build_upstream(chat(response_format=SCHEMA, provider={"require_parameters": False, "order": ["x"]}), "openai", cand, "s")
    assert up["provider"] == {"require_parameters": False, "order": ["x"]}  # the client's own choice stands
    assert "provider" not in gw.build_upstream(chat(), "openai", cand, "s")[0]
    gw, cand = candidate("openai", "https://api.openai.com/v1")
    assert "provider" not in gw.build_upstream(chat(response_format=SCHEMA), "openai", cand, "s")[0]


def test_an_anthropic_client_on_claude_gets_output_config_for_output_format():
    gw, cand = candidate("anthropic", "https://api.anthropic.com")
    body = {"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}],
            "output_format": {"type": "json_schema", "schema": STRICT}}
    up, _ = gw.build_upstream(body, "anthropic", cand, "s")
    assert "output_format" not in up and up["output_config"]["format"] == {"type": "json_schema", "schema": STRICT}
