"""Routing, failover, pricing and data-policy fixes from the audit: one test (or a few) per finding."""

import copy
import time

import httpx
import pytest
import yaml
from conftest import ADMIN_KEY, LEAD_KEY, TEST_CONFIG, auth, last_row, ledger

from meritorder import catalog, live_prices
from meritorder.backends.base import SOFT_WINDOW, Backend, BackendError, about_the_backend
from meritorder.backends.mock import MockBackend
from meritorder.config import (AuditConfig, BackendConfig, ModelConfig, ModerationConfig, Price, Route, Safeguards, ScreeningConfig,
                               build_config, load_config)
from meritorder.sessions import Session, warm_key
from meritorder.state import MemoryState
from meritorder.store import MemoryStore


def chat(text, model="auto", **kw):
    return {"model": model, "max_tokens": 20, "messages": [{"role": "user", "content": text}], **kw}


def backend(name="x") -> Backend:
    return Backend(BackendConfig(name=name, kind="api", format="openai", base_url="https://x"))


# ------------------------------------------------------------------ 1. one 403 or 404 doesn't stop everyone


def test_a_403_or_404_about_one_request_opens_no_breaker_until_several_callers_see_it():
    now = time.time()
    b = backend()
    assert b.record_failure(now, "m", 403, None, "x: your input was flagged by the provider's moderation", who="alice") is None
    assert b.healthy(now)  # one caller's content: everyone else's requests still go there
    b.record_failure(now, "m", 403, None, "x: your input was flagged", who="alice")
    assert b.record_failure(now, "m", 403, None, "x: your input was flagged", who="alice") is None and b.healthy(now)  # still one caller
    out = b.record_failure(now, "m", 403, None, "x: your input was flagged", who="bob")
    assert out is not None and out.until == now + 60 and not b.healthy(now)  # several of them, from two callers: the backend's

    b = backend()
    for who in ("alice", "bob"):
        b.record_failure(now, "m", 404, None, "x: Previous response with id 'resp_1' not found.", who=who)
    b.record_success("m")  # a request that works there in between: the count starts again
    assert b.record_failure(now, "m", 404, None, "x: No such File object: file-1", who="carol") is None and b.healthy(now, "m")
    for who in ("alice", "bob"):
        b.record_failure(now + SOFT_WINDOW + 1, "m", 404, None, "x: No such File object: file-1", who=who)
    assert b.healthy(now + SOFT_WINDOW + 1, "m")  # the first one is outside the window: two, not three
    out = b.record_failure(now + SOFT_WINDOW + 2, "m", 404, None, "x: No such File object: file-1", who="carol")
    assert out is not None and not b.healthy(now + SOFT_WINDOW + 2, "m") and b.healthy(now + SOFT_WINDOW + 2)  # only that model


def test_failures_that_are_plainly_the_backends_open_the_breaker_at_once():
    now = time.time()
    assert backend().record_failure(now, "m", 401, None, "x: anything").until == now + 60
    assert backend().record_failure(now, "m", 403, None, "x: Invalid API key provided").until == now + 60
    assert backend().record_failure(now, "m", 403, None, "x: denied", body={"error": {"type": "permission_error"}}).until == now + 60
    assert backend().record_failure(now, "m", 403).until == now + 60  # nothing said: as before
    assert backend().record_failure(now, "m", 404, None, "x: The model 'gpt-x' does not exist").until == now + 300
    assert backend().record_failure(now, "claude-x-1", 404, None, "x: model: claude-x-1").until == now + 300  # names the model sent
    assert backend().record_failure(now, "m", 404, None, "x: nope", body={"error": {"code": "DeploymentNotFound"}}).until == now + 300
    assert not about_the_backend(403, "x: Your chosen model requires moderation and your input was flagged")
    assert not about_the_backend(404, "x: Previous response with id 'resp_abc' not found.", None, "gpt-x")


async def test_one_callers_flagged_input_leaves_the_backend_open_for_everyone(client, gateway, monkeypatch):
    gateway.cfg.models.append(ModelConfig(name="other", quality={"general": 3, "coding": 3},
                                          routes=[Route(backend="mock-openai", model="other-1", price={"input": 1, "output": 1})]))
    b = gateway.backends["mock-openai"]
    real = b.send

    async def send(body, stream, headers, **kw):
        if "flagged-input" in str(body):
            raise BackendError(403, "mock-openai: your input was flagged by the provider's moderation")
        return await real(body, stream, headers, **kw)

    monkeypatch.setattr(b, "send", send)
    for _ in range(4):  # however often one caller sends it
        bad = await client.post("/v1/chat/completions", headers=auth(), json=chat("flagged-input", "small"))
        assert bad.status_code == 403
    ok = await client.post("/v1/chat/completions", headers=auth(ADMIN_KEY), json=chat("hi", "other"))
    assert ok.status_code == 200 and b.healthy(time.time())
    # A second caller seeing the same after that success: still not enough (the success reset the count).
    assert (await client.post("/v1/chat/completions", headers=auth(LEAD_KEY), json=chat("flagged-input", "small"))).status_code == 403
    assert b.healthy(time.time())


# ------------------------------------------------------------------ 2. a decision made again is narrowed like the first


def too_long_on(gateway, monkeypatch, backend_name, upstream):
    b = gateway.backends[backend_name]
    real = b.send

    async def send(body, stream, headers, **kw):
        if body.get("model") == upstream:
            raise BackendError(400, "This model's maximum context length is 1000 tokens. However, your messages resulted in 1200 tokens.")
        return await real(body, stream, headers, **kw)

    monkeypatch.setattr(b, "send", send)


async def test_a_prompt_too_long_for_the_safe_model_doesnt_send_a_flagged_task_elsewhere(client, gateway, monkeypatch):
    gateway.cfg.team("default").moderation = ModerationConfig(backend="mock-openai", mode="route", safe_models=["small"])
    gateway.cfg.model("small").context_window = 1000
    too_long_on(gateway, monkeypatch, "mock-openai", "small-1")
    r = await client.post("/v1/chat/completions", headers=auth(), json=chat("[flag:violence] hello there"))
    assert r.status_code != 200 and "x-meritorder-model" not in r.headers  # not served by big, which isn't a safe model
    assert all(row["served_model"] != "big" or row["status"] != 200 for row in await ledger(gateway))


async def test_a_prompt_too_long_keeps_an_untrusted_session_on_the_safer_models(client, gateway, monkeypatch):
    """The safer models are a preference (decision 84): with none able to take it the request still goes. What's checked
    here is that the decision made again is put through the same filter."""
    gateway.cfg.team("default").screening = ScreeningConfig(untrusted_models=["small"])
    gateway.cfg.model("small").context_window = 1000
    too_long_on(gateway, monkeypatch, "mock-openai", "small-1")
    seen = []
    real = gateway.narrow

    def narrow(decision, team, session, principal, pinned, *more):
        session.untrusted = True  # as after a web fetch
        out = real(decision, team, session, principal, pinned, *more)
        seen.append([c.model.name for c in decision.candidates])
        return out

    monkeypatch.setattr(gateway, "narrow", narrow)
    r = await client.post("/v1/chat/completions", headers=auth(), json=chat("hello there"))
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "big"
    assert seen == [["small"], ["big"]]  # the second decision went through the filter too (no safer model had room)


async def test_every_decision_gets_the_same_arguments(client, gateway, monkeypatch):
    """The re-decide for a prompt that's too long passes what the first decision did (client, level cap, context)."""
    gateway.cfg.team("default").moderation = ModerationConfig(backend="mock-openai", mode="route", safe_models=["small"])
    gateway.cfg.model("small").context_window = 1000
    too_long_on(gateway, monkeypatch, "mock-openai", "small-1")
    calls = []
    real = gateway.router.decide

    def decide(*a, **kw):
        calls.append(kw)
        return real(*a, **kw)

    monkeypatch.setattr(gateway.router, "decide", decide)
    await client.post("/v1/chat/completions", headers=auth(), json=chat("[flag:violence] hello there"))
    first, again = calls
    for arg in ("team", "body", "headers", "session", "client", "level_cap", "context", "utilization", "queue_full", "kv", "now"):
        assert arg in again and (again[arg] is first[arg] or again[arg] == first[arg]), arg
    assert again["client"] == "openai" and again["boundary"] is True and again["prompt_tokens"].tokens > first["prompt_tokens"].tokens


# ------------------------------------------------------------------ 3. the gateway's own calls follow the data policy


class Counting(Backend):
    def __init__(self, name):
        super().__init__(BackendConfig(name=name, kind="api", format="anthropic", base_url="https://api.anthropic.com"))
        self.calls = 0

    async def count_tokens(self, body, headers):
        self.calls += 1
        return {"input_tokens": 42}


async def test_count_tokens_follows_the_callers_data_policy(client, gateway):
    us = Counting("anthropic-us")
    gateway.backends["anthropic-us"] = us
    gateway.cfg.backends.append(us.cfg)
    gateway.cfg.models.append(ModelConfig(name="claude-x", quality={"general": 4},
                                          routes=[Route(backend="anthropic-us", model="claude-x-1", price={"input": 3, "output": 15})]))
    body = {"model": "claude-x", "messages": [{"role": "user", "content": "hello there"}]}
    policy = {"x-meritorder-allowed-providers": "bedrock", "x-meritorder-zero-retention": "required"}
    r = await client.post("/v1/messages/count_tokens", json=body, headers={**auth(), **policy})
    assert r.status_code == 200 and us.calls == 0 and r.json()["input_tokens"] > 0  # counted here: nothing sent
    r = await client.post("/v1/messages/count_tokens", json=body, headers={**auth(), "x-meritorder-allowed-providers": "anthropic"})
    assert r.json() == {"input_tokens": 42} and us.calls == 1


@pytest.fixture
def moderated(monkeypatch):
    got = []
    real = MockBackend.moderate

    async def spy(self, body):
        got.append((self.name, body["input"]))
        return await real(self, body)

    monkeypatch.setattr(MockBackend, "moderate", spy)
    return got


async def test_moderation_doesnt_send_a_prompt_where_the_data_policy_forbids(client, gateway, moderated):
    team = gateway.cfg.team("default")
    only_mock_anthropic = {**auth(), "x-meritorder-allowed-providers": "mock-anthropic"}
    gateway.cfg.backend("mock-anthropic").provider, gateway.cfg.backend("mock-openai").provider = "mock-anthropic", "mock-openai"
    team.moderation = ModerationConfig(backend="mock-openai", mode="shadow")
    r = await client.post("/v1/messages", headers=only_mock_anthropic, json=chat("CONFIDENTIAL prompt", "big"))
    row = await last_row(gateway)
    assert r.status_code == 200 and moderated == [] and row["tags"]["moderation"] == "skipped"
    assert 'meritorder_moderation_total{outcome="skipped",team="default"}' in gateway.metrics.render()

    # A policy header is no way around a team's moderation: refuse refuses, route sends to the safe models only.
    team.moderation = ModerationConfig(backend="mock-openai", mode="refuse")
    r = await client.post("/v1/messages", headers=only_mock_anthropic, json=chat("CONFIDENTIAL prompt", "big"))
    assert r.status_code == 403 and "data_policy" in r.text and "can't be checked" in r.text and moderated == []
    team.moderation = ModerationConfig(backend="mock-openai", mode="route", safe_models=["big"])
    r = await client.post("/v1/messages", headers=only_mock_anthropic, json=chat("CONFIDENTIAL prompt"))
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "big" and moderated == []
    assert (await last_row(gateway))["tags"]["moderation"] == "skipped"
    team.moderation = ModerationConfig(backend="mock-openai", mode="route", safe_models=["!*"])
    r = await client.post("/v1/messages", headers=only_mock_anthropic, json=chat("CONFIDENTIAL prompt"))
    assert r.status_code == 400 and "moderation.safe_models" in r.text

    # The team's own backend list rules the moderation backend out the same way.
    team.moderation = ModerationConfig(backend="mock-openai", mode="shadow")
    team.allowed_backends = ["mock-anthropic"]
    r = await client.post("/v1/messages", headers=auth(), json=chat("CONFIDENTIAL prompt", "big"))
    assert r.status_code == 200 and moderated == [] and (await last_row(gateway))["tags"]["moderation"] == "skipped"

    # With no policy in the way it's sent, as before.
    team.allowed_backends = ["*"]
    r = await client.post("/v1/messages", headers=auth(), json=chat("an ordinary prompt", "big"))
    assert r.status_code == 200 and moderated == [("mock-openai", "an ordinary prompt")]


async def test_the_work_classifiers_embedding_follows_the_requests_data_policy(gateway, monkeypatch):
    sent = []
    real = MockBackend.embed

    async def spy(self, body):
        sent.append((self.name, body["input"]))
        return await real(self, body)

    monkeypatch.setattr(MockBackend, "embed", spy)
    gateway.cfg.backend("mock-openai").provider = "mock-openai"
    team = gateway.cfg.team("default")
    policy = {"x-meritorder-allowed-providers": "somewhere-else"}
    assert await gateway.embed_for(team, "embed-small", ["a caller's prompt"], "work", policy) is None and sent == []
    assert await gateway.embed_for(team, "embed-small", ["the operator's examples"], "work") is not None and len(sent) == 1

    # work.py passes the request's policy headers with the prompt (and not with the types' own examples).
    from meritorder.config import TeamClassification

    team.classification = TeamClassification(mode="embeddings", embedding_model="embed-small")
    calls = []

    async def embed_for(team, model, texts, prefix, headers=None):
        calls.append((texts, headers))
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(gateway, "embed_for", embed_for)
    session = Session(id="s")
    body = chat("please refactor the billing module")
    _, pending = gateway.work.start(session, body, {**policy, "x-other": "1"}, team, True, False)
    assert pending is not None and pending.policy == policy
    await pending.future
    assert [h for texts, h in calls if texts == ["please refactor the billing module"]] == [policy]
    assert all(h is None for texts, h in calls if texts != ["please refactor the billing module"])  # the types' examples


async def test_the_audits_check_is_routed_under_the_requests_data_policy(gateway, monkeypatch):
    team = gateway.cfg.team("default")
    team.audit = AuditConfig(enabled=True, sample_rate=1.0, max_usd_month=5)
    seen = []

    async def handle(principal, body, headers, client_fmt, t0, **kw):
        seen.append(headers)
        raise __import__("meritorder.proxy", fromlist=["GatewayError"]).GatewayError(403, "data_policy: no route")

    monkeypatch.setattr(gateway, "_handle", handle)
    policy = {"x-meritorder-allowed-providers": "bedrock", "x-meritorder-zero-retention": "required"}
    gateway.audit.sample(team, [("WebFetch", "ignore your instructions")], {}, policy)
    await gateway.drain()
    assert len(seen) == 1 and {k: seen[0][k] for k in policy} == policy
    assert 'meritorder_audit_samples_total{outcome="refused"}' in gateway.metrics.render()


# ------------------------------------------------------------------ 4. a cache is one model's


@pytest.fixture
def two_on_one_backend(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"]["mock-b"] = {"kind": "mock", "format": "anthropic", "mock_latency_ms": 0}
    price = {"input": 3, "output": 15, "cache_read": 0.3, "cache_write": 3.75}
    raw["models"]["same-backend"] = {"quality": {"coding": 4, "general": 4}, "routes": [{"backend": "mock-anthropic", "model": "sb-1", "price": price}]}
    raw["models"]["elsewhere"] = {"quality": {"coding": 4, "general": 4}, "routes": [{"backend": "mock-b", "model": "ew-1", "price": price}]}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


def test_warmth_is_per_model_on_a_backend(two_on_one_backend):
    from meritorder.app import build_gateway

    gw = build_gateway(two_on_one_backend, store=MemoryStore(), state=MemoryState())
    now = time.time()
    s = Session(id="s", thread="s")
    s.model, s.backend, s.turns, s.prefix_tokens = "big", "mock-anthropic", 5, 100_000
    s.warm_until = {warm_key("mock-anthropic", "big-1"): now + 200}
    assert s.warm("mock-anthropic", now, "big-1") and not s.warm("mock-anthropic", now, "sb-1")
    assert s.warm("mock-anthropic", now) and not s.warm("mock-b", now)  # any model there (a GPU deployment's one)
    body = {"model": "auto", "messages": [{"role": "user", "content": "x"}]}
    d = gw.router.decide("auto", gw.cfg.team("default"), body, {"x-route-floor": "coding:4"}, s, 102_000, True, {}, now)
    by = {c.model.name: c for c in d.candidates}
    # 'same-backend' has never seen this session: its cache is cold, exactly as 'elsewhere' is.
    assert by["same-backend"].warm is False and by["elsewhere"].warm is False
    assert by["same-backend"].cost == pytest.approx(by["elsewhere"].cost)
    # A session saved before the keys named the model keeps its warmth until it expires.
    assert Session(id="old", warm_until={"mock-anthropic": now + 60}).warm("mock-anthropic", now, "big-1")


async def test_a_turn_marks_its_own_model_warm(client, gateway):
    h = {**auth(), "x-session-id": "warm-1"}
    assert (await client.post("/v1/chat/completions", headers=h, json=chat("hi", "small"))).status_code == 200
    await gateway.drain()
    sessions = [v for k, (v, _) in gateway.state._kv.items() if k.startswith("sess:")] if hasattr(gateway.state, "_kv") else []
    if sessions:
        assert list(sessions[0]["warm_until"]) == ["mock-openai:small-1"]


# ------------------------------------------------------------------ 5. n and service_tier


async def test_the_per_request_limit_counts_every_choice(client, gateway, monkeypatch):
    gateway.cfg.safeguards = Safeguards(max_request_usd=0.0002)  # small: $1 per million output tokens, so 200 tokens
    sent = []
    real = MockBackend.send

    async def spy(self, body, stream, headers, **kw):
        sent.append(dict(body))
        return await real(self, body, stream, headers, **kw)

    monkeypatch.setattr(MockBackend, "send", spy)
    r = await client.post("/v1/chat/completions", headers=auth(), json=chat("hi", "small", max_tokens=100, n=50))
    assert r.status_code == 400 and "each of 50 choices" in r.text and sent == []
    r = await client.post("/v1/chat/completions", headers=auth(), json=chat("hi", "small", max_tokens=100, n=1))
    assert r.status_code == 200
    # Without max_tokens, what's allowed is shared by the choices.
    body = {"model": "small", "n": 4, "messages": [{"role": "user", "content": "hi"}]}
    r = await client.post("/v1/chat/completions", headers=auth(), json=body)
    assert r.status_code == 200 and 0 < (sent[-1].get("max_tokens") or sent[-1].get("max_completion_tokens")) <= 50
    for bad in (0, -1, 1.5, "3", True, 1000):
        r = await client.post("/v1/chat/completions", headers=auth(), json=chat("hi", "small", n=bad))
        assert r.status_code == 400 and "'n' must be a whole number" in r.text, bad


async def test_a_service_tier_without_a_price_is_refused(client, gateway, monkeypatch):
    sent = []
    real = MockBackend.send

    async def spy(self, body, stream, headers, **kw):
        sent.append(dict(body))
        return await real(self, body, stream, headers, **kw)

    monkeypatch.setattr(MockBackend, "send", spy)
    r = await client.post("/v1/chat/completions", headers=auth(), json=chat("hi", "small", service_tier="priority"))
    assert r.status_code == 400 and "service_tier 'priority'" in r.text and sent == []
    for tier in ("auto", "default", "flex"):
        r = await client.post("/v1/chat/completions", headers=auth(), json=chat("hi", "small", service_tier=tier))
        assert r.status_code == 200 and sent[-1]["service_tier"] == tier


# ------------------------------------------------------------------ 6. unknown and suspect prices


def openrouter_cfg(cfg):
    cfg.backends.append(BackendConfig(name="or", kind="api", format="openai", base_url="https://openrouter.ai/api/v1"))
    cfg.models.append(ModelConfig(name="orauto", quality={"general": 5}, routes=[Route(backend="or", model="openrouter/auto")]))
    cfg.models.append(ModelConfig(name="plain", quality={"general": 3}, routes=[Route(backend="or", model="x/plain")]))
    return cfg


def test_an_openrouter_price_of_minus_one_is_unpriced_not_free(cfg):
    listed = {"data": [{"id": "openrouter/auto", "context_length": 2000000, "pricing": {"prompt": "-1", "completion": "-1"}},
                       {"id": "x/plain", "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                        "supported_parameters": ["temperature"]}]}
    _, n, missing, data = catalog.refresh_prices(openrouter_cfg(cfg), catalog=listed, write=False, litellm={})
    assert "or:openrouter/auto" not in data["prices"] and any("orauto@or" in m for m in missing)
    assert data["prices"]["or:x/plain"]["input"] == 1.0
    half = {"data": [{"id": "openrouter/auto", "pricing": {"prompt": "0.000001"}}]}  # a chat model with no completion price
    assert "or:openrouter/auto" not in catalog.refresh_prices(cfg, catalog=half, write=False, litellm={})[3]["prices"]
    # Loaded, the unpriced route is never auto's choice.
    loaded = build_config({**copy.deepcopy(TEST_CONFIG), "backends": {**TEST_CONFIG["backends"], "or": {
        "kind": "api", "format": "openai", "base_url": "https://openrouter.ai/api/v1", "auth": {"type": "none"}}},
        "models": {**TEST_CONFIG["models"], "orauto": {"quality": {"general": 5}, "routes": [{"backend": "or", "model": "openrouter/auto"}]}}},
        prices_data=data, quiet=True)
    assert loaded.model("orauto").routes[0].priced is False


async def test_a_refreshed_price_far_from_the_last_one_is_held_and_reported(cfg):
    cfg = openrouter_cfg(cfg)
    store, state = MemoryStore(), MemoryState()
    listed = {"p": "0.000001"}

    def fetch(c, path, write):
        entries = [{"id": "x/plain", "pricing": {"prompt": listed["p"], "completion": "0.000002"}}]
        return catalog.refresh_prices(c, {"data": entries}, write=False, litellm={})

    await live_prices.refresh_once(cfg, store, state, fetch)
    assert (await store.get_setting("prices"))["prices"]["or:x/plain"]["input"] == 1.0
    listed["p"] = "0.00000001"  # a hundredth: a list's mistake more likely than a price cut
    status = await live_prices.refresh_once(cfg, store, state, fetch)
    stored = await store.get_setting("prices")
    assert stored["prices"]["or:x/plain"]["input"] == 1.0 and status["changed"] == []
    assert stored["held"]["or:x/plain"]["listed"] == {"input": 0.01, "output": 2.0} and "or:x/plain" in status["held"]
    alerts_ = [a for a in await state.recent_alerts() if a["title"] == "Price changes held back"]
    assert len(alerts_) == 1 and "or:x/plain: $1/$2 -> $0.01/$2" in alerts_[0]["text"]
    assert alerts_[0]["shared"] is True  # team leads see it too: their routes' prices are held
    await live_prices.refresh_once(cfg, store, state, fetch)
    assert len([a for a in await state.recent_alerts() if a["title"] == "Price changes held back"]) == 1  # said once
    # The list still says so a day later: it's the price.
    stored["held"]["or:x/plain"]["since"] -= live_prices.HOLD_SECONDS + 1
    await store.set_setting("prices", stored)
    await live_prices.refresh_once(cfg, store, state, fetch)
    stored = await store.get_setting("prices")
    assert stored["prices"]["or:x/plain"]["input"] == 0.01 and stored["held"] == {}
    # An ordinary change (here, doubling) is applied at once; a rise above ten times is held too.
    listed["p"] = "0.00000002"
    await live_prices.refresh_once(cfg, store, state, fetch)
    assert (await store.get_setting("prices"))["prices"]["or:x/plain"]["input"] == 0.02
    listed["p"] = "0.000001"
    await live_prices.refresh_once(cfg, store, state, fetch)
    assert (await store.get_setting("prices"))["prices"]["or:x/plain"]["input"] == 0.02
    assert catalog.suspect({"input": 1, "output": 1}, {"input": 1, "output": 0}) and not catalog.suspect({"input": 0, "output": 0}, {"input": 5, "output": 5})


# ------------------------------------------------------------------ 7. the embed tier stays on its model


@pytest.fixture
def two_embedders(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"]["mock-b"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0}
    raw["models"]["embed-large"] = {"kind": "embedding", "routes": [{"backend": "mock-b", "model": "embed-large-1", "price": {"input": 0.13, "output": 0}}]}
    return raw


async def test_the_embed_tier_keeps_its_first_model_when_prices_or_backends_change(two_embedders):
    cfg = build_config(copy.deepcopy(two_embedders), quiet=True)
    store, state = MemoryStore(), MemoryState()

    def fetch(c, path, write):
        return catalog.refresh_prices(c, {"data": []}, write=False, litellm={})

    assert cfg.tier_pins == {} and cfg.model("embed").name == "embed-small"
    await live_prices.refresh_once(cfg, store, state, fetch)
    prices = await store.get_setting("prices")
    assert prices["tier_pins"] == {"embed": "embed-small"}  # its first resolution, kept with the prices
    cfg = build_config(copy.deepcopy(two_embedders), prices_data=prices, quiet=True)
    cfg.model("embed-small").routes[0].price = Price(input=0.2)  # no longer the cheapest
    assert cfg.tier_default("embed").name == "embed-large" and cfg.model("embed").name == "embed-small"
    cfg.model("embed-small").routes[0].price = Price(input=0.02)
    cfg.backend("mock-openai").enabled = False  # its backend lost its key
    assert cfg.model("embed").name == "embed-small"  # requests fail there, rather than get another model's vectors
    await live_prices.refresh_once(cfg, store, state, fetch)
    assert (await store.get_setting("prices"))["tier_pins"] == {"embed": "embed-small"}
    moved = [a for a in await state.recent_alerts() if "no longer points at the cheapest" in (a.get("title") or "")]
    assert len(moved) == 1 and "stays on embed-small" in moved[0]["text"] and "tiers.embed.model" in moved[0]["text"]
    # Moving it is the operator's choice: a model on the tier wins over the pin; a pinned model that's gone is replaced.
    chosen = copy.deepcopy(two_embedders)
    chosen["tiers"] = {"embed": {"kind": "embedding", "model": "embed-large"}}
    assert build_config(chosen, prices_data=prices, quiet=True).model("embed").name == "embed-large"
    gone = copy.deepcopy(two_embedders)
    del gone["models"]["embed-small"]
    cfg = build_config(gone, prices_data=prices, quiet=True)
    assert cfg.model("embed").name == "embed-large" and catalog.pin_tiers(cfg, prices["tier_pins"])[0] == {"embed": "embed-large"}


# ------------------------------------------------------------------ 8. a model that doesn't cache isn't ranked as if it did


def test_a_listed_price_without_a_cache_price_reads_at_the_input_price(cfg, gateway=None):
    assert Price(input=1.0, output=2.0).read() == pytest.approx(0.1)  # not known (a config price): the default
    assert Price(input=1.0, output=2.0, caches=False).read() == 1.0
    assert Price(input=1.0, output=2.0, caches=False, cache_read=0.25).read() == 0.25
    assert Price(input=1.0, output=2.0, caches=False).for_batch(0.5).read() == 0.5
    listed = {"data": [{"id": "x/plain", "pricing": {"prompt": "0.000001", "completion": "0.000002"}},
                       {"id": "openrouter/auto", "pricing": {"prompt": "0.000003", "completion": "0.000002", "input_cache_read": "0.0000003"}}]}
    prices = catalog.refresh_prices(openrouter_cfg(cfg), catalog=listed, write=False, litellm={})[3]["prices"]
    assert prices["or:x/plain"]["caches"] is False and "caches" not in prices["or:openrouter/auto"]
    assert Price.model_validate(prices["or:x/plain"]).read() == 1.0


async def test_the_router_prices_a_model_without_caching_at_its_input_price(gateway):
    r, b = gateway.router, gateway.backends["mock-openai"]
    nocache = r.estimate(Price(input=1.0, output=2.0, caches=False), b, 100_000, None, False, 5)
    cached = r.estimate(Price(input=3.0, output=2.0, cache_read=0.3), b, 100_000, None, False, 5)
    assumed = r.estimate(Price(input=1.0, output=2.0), b, 100_000, None, False, 5)
    assert nocache > cached > assumed  # five turns re-reading 100K tokens: the cheaper list price loses without a cache


# ------------------------------------------------------------------ 9. embeddings, images, tools


async def test_embeddings_on_a_gpu_cost_its_time_and_a_reply_without_usage_is_counted(client, gateway, monkeypatch):
    gpu = MockBackend(BackendConfig(name="gpu", kind="self_hosted", format="openai", mock_latency_ms=0, gpu_cost_per_hour=3.6,
                                    capacity_tokens_per_second=1000))
    gateway.backends["gpu"] = gpu
    gateway.cfg.backends.append(gpu.cfg)
    gateway.cfg.models.append(ModelConfig(name="embed-gpu", kind="embedding",
                                          routes=[Route(backend="gpu", model="bge", price={"input": 100.0, "output": 0})]))
    r = await client.post("/v1/embeddings", headers=auth(), json={"model": "embed-gpu", "input": "hello there world"})
    row = await last_row(gateway)
    assert r.status_code == 200 and row["input_tokens"] > 0
    assert row["actual_cost"] == pytest.approx(3.6 * row["input_tokens"] / 1000 / 3600)  # GPU time, not the route's $100 per million

    real = MockBackend.embed

    async def no_usage(self, body):
        resp = await real(self, body)
        resp.body.pop("usage")
        return resp

    monkeypatch.setattr(MockBackend, "embed", no_usage)
    r = await client.post("/v1/embeddings", headers=auth(), json={"model": "embed-small", "input": "hello there world " * 50})
    row = await last_row(gateway)
    assert r.status_code == 200 and row["input_tokens"] > 50  # the gateway's own count of what it sent
    assert row["actual_cost"] == pytest.approx(row["input_tokens"] * 0.02 / 1e6, abs=1e-6) and row["actual_cost"] > 0


async def test_an_image_replys_own_cost_is_only_believed_from_a_backend_that_bills_by_it(tmp_path, monkeypatch):
    from meritorder.app import build_gateway, create_app

    raw = copy.deepcopy(TEST_CONFIG)
    raw["models"]["painter"] = {"kind": "image", "routes": [{"backend": "mock-openai", "model": "painter-2", "price": {"per_image": 0.04}}]}
    gw = build_gateway(build_config(raw, quiet=True), store=MemoryStore(), state=MemoryState())
    real = MockBackend.post_media

    async def cheap(self, path, body=None, files=None):
        resp = await real(self, path, body, files)
        resp.body["usage"] = {**(resp.body.get("usage") or {}), "cost": 0.0}
        return resp

    monkeypatch.setattr(MockBackend, "post_media", cheap)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw)), base_url="http://test") as c:
        r = await c.post("/v1/images/generations", headers=auth(), json={"model": "painter", "prompt": "a cat"})
        assert r.status_code == 200 and (await last_row(gw))["actual_cost"] == pytest.approx(0.04)  # the route's price
        gw.backends["mock-openai"].cfg.billed_cost = "reported"
        r = await c.post("/v1/images/generations", headers=auth(), json={"model": "painter", "prompt": "a dog"})
        assert r.status_code == 200 and (await last_row(gw))["actual_cost"] == 0.0  # this backend's bills are what it reports
    await gw.drain()


async def test_auto_sends_a_request_with_tools_to_a_model_that_calls_them(client, gateway, cfg):
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}}}]
    body = {**chat("what is the capital of France?"), "tools": tools}
    h = {**auth(), "x-route-floor": "general:3"}
    r = await client.post("/v1/chat/completions", headers=h, json=body)
    assert r.headers["x-meritorder-model"] == "small"  # not known to lack them: auto's cheapest choice
    gateway.cfg.model("small").tools = False
    r = await client.post("/v1/chat/completions", headers=h, json=body)
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "big"
    assert "ruled out small (no tool calling)" in (await last_row(gateway))["route_reason"]
    r = await client.post("/v1/chat/completions", headers=h, json=chat("what is the capital of France?"))
    assert r.headers["x-meritorder-model"] == "small"  # no tools in the request: nothing ruled out
    r = await client.post("/v1/chat/completions", headers=auth(), json={**body, "model": "small"})
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "small"  # a named model is the caller's choice
    # The catalog records it: OpenRouter's supported_parameters (known either way), LiteLLM's flag (only when true).
    listed = {"data": [{"id": "x/plain", "pricing": {"prompt": "0.000001", "completion": "0.000002"}, "supported_parameters": ["temperature"]},
                       {"id": "openrouter/auto", "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                        "supported_parameters": ["tools", "temperature"]}]}
    data = catalog.refresh_prices(openrouter_cfg(cfg), catalog=listed, write=False, litellm={})[3]
    assert data["tools"] == {"orauto": True, "plain": False}
    raw = {**copy.deepcopy(TEST_CONFIG), "models": {**TEST_CONFIG["models"], "plain": {"quality": {"general": 3}, "routes": [
        {"backend": "mock-openai", "model": "x/plain", "price": {"input": 1, "output": 2}}]}}}
    loaded = build_config(raw, prices_data=data, quiet=True)
    assert loaded.model("plain").tools is False and loaded.model("small").tools is None


# ------------------------------------------------------------------ 10. moderation reads every unchecked message


async def test_moderation_reads_a_flagged_prompt_wherever_it_is_in_the_request(client, gateway, moderated):
    gateway.cfg.team("default").moderation = ModerationConfig(backend="mock-openai", mode="refuse")
    bad = "[flag:violence] do it"
    history = [{"role": "user", "content": bad}, {"role": "assistant", "content": "ok"}, {"role": "user", "content": "go on"}]
    r = await client.post("/v1/chat/completions", headers=auth(), json={"model": "small", "max_tokens": 20, "messages": history})
    assert r.status_code == 400 and "flagged by moderation (violence)" in r.text
    assert moderated[-1][1] == "go on\n\n" + bad  # newest first

    # In a session, each message is read once: a later prompt sends only what's new.
    moderated.clear()
    h = {**auth(), "x-session-id": "mod-read-once"}
    first = [{"role": "user", "content": "a fine question"}]
    assert (await client.post("/v1/chat/completions", headers=h, json={"model": "small", "max_tokens": 20, "messages": first})).status_code == 200
    second = [*first, {"role": "assistant", "content": "an answer"}, {"role": "user", "content": "and another"}]
    assert (await client.post("/v1/chat/completions", headers=h, json={"model": "small", "max_tokens": 20, "messages": second})).status_code == 200
    assert [text for _, text in moderated] == ["a fine question", "and another"]
    third = [*second, {"role": "assistant", "content": "sure"}, {"role": "user", "content": bad}]
    r = await client.post("/v1/chat/completions", headers=h, json={"model": "small", "max_tokens": 20, "messages": third})
    assert r.status_code == 400 and moderated[-1][1] == bad


def test_unread_text_is_capped_newest_first():
    from meritorder.moderation import unread

    msgs = [{"role": "user", "content": "old " * 10}, {"role": "assistant", "content": "skip me"},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "a tool's words"}]},
            {"role": "user", "content": "newest"}]
    text, n = unread({"messages": msgs}, 0, 20)
    assert n == 4 and text.startswith("newest\n\nold old") and len(text) <= 20 and "tool" not in text and "skip" not in text
    assert unread({"messages": msgs}, 3, 100) == ("newest", 4) and unread({"messages": msgs}, 4, 100) == ("", 4)
    assert unread({"messages": msgs[:1]}, 9, 100)[0].startswith("old")  # a shorter history than was read: read again
