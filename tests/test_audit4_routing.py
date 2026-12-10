"""After the fourth audit (structured output #67, SCIM #71): capability filters decide over models that can run, a failed
price list never lowers a capability, strict mode is claimed only where OpenAI documents it, Claude gets a schema it
takes, OpenRouter isn't over-constrained, and SCIM group reads honour the URN form and ``attributes=``."""

import json
import time

import httpx
import pytest
from conftest import auth, last_row

from meritorder import catalog
from meritorder.backends.base import Backend
from meritorder.config import BackendConfig, Config, ModelConfig, Price, Route
from meritorder.formats.translate import JSON_SCHEMA_INSTRUCTION, anthropic_to_openai_request, claude_schema, openai_to_anthropic_request, strict_schema
from meritorder.live_prices import keep_unfetched
from meritorder.proxy import Gateway
from meritorder.router import Candidate

STRICT = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"], "additionalProperties": False}
SCHEMA = {"type": "json_schema", "json_schema": {"name": "place", "schema": STRICT, "strict": True}}
PNG = "data:image/png;base64,iVBORw0KGgo="


def chat(model="auto", **kw):
    return {"model": model, "max_tokens": 20, "messages": [{"role": "user", "content": "what is the capital of France?"}], **kw}


# ------------------------------------------------------------------ F1: decide over the models that can run


def ghost(backend="not-enabled", model="g", **kw):
    return ModelConfig(name="ghost", quality={"coding": 5, "general": 5}, routes=[Route(backend=backend, model=model, price=Price(input=1, output=2))], **kw)


async def test_a_capable_model_with_no_live_route_doesnt_block_the_fallback(client, gateway):
    # big (level 5, live) gives no schema; small (level 3, live) does; ghost (level 5) does but its backend isn't enabled.
    gateway.cfg.model("big").structured_output = "none"
    gateway.cfg.model("small").structured_output = "schema"
    gateway.cfg.models.append(ghost(structured_output="schema"))
    h = {**auth(), "x-route-floor": "general:5"}
    r = await client.post("/v1/chat/completions", headers=h, json=chat())
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "big"  # without a schema: served
    r = await client.post("/v1/chat/completions", headers=h, json=chat(response_format=SCHEMA))
    assert r.status_code == 200, r.text
    assert r.headers["x-meritorder-model"] == "small"
    assert "big gives no JSON schema: using small" in (await last_row(gateway))["route_reason"]


async def test_a_capable_model_behind_an_open_breaker_doesnt_block_the_fallback(client, gateway):
    gateway.cfg.model("big").structured_output = "none"
    gateway.cfg.model("small").structured_output = "schema"
    gateway.cfg.models.append(ghost("mock-anthropic", "g-1", structured_output="schema"))
    gateway.backends["mock-anthropic"]._open_until = time.time() + 60
    r = await client.post("/v1/chat/completions", headers={**auth(), "x-route-floor": "general:5"}, json=chat(response_format=SCHEMA))
    assert r.status_code == 200, r.text
    assert r.headers["x-meritorder-model"] == "small"


async def test_with_every_capable_model_down_it_is_an_outage_not_a_refusal(client, gateway):
    gateway.cfg.model("small").structured_output = "none"
    gateway.cfg.model("big").structured_output = "schema"
    gateway.backends["mock-anthropic"]._open_until = time.time() + 60
    r = await client.post("/v1/chat/completions", headers=auth(), json=chat(response_format=SCHEMA))
    assert r.status_code == 503, r.text  # big gives it and is only down: retry later, not "can't"


async def test_the_image_filter_also_decides_over_models_that_can_run(client, gateway):
    gateway.cfg.model("big").inputs = ["text"]
    gateway.cfg.model("small").inputs = ["text", "image"]
    gateway.cfg.models.append(ghost(inputs=["text", "image"]))
    body = {"model": "auto", "max_tokens": 20,
            "messages": [{"role": "user", "content": [{"type": "text", "text": "what's this?"}, {"type": "image_url", "image_url": {"url": PNG}}]}]}
    r = await client.post("/v1/chat/completions", headers={**auth(), "x-route-floor": "general:5"}, json=body)
    assert r.status_code == 200, r.text
    assert r.headers["x-meritorder-model"] == "small"


async def test_the_refusal_says_known_to_and_may(client, gateway):
    gateway.cfg.model("small").structured_output = "none"
    gateway.cfg.models.append(ModelConfig(name="sure", quality={"general": 2}, structured_output="schema",
                                          routes=[Route(backend="mock-openai", model="s-1", price=Price(input=1, output=2))]))
    r = await client.post("/v1/chat/completions", headers=auth(), json=chat(model="small", response_format=SCHEMA))
    assert r.status_code == 400
    assert "models known to: sure" in r.text and "models that may (their lists don't say): big" in r.text


# ------------------------------------------------------------------ F2: a list that failed never lowers a capability

OR_PRICE = {"prompt": "0.000001", "completion": "0.000002"}
LITELLM = {"openai/m-1": {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6, "litellm_provider": "openai", "mode": "chat",
                          "supports_response_schema": True, "supports_function_calling": True, "supports_vision": True}}


def test_a_failed_litellm_fetch_doesnt_lower_what_a_model_can_do(cfg, monkeypatch):
    cfg.backends.append(BackendConfig(name="or", kind="api", format="openai", base_url="https://openrouter.ai/api/v1"))
    cfg.backends.append(BackendConfig(name="direct", kind="api", format="openai", base_url="https://api.example.com/v1",
                                      price_source="litellm", price_prefix="openai/"))
    cfg.models.append(ModelConfig(name="m", quality={"general": 3}, routes=[Route(backend="direct", model="m-1"), Route(backend="or", model="x/m")]))
    listed = {"data": [{"id": "x/m", "pricing": OR_PRICE, "supported_parameters": ["response_format"],
                        "architecture": {"input_modalities": ["text"]}}]}  # JSON mode only, no tools, text only
    old = catalog.refresh_prices(cfg, catalog=listed, write=False, litellm=LITELLM)[3]
    assert old["structured_output"]["m"] == "schema" and old["tools"]["m"] is True and "image" in old["inputs"]["m"]

    def down():
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(catalog, "fetch_litellm", down)
    new = catalog.refresh_prices(cfg, catalog=listed, write=False)[3]
    assert new["sources"]["litellm"]["ok"] is False and new["structured_output"]["m"] == "json"  # what OpenRouter alone says
    assert "direct:m-1" in keep_unfetched(cfg, old, new)
    assert new["structured_output"]["m"] == "schema" and new["tools"]["m"] is True and "image" in new["inputs"]["m"]
    # With both lists answering, a lower answer stands.
    again = catalog.refresh_prices(cfg, catalog=listed, write=False, litellm={})[3]
    keep_unfetched(cfg, old, again)
    assert again["structured_output"]["m"] == "json" and again["tools"]["m"] is False


# ------------------------------------------------------------------ F3: strict only where OpenAI's guide says it's taken

CLOSED = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"], "additionalProperties": False}


@pytest.mark.parametrize("schema", [
    {"type": "object", "properties": {"x": {"allOf": [CLOSED]}}, "required": ["x"], "additionalProperties": False},
    {"type": "array", "items": CLOSED},
    {"anyOf": [CLOSED, {**CLOSED, "properties": {"b": {"type": "string"}}, "required": ["b"]}]},
    {"type": "object", "properties": {"x": {"oneOf": [{"type": "object", "properties": {"q": {"type": "string"}}}]}},
     "required": ["x"], "additionalProperties": False},
    {"type": "object", "properties": {"x": {"type": ["object", "null"]}}, "required": ["x"], "additionalProperties": False},
    {**CLOSED, "properties": {"a": {"type": "string", "minLength": 2}}},  # a keyword the guide doesn't list
    {**CLOSED, "$schema": "https://json-schema.org/draft/2020-12/schema"},
    {**CLOSED, "properties": {"a": {"type": "string", "format": "uri"}}},  # a format it doesn't list
], ids=["allOf", "root-array", "root-anyOf", "open-object-under-oneOf", "open-nullable-object", "minLength", "schema-uri", "format-uri"])
def test_strict_is_not_claimed_for_a_schema_openai_strict_refuses(schema):
    assert strict_schema(schema) is False
    body = {"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}],
            "output_config": {"format": {"type": "json_schema", "schema": schema}}}
    assert anthropic_to_openai_request(body)["response_format"]["json_schema"]["strict"] is False


def test_strict_is_claimed_for_what_the_guide_lists():
    nullable = {"type": ["object", "null"], "properties": {"q": {"type": "string"}}, "required": ["q"], "additionalProperties": False}
    schema = {"type": "object", "additionalProperties": False, "required": ["a", "n", "tags", "x", "child"],
              "properties": {"a": {"type": "string", "format": "date", "description": "when"},
                             "n": {"type": ["integer", "null"], "minimum": 0},
                             "tags": {"type": "array", "items": {"type": "string", "enum": ["p", "q"]}, "maxItems": 3},
                             "x": nullable,
                             "child": {"anyOf": [{"$ref": "#/$defs/leaf"}, {"type": "null"}]}},
              "$defs": {"leaf": CLOSED}}
    assert strict_schema(schema) is True


# ------------------------------------------------------------------ R3: a schema Claude takes, else asked for in words


def test_a_non_strict_chat_schema_is_closed_for_claude():
    open_schema = {"type": "object", "properties": {"city": {"type": "string"}, "pin": {"type": "object", "properties": {"x": {"type": "number"}}}},
                   "required": ["city"]}
    up = openai_to_anthropic_request(chat(response_format={"type": "json_schema", "json_schema": {"name": "p", "schema": open_schema}}), 1000, "claude-x")
    sent = up["output_config"]["format"]["schema"]
    assert sent["additionalProperties"] is False and sent["properties"]["pin"]["additionalProperties"] is False
    assert sent["properties"]["city"] == {"type": "string"} and "system" not in up
    assert "additionalProperties" not in open_schema  # the client's own schema is left as it was


@pytest.mark.parametrize("schema", [
    {**STRICT, "properties": {"n": {"type": "integer", "minimum": 1}}, "required": ["n"]},  # numerical constraints
    {"type": "object", "properties": {"x": {"oneOf": [{"type": "string"}, {"type": "integer"}]}}, "required": ["x"]},
    {"type": "object", "additionalProperties": {"type": "string"}},  # a map: open, keys not listed
    {"type": "object"},  # any object: closed, Claude could only answer {}
    {"type": "object", "properties": {"n": {"$ref": "#/$defs/n"}}, "$defs": {"n": {"type": "object", "properties": {"k": {"$ref": "#/$defs/n"}}}}},
    {"type": "object", "properties": {f"p{i}": {"type": "string"} for i in range(30)}},  # 30 optional parameters, over 24
], ids=["minimum", "oneOf", "map", "any-object", "recursive", "too-many-optional"])
def test_a_schema_claude_refuses_is_asked_for_in_words(schema):
    up = openai_to_anthropic_request(chat(response_format={"type": "json_schema", "json_schema": {"name": "p", "schema": schema}}), 1000, "claude-x")
    assert "format" not in (up.get("output_config") or {})
    text = up["system"][-1]["text"]
    assert text.startswith(JSON_SCHEMA_INSTRUCTION) and json.loads(text.split("\n", 1)[1]) == schema


def test_claude_schema_keeps_what_claude_takes():
    defs = {"type": "object", "properties": {"n": {"$ref": "#/$defs/n"}}, "required": ["n"], "$defs": {"n": {"type": "string", "format": "uri"}},
            "$schema": "https://json-schema.org/draft/2020-12/schema"}
    assert claude_schema(defs) == {"type": "object", "properties": {"n": {"$ref": "#/$defs/n"}}, "required": ["n"],
                                   "$defs": {"n": {"type": "string", "format": "uri"}}, "additionalProperties": False}
    assert claude_schema(STRICT) == STRICT


# ------------------------------------------------------------------ R1: OpenRouter's require_parameters


def candidate(fmt: str, base_url: str, **backend):
    bc = BackendConfig(name="b", format=fmt, kind="api", base_url=base_url, **backend)
    m = ModelConfig(name="m", max_output_tokens=1000, context_window=100_000, effort_levels=["low", "medium", "high"],
                    routes=[Route(backend="b", model="m-1", price=Price(input=1, output=2))])
    gw = Gateway(Config(backends=[bc], models=[m]), None, None, {}, None, None)
    return gw, Candidate(model=m, route=m.routes[0], backend=Backend(bc), cost=0, warm=False, quality=5)


def test_with_require_parameters_the_gateway_adds_no_reasoning_effort_of_its_own():
    gw, cand = candidate("openai", "https://openrouter.ai/api/v1")
    body = {"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}], "output_config": {"effort": "high"}}
    up, _ = gw.build_upstream(body, "anthropic", cand, "s")
    assert up["reasoning"] == {"effort": "high"} and "provider" not in up  # no schema: the effort is carried over as before
    with_schema = {**body, "output_config": {"effort": "high", "format": {"type": "json_schema", "schema": STRICT}}}
    up, _ = gw.build_upstream(with_schema, "anthropic", cand, "s")
    assert up["provider"] == {"require_parameters": True} and "reasoning" not in up and "reasoning_effort" not in up
    # The client's own reasoning stays: its choice.
    up, _ = gw.build_upstream(chat(model="m", response_format=SCHEMA, reasoning={"effort": "low"}), "openai", cand, "s")
    assert up["provider"] == {"require_parameters": True} and up["reasoning"] == {"effort": "low"}


def test_openrouter_is_known_in_either_format_and_behind_another_host():
    body = {"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}],
            "output_config": {"format": {"type": "json_schema", "schema": STRICT}}}
    gw, cand = candidate("anthropic", "https://openrouter.ai/api")
    assert gw.build_upstream(body, "anthropic", cand, "s")[0]["provider"] == {"require_parameters": True}
    gw, cand = candidate("openai", "https://llm-proxy.example.com/v1", price_source="openrouter")
    assert gw.build_upstream(chat(model="m", response_format=SCHEMA), "openai", cand, "s")[0]["provider"] == {"require_parameters": True}
    gw, cand = candidate("anthropic", "https://api.anthropic.com")
    assert "provider" not in gw.build_upstream(body, "anthropic", cand, "s")[0]


# ------------------------------------------------------------------ F4: SCIM group reads

SCIM_TOKEN = "scim-secret"
SCIM = {"authorization": f"Bearer {SCIM_TOKEN}", "content-type": "application/scim+json"}
URN = "urn:ietf:params:scim:schemas:core:2.0:Group:members"


async def scim_group(client, monkeypatch):
    monkeypatch.setenv("MERITORDER_SCIM_TOKEN", SCIM_TOKEN)
    r = await client.post("/scim/v2/Groups", headers=SCIM, json={"displayName": "g", "members": [{"value": "u1"}, {"value": "u2"}]})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def test_scim_the_urn_form_and_sub_attributes_leave_members_out(client, gateway, monkeypatch):
    gid = await scim_group(client, monkeypatch)
    for excluded in (URN, f" {URN.upper()} ", "members.value", "displayName,Members"):
        listed = (await client.get("/scim/v2/Groups", headers=SCIM, params={"excludedAttributes": excluded})).json()["Resources"][0]
        one = (await client.get(f"/scim/v2/Groups/{gid}", headers=SCIM, params={"excludedAttributes": excluded})).json()
        assert "members" not in listed and "members" not in one, excluded
    assert len((await client.get(f"/scim/v2/Groups/{gid}", headers=SCIM)).json()["members"]) == 2


async def test_scim_attributes_returns_members_only_when_named(client, gateway, monkeypatch):
    gid = await scim_group(client, monkeypatch)
    one = (await client.get(f"/scim/v2/Groups/{gid}", headers=SCIM, params={"attributes": "displayName"})).json()
    assert "members" not in one and one["displayName"] == "g"
    for asked in ("displayName,members", "members.value", URN):
        one = (await client.get(f"/scim/v2/Groups/{gid}", headers=SCIM, params={"attributes": asked})).json()
        assert len(one["members"]) == 2, asked
    listed = (await client.get("/scim/v2/Groups", headers=SCIM, params={"attributes": "displayName"})).json()["Resources"][0]
    assert "members" not in listed


# ------------------------------------------------------------------ mocks never meet a level when a real model exists
async def test_a_mock_rated_above_every_real_model_never_takes_a_tier(client, gateway):
    # small is on a real backend now; big (level 5) stays a mock. A level-5 request goes to the best real model, not the mock.
    gateway.backends["mock-openai"].kind = "openai"
    r = await client.post("/v1/chat/completions", headers={**auth(), "x-route-floor": "general:5"}, json=chat())
    assert r.status_code == 200, r.text
    assert r.headers["x-meritorder-model"] == "small"
    assert "no model meets the floor" in (await last_row(gateway))["route_reason"]


async def test_with_only_mocks_they_still_route(client, gateway):
    r = await client.post("/v1/chat/completions", headers={**auth(), "x-route-floor": "general:5"}, json=chat())
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "big"
