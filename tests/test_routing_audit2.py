"""The second routing audit's fixes: the breaker's count of 403s and 404s that may be about one request, the price hold,
and a routing decision narrowed to nothing. (Its MCP and moderation fixes are tested in test_mcp_hardening.py and
test_moderation.py.)"""

import copy
import json
import time

import httpx
import pytest
import yaml
from conftest import TEST_CONFIG, auth
from test_exploration import chat as explore_chat
from test_exploration import shadow_gw  # noqa: F401 (a fixture)
from test_http_backend import Upstream, openai_cfg, wire
from test_routing_audit import openrouter_cfg

from meritorder import catalog, cli, live_prices
from meritorder.backends.base import SOFT_IN_A_ROW, Backend, BackendError, about_the_backend
from meritorder.backends.mock import MockBackend
from meritorder.config import BackendConfig, ModelConfig, Price, Route, load_config
from meritorder.live_prices import HOLD_SECONDS, hold_suspect
from meritorder.state import MemoryState
from meritorder.store import MemoryStore

SOFT = "x: your input was flagged by the provider's moderation"
DISABLED = "x: This organization has been disabled."


def backend(name="x") -> Backend:
    return Backend(BackendConfig(name=name, kind="api", format="openai", base_url="https://x"))


def chat(text, model="auto", **kw):
    return {"model": model, "max_tokens": 20, "messages": [{"role": "user", "content": text}], **kw}


# ------------------------------------------------------------------ 1. a failure with no caller named isn't another caller


def test_a_failure_with_no_caller_named_is_not_a_second_caller():
    now, b = time.time(), backend()
    assert b.record_failure(now, "m", 403, None, SOFT, who="alice") is None
    assert b.record_failure(now, "m", 403, None, SOFT, who="alice") is None
    assert b.record_failure(now, "m", 403, None, SOFT, who=None) is None and b.healthy(now)  # alice again, nobody said so
    assert b.record_failure(now, "m", 403, None, SOFT, who="") is None and b.healthy(now)
    assert b.record_failure(now, "m", 403, None, SOFT, who="bob") is not None and not b.healthy(now)  # a second caller does


@pytest.fixture
def media_cfg(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["models"]["pic"] = {"kind": "image", "routes": [{"backend": "mock-openai", "model": "pic-1", "price": {"per_image": 0.04}}]}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


@pytest.fixture
def cfg(request, tmp_path):
    if "media_cfg" in request.fixturenames:
        return request.getfixturevalue("media_cfg")
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(TEST_CONFIG))
    return load_config(path)


async def test_a_media_request_that_fails_is_counted_under_its_caller(media_cfg, client, gateway, monkeypatch):
    """media.py counted its failures with no caller, which was a caller of its own: one person's flagged chat prompts and
    one flagged image prompt made "two callers", and the backend stopped for everyone."""
    b = gateway.backends["mock-openai"]
    real = b.send

    async def send(body, stream, headers, **kw):
        if "flagged-input" in str(body):
            raise BackendError(403, "mock-openai: your input was flagged by the provider's moderation")
        return await real(body, stream, headers, **kw)

    async def post_media(self, path, body=None, files=None):
        raise BackendError(403, "mock-openai: your input was flagged by the provider's moderation")

    who = []
    record = b.record_failure

    def spy(*a, **kw):
        who.append(a[6] if len(a) > 6 else kw.get("who"))
        return record(*a, **kw)

    monkeypatch.setattr(b, "send", send)
    monkeypatch.setattr(b, "record_failure", spy)
    monkeypatch.setattr(MockBackend, "post_media", post_media)
    for _ in range(2):
        assert (await client.post("/v1/chat/completions", headers=auth(), json=chat("flagged-input", "small"))).status_code == 403
    r = await client.post("/v1/images/generations", headers=auth(), json={"model": "pic", "prompt": "a cat"})
    assert r.status_code == 403
    assert who == ["alice", "alice", "alice"] and b.healthy(time.time())


# ------------------------------------------------------------------ 2. one caller: enough of them in a row open the breaker


def test_with_one_caller_enough_failures_in_a_row_open_the_breaker():
    """A revoked key answered 403 in words the gateway doesn't know never opened the breaker (and never alerted) where
    one key or one person makes every request."""
    now, b = time.time(), backend()
    outs = [b.record_failure(now + i, "m", 403, None, DISABLED, who="svc") for i in range(SOFT_IN_A_ROW)]
    assert outs[:-1] == [None] * (SOFT_IN_A_ROW - 1) and outs[-1] is not None and outs[-1].until == now + SOFT_IN_A_ROW - 1 + 60
    assert not b.healthy(now + SOFT_IN_A_ROW)
    # A success between them starts the count again; for a 404, a success on that model.
    b = backend()
    for i in range(SOFT_IN_A_ROW - 1):
        b.record_failure(now, "m", 404, None, "x: No such File object: file-1", who="svc")
    b.record_success("other")  # another model working says nothing about this one's 404s
    b.record_success("m")
    for i in range(SOFT_IN_A_ROW - 1):
        assert b.record_failure(now, "m", 404, None, "x: No such File object: file-1", who="svc") is None
    out = b.record_failure(now, "m", 404, None, "x: No such File object: file-1", who="svc")
    assert out is not None and not b.healthy(now, "m") and b.healthy(now)  # the model, not the backend
    assert out.until == now + 60  # a minute, for a 404 too: it may be one caller's doing (not a missing model's 5 minutes)
    # 0: only several callers open it.
    b = backend()
    assert not any(b.record_failure(now + i, "m", 403, None, DISABLED, who="svc", in_a_row=0) for i in range(200))


def test_an_in_a_row_opening_is_a_minute_every_time_and_takes_a_whole_run_again():
    """The run wasn't reset when the breaker opened: once it was tried again, each single 404 from the one caller opened
    it again, for 10 minutes, then 20, then an hour."""
    said = "File file_abc was not found."
    for status, model in ((404, "m"), (403, None)):
        b, t = backend(), 1000.0
        outs = [b.record_failure(t, "m", status, None, f"x: {said}", who="mallory", said=said) for _ in range(SOFT_IN_A_ROW)]
        assert outs[-1] is not None and outs[-1].until == t + 60
        for _ in range(3):
            t = outs[-1].until + 0.001  # the moment it's tried again
            assert b.healthy(t, "m")
            outs = [b.record_failure(t, "m", status, None, f"x: {said}", who="mallory", said=said) for _ in range(SOFT_IN_A_ROW)]
            assert outs[:-1] == [None] * (SOFT_IN_A_ROW - 1) and b.skipped(t, "m").until == t + 60  # no doubling
        assert b._failures == 0 and not b._model_failures  # nothing kept that would lengthen a real outage's wait


def test_several_callers_still_get_the_usual_waits():
    b, t = backend(), 1000.0
    said = "File file_abc was not found."
    outs = [b.record_failure(t, "m", 404, None, said, who=w, said=said) for w in ("a", "b", "a")]
    assert outs[-1] is not None and outs[-1].until == t + 300


async def test_the_number_in_a_row_is_a_setting(client, gateway, monkeypatch):
    gateway.cfg.routing.breaker_soft_failures = 2
    b = gateway.backends["mock-openai"]

    async def send(body, stream, headers, **kw):
        raise BackendError(403, "mock-openai: This organization has been disabled.")

    monkeypatch.setattr(b, "send", send)
    assert (await client.post("/v1/chat/completions", headers=auth(), json=chat("hi", "small"))).status_code == 403
    assert b.healthy(time.time())
    assert (await client.post("/v1/chat/completions", headers=auth(), json=chat("hi", "small"))).status_code == 403
    assert not b.healthy(time.time())
    await gateway.drain()
    assert any("mock-openai" in (a.get("text") or "") for a in await gateway.state.recent_alerts())  # and someone is told


# ------------------------------------------------------------------ 3. a 403 or 404 with nothing in it is the backend's


@pytest.mark.parametrize("status, body", [(403, b""), (404, b""), (403, b"  \n")])
async def test_a_403_or_404_with_no_message_is_the_backends(status, body):
    """Decision 92 said so, but the error always read "<backend>: upstream error" by the time it was classified."""
    with pytest.raises(BackendError) as e:
        await wire(openai_cfg(), Upstream(httpx.Response(status, content=body))).send({"model": "m", "messages": []}, False, {})
    assert e.value.said == "" and e.value.message == "up: upstream error"
    out = backend("up").record_failure(1000.0, "m", status, None, e.value.message, e.value.body, who="alice", said=e.value.said)
    assert out is not None and out.message == "up: upstream error"


async def test_whose_fault_is_read_from_the_providers_words_not_the_backends_name():
    with pytest.raises(BackendError) as e:
        await wire(BackendConfig(name="model-store", kind="api", format="openai", base_url="https://up.example/v1/"), Upstream(httpx.Response(404, json={"error": {"message": "No such File object: file-1"}}))).send(
            {"model": "m", "messages": []}, False, {})
    assert e.value.said == "No such File object: file-1" and e.value.message == "model-store: No such File object: file-1"
    assert about_the_backend(404, e.value.message, None, "m")  # the name alone reads as "model ... no such"
    b = backend("model-store")
    assert b.record_failure(1000.0, "m", 404, None, e.value.message, e.value.body, who="alice", said=e.value.said) is None
    assert b.healthy(1000.0, "m")
    # An error with no provider's words known (said None) is read from its message, as before.
    assert backend().record_failure(1000.0, "m", 403, None, "x: Invalid API key provided") is not None


# ------------------------------------------------------------------ 4. every price is checked, not only input and output


OLD = {"prices": {"b:m": {"input": 3.0, "output": 15.0, "source": "litellm"},
                  "b:ocr": {"input": 0.0, "output": 0.0, "per_page": 0.002, "source": "litellm"},
                  "b:img": {"input": 0.0, "output": 0.0, "per_image": 0.04, "source": "litellm"},
                  "b:c": {"input": 3.0, "output": 15.0, "cache_read": 0.3, "source": "litellm"}}}


def test_a_per_page_per_image_or_cache_price_that_collapses_is_held_too():
    data = {"prices": {"b:m": dict(OLD["prices"]["b:m"]),
                       "b:ocr": {"input": 0.0, "output": 0.0, "per_page": 0.000002, "source": "litellm"},  # a thousandth
                       "b:img": {"input": 0.0, "output": 0.0, "per_image": 0.00004, "source": "litellm"},
                       "b:c": {"input": 3.0, "output": 15.0, "cache_read": 0.0000003, "source": "litellm"}}}
    fresh = hold_suspect(copy.deepcopy(OLD), data, 1000.0)
    assert set(data["held"]) == {"b:ocr", "b:img", "b:c"}
    assert {k: v for k, v in data["prices"].items()} == OLD["prices"]  # the previous prices stay in use
    assert data["held"]["b:ocr"]["listed"] == {"input": 0.0, "output": 0.0, "per_page": 0.000002}  # what the list says
    assert "b:ocr: $0.002 a page -> $2e-06 a page (per_page)" in fresh and "b:c: $3/$15 -> $3/$15 (cache_read)" in fresh


@pytest.mark.parametrize("old, new, held", [
    ({"input": 3, "output": 15, "cache_write": 3.75}, {"input": 3, "output": 15, "cache_write": 375}, True),
    ({"per_second": 0.0001}, {"per_second": 0.1}, True),
    ({"per_character": 0.00001}, {"per_character": 0.0000001}, True),
    ({"per_query": 0.002}, {"per_query": 0.00002}, True),
    ({"input": 5, "output": 10, "image_output": 30}, {"input": 5, "output": 10, "image_output": 0.03}, True),
    ({"per_page": 0.002, "per_annotated_page": 0.02}, {"per_page": 0.002, "per_annotated_page": 0.00002}, True),
    ({"per_page": 0.002, "per_page_addons": {"formulas": 0.006}}, {"per_page": 0.002, "per_page_addons": {"formulas": 0.000006}}, True),
    # A unit price that's gone is a price of nothing; a cache price that's gone follows input again.
    ({"input": 0, "output": 0, "per_page": 0.002}, {"input": 0, "output": 0}, True),
    ({"input": 3, "output": 15, "cache_read": 0.3}, {"input": 3, "output": 15, "caches": False}, False),
    # Long prompts: a tier's prices against the tier's before, and a new tier against what such a prompt paid.
    ({"input": 3, "output": 15, "tiers": [{"above": 200_000, "input": 6, "output": 22.5}]},
     {"input": 3, "output": 15, "tiers": [{"above": 200_000, "input": 0.006, "output": 22.5}]}, True),
    ({"input": 3, "output": 15}, {"input": 3, "output": 15, "tiers": [{"above": 200_000, "input": 6, "output": 0.0225}]}, True),
    ({"input": 3, "output": 15}, {"input": 3, "output": 15, "tiers": [{"above": 200_000, "input": 6, "output": 22.5}]}, False),
    ({"input": 3, "output": 15, "tiers": [{"above": 200_000, "input": 6, "output": 22.5}]}, {"input": 3, "output": 15}, False),
    # Batch prices: against the batch prices before, or the live ones when the list has them for the first time.
    ({"input": 3, "output": 15, "batch": {"input": 1.5, "output": 7.5}}, {"input": 3, "output": 15, "batch": {"input": 0.0015, "output": 7.5}}, True),
    ({"input": 3, "output": 15}, {"input": 3, "output": 15, "batch": {"input": 1.5, "output": 0.0075}}, True),
    ({"input": 3, "output": 15}, {"input": 3, "output": 15, "batch": {"input": 1.5, "output": 7.5}}, False),
    ({"input": 3, "output": 15, "cache_read": 0.3, "source": "litellm"}, {"input": 6, "output": 20, "cache_read": 0.5, "source": "openrouter"}, False),
])
def test_which_price_changes_are_out_of_bounds(old, new, held):
    assert catalog.suspect(old, new) is held


# ------------------------------------------------------------------ 5. a hold outlives a refresh that hears nothing


async def test_a_hold_is_not_started_again_by_a_refresh_that_cant_fetch_the_list(cfg, monkeypatch):
    cfg = openrouter_cfg(cfg)
    store, state = MemoryStore(), MemoryState()
    listed: dict = {"p": "0.000001", "down": False}
    clock = [1_800_000_000.0]

    class Now:
        @staticmethod
        def now(tz=None):
            from datetime import datetime
            return datetime.fromtimestamp(clock[0], tz)

    monkeypatch.setattr(live_prices, "datetime", Now)

    def fetch(c, path, write):
        if listed["down"]:
            _, n, missing, data = catalog.refresh_prices(c, {"data": []}, write=False, litellm={})
            data["sources"]["openrouter"] = {"ok": False, "error": "HTTP 503"}
            return None, n, missing, data
        entries = [{"id": "x/plain", "pricing": {"prompt": listed["p"], "completion": "0.000002"}}]
        return catalog.refresh_prices(c, {"data": entries}, write=False, litellm={})

    async def stored():
        return await store.get_setting("prices")

    def held_alerts(alerts):
        return [a for a in alerts if a["title"] == "Price changes held back"]

    t0 = clock[0]
    await live_prices.refresh_once(cfg, store, state, fetch)
    listed["p"] = "0.00000001"  # a hundredth
    clock[0] = t0 + 60
    await live_prices.refresh_once(cfg, store, state, fetch)
    assert (await stored())["held"]["or:x/plain"]["since"] == t0 + 60
    # 23 hours on, one refresh can't fetch the list: the hold stays as it was, and so does the price in use.
    listed["down"], clock[0] = True, t0 + 23 * 3600
    await live_prices.refresh_once(cfg, store, state, fetch)
    s = await stored()
    assert s["held"]["or:x/plain"] == {"listed": {"input": 0.01, "output": 2.0}, "since": t0 + 60} and s["prices"]["or:x/plain"]["input"] == 1.0
    # The list is back and says nearly the same (a list's price can move a little): the same hold, not a new one.
    listed["down"], listed["p"], clock[0] = False, "0.000000011", t0 + 23.5 * 3600
    await live_prices.refresh_once(cfg, store, state, fetch)
    s = await stored()
    assert s["held"]["or:x/plain"] == {"listed": {"input": 0.011, "output": 2.0}, "since": t0 + 60}
    assert len(held_alerts(await state.recent_alerts())) == 1  # said once
    # A day after the list first said so, it's the price.
    clock[0] = t0 + 60 + HOLD_SECONDS + 1
    await live_prices.refresh_once(cfg, store, state, fetch)
    s = await stored()
    assert s["prices"]["or:x/plain"]["input"] == 0.011 and s["held"] == {}


def test_a_listed_price_that_jumps_again_starts_the_hold_again():
    old = {"prices": {"b:m": {"input": 3.0, "output": 15.0}}}
    data = {"prices": {"b:m": {"input": 0.2, "output": 1.0}}}
    assert hold_suspect(old, data, 1000.0) and data["held"]["b:m"]["since"] == 1000.0
    old = {"prices": data["prices"], "held": data["held"]}
    data = {"prices": {"b:m": {"input": 0.0002, "output": 0.001}}}  # a thousandth of what the list said an hour ago
    fresh = hold_suspect(old, data, 1000.0 + 3600)
    assert fresh == ["b:m: $3/$15 -> $0.0002/$0.001"] and data["held"]["b:m"]["since"] == 1000.0 + 3600
    old = {"prices": data["prices"], "held": data["held"]}
    data = {"prices": {"b:m": {"input": 0.0002, "output": 0.001}}}
    assert hold_suspect(old, data, 1000.0 + HOLD_SECONDS + 60) == [] and data["prices"]["b:m"]["input"] == 3.0  # a day from the second jump
    old = {"prices": data["prices"], "held": data["held"]}
    data = {"prices": {"b:m": {"input": 0.0002, "output": 0.001}}}
    hold_suspect(old, data, 1000.0 + 3600 + HOLD_SECONDS)
    assert data["prices"]["b:m"]["input"] == 0.0002 and data["held"] == {}
    # A list that goes back to the price in use ends the hold.
    old = {"prices": {"b:m": {"input": 3.0, "output": 15.0}}, "held": {"b:m": {"listed": {"input": 0.2, "output": 1.0}, "since": 1000.0}}}
    data = {"prices": {"b:m": {"input": 3.0, "output": 15.0}}}
    assert hold_suspect(old, data, 2000.0) == [] and data["held"] == {}


# ------------------------------------------------------------------ 6. the routes listing and `meritorder prices`


async def test_the_routes_listing_shows_no_cache_discount_where_there_is_none(client, gateway):
    gateway.cfg.model("small").routes[0].price = Price(input=0.2, output=1.0, caches=False)
    gateway.cfg.models.append(ModelConfig(name="other", quality={"general": 3, "coding": 3},
                                          routes=[Route(backend="mock-openai", model="other-1", price=Price(input=1, output=2))]))
    routes = (await client.get("/v1/routes", headers=auth())).json()["routes"]
    by_model = {m["model"]: m["routes"][0]["price_per_mtok"] for m in routes["cheap"]["candidates"]["general"]}
    assert by_model["small"]["cache_read"] == 0.2  # what cached input is charged: the input price
    assert by_model["other"]["cache_read"] == 0.1 and by_model["big"]["cache_read"] == 0.3


def test_the_prices_command_holds_and_keeps_prices_as_the_worker_does(cfg, monkeypatch, capsys):
    cfg = openrouter_cfg(cfg)
    listed = {"p": "0.000001"}

    def lists():
        return {"data": [{"id": "x/plain", "pricing": {"prompt": listed["p"], "completion": "0.000002"}}]}

    path, n, _, _ = catalog.refresh_prices(cfg, lists(), litellm={})
    assert n == 1 and json.loads(path.read_text())["prices"]["or:x/plain"]["input"] == 1.0
    # The list says a hundredth: the file keeps the price it had, and says what's held.
    listed["p"] = "0.00000001"
    catalog.refresh_prices(cfg, lists(), litellm={})
    written = json.loads(path.read_text())
    assert written["prices"]["or:x/plain"]["input"] == 1.0 and written["held"]["or:x/plain"]["listed"] == {"input": 0.01, "output": 2.0}
    # A list that can't be fetched: its routes keep their prices (they were left out, so unpriced), and the hold stays.
    monkeypatch.setattr(catalog.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("offline")))
    _, n, _, _ = catalog.refresh_prices(cfg, None)
    again = json.loads(path.read_text())
    assert n == 1 and again["prices"]["or:x/plain"]["input"] == 1.0 and again["held"] == written["held"]
    # A day after the list first said so, the command takes the price.
    again["held"]["or:x/plain"]["since"] -= HOLD_SECONDS + 1
    path.write_text(json.dumps(again))
    catalog.refresh_prices(cfg, lists(), litellm={})
    written = json.loads(path.read_text())
    assert written["prices"]["or:x/plain"]["input"] == 0.01 and written["held"] == {}

    # The command says what it held.
    listed["p"] = "0.000001"
    monkeypatch.setattr(cli, "load_config", lambda _: cfg, raising=False)
    monkeypatch.setattr("meritorder.config.load_config", lambda _: cfg)
    monkeypatch.setattr(catalog, "refresh_prices", lambda c, real=catalog.refresh_prices: real(c, lists(), litellm={}))
    monkeypatch.setattr("meritorder.quality_data.refresh_quality", lambda c, **kw: {"status": {"ok": False, "error": "not asked"}})
    cli.cmd_prices(type("Args", (), {"config": "unused"})())
    out = capsys.readouterr().out
    assert "Price changes held back" in out and "or:x/plain: $0.01/$2 kept; the list says $1/$2" in out


# ------------------------------------------------------------------ 7. a decision narrowed to nothing is an answer, not a crash


async def test_a_decision_made_again_and_narrowed_to_nothing_is_refused_in_words(shadow_gw, monkeypatch):  # noqa: F811
    """The per-request cost limit decides again when exploring is why nothing fits. If the team's rules then leave that
    decision no candidates, the request once reached an ``assert`` (a 500 with nothing in it)."""
    gw, client = shadow_gw
    gw.cfg.team("default").exploration.enabled = True
    gw.cfg.safeguards.max_request_usd = 0.005  # big's reply could cost more; small's can't
    gw.router.rand = lambda: 0.03  # up: coding:4, which only big meets
    real, calls = gw.narrow, []

    def narrow(decision, team, session, principal, pinned, *more):
        out = real(decision, team, session, principal, pinned, *more)
        calls.append(1)
        if len(calls) == 2:
            decision.candidates = []  # as a team's rules would, were they met only by the model explored
        return out

    monkeypatch.setattr(gw, "narrow", narrow)
    msgs = [{"role": "user", "content": "write a python function that parses dates"}]
    r = await explore_chat(client, "", {"x-session-id": "x-narrow"}, messages=msgs, max_tokens=1000)
    assert len(calls) == 2 and r.status_code == 503 and "no backend is available for this request" in r.text
