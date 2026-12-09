"""OpenAI's code interpreter, priced by the container (decision 110). It was dropped on every route: OpenAI bills it per
20-minute container session by the container's memory, not per call, so no per-call price could be shipped. Now each
container a reply used is charged one session at the size the request asked for, or for a container named by id, the
size the provider's container object gives."""

from __future__ import annotations

import time

import httpx
import pytest
from test_money_audit3 import (
    BEARER,
    CALLS,
    MESSAGE,
    TOKENS_ONLY,
    client,
    hosted_gateway,
)

from meritorder.formats.responses_tools import (
    HOSTED_CALLS_CAP,
    container_kind,
    hosted_worst_case,
    place_hosted,
    spec_kind,
)
from meritorder.formats.responses_upstream import chat_usage

# OpenAI's prices, dollars per 1,000 containers (one 20-minute session each), https://developers.openai.com/api/docs/pricing
# read December 8, 2026: 1 GB $0.03, 4 GB $0.12, 16 GB $0.48, 64 GB $1.92.
SIZES = {
    "code_interpreter": 30,
    "code_interpreter_4g": 120,
    "code_interpreter_16g": 480,
    "code_interpreter_64g": 1920,
}


def interpreter(container) -> dict:
    return {"type": "code_interpreter", "container": container}


def ask(tools: list, stream: bool = False) -> dict:
    return {
        "model": "g",
        "input": "work it out",
        "tools": tools,
        "max_output_tokens": 200,
        "stream": stream,
    }


def test_a_containers_price_name_is_its_memory_size():
    assert (
        container_kind({"type": "auto"}) == "code_interpreter"
    )  # OpenAI's default, 1 GB
    assert container_kind({"type": "auto", "memory_limit": "1g"}) == "code_interpreter"
    assert (
        container_kind({"type": "auto", "memory_limit": "16g"})
        == "code_interpreter_16g"
    )
    assert (
        container_kind("cntr_abc123") == "code_interpreter_64g"
    )  # made earlier: sent only where the largest size is priced; charged by the size the provider gives
    assert spec_kind({"type": "web_search_preview"}) == "web_search"
    # A size OpenAI adds later has no price on the route, so it isn't sent until one is written.
    _, dropped = place_hosted(
        {"hosted": [interpreter({"type": "auto", "memory_limit": "128g"})]},
        "openai",
        "responses",
        priced=SIZES,
    )
    assert [name for name, _ in dropped] == ["code_interpreter"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "container,dollars",
    [
        ({"type": "auto"}, 0.03),
        ({"type": "auto", "memory_limit": "4g"}, 0.12),
        ({"type": "auto", "memory_limit": "64g"}, 1.92),
    ],
)
async def test_a_container_is_charged_one_session_at_the_size_asked_for(
    monkeypatch, stream, container, dollars
):
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k=SIZES)
    r = await client(gw).post(
        "/v1/responses", headers=BEARER, json=ask([interpreter(container)], stream)
    )
    assert r.status_code == 200, r.text
    await gw.drain()
    assert (
        seen[-1]["tools"] == [interpreter(container)]
        and "x-meritorder-dropped-tools" not in r.headers
    )
    # Two calls in one container (cntr_1): one session.
    assert gw.store.ledger[-1]["actual_cost"] == pytest.approx(TOKENS_ONLY + dollars)


async def test_a_size_the_route_has_no_price_for_is_not_sent(monkeypatch):
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k={"code_interpreter": 30})
    r = await client(gw).post(
        "/v1/responses",
        headers=BEARER,
        json=ask([interpreter({"type": "auto", "memory_limit": "16g"})]),
    )
    assert r.status_code == 200, r.text
    assert "tools" not in seen[-1] or seen[-1]["tools"] == []
    assert r.headers["x-meritorder-dropped-tools"] == "code_interpreter"
    await gw.drain()
    assert gw.store.ledger[-1]["actual_cost"] == pytest.approx(TOKENS_ONLY)


async def test_the_per_request_limit_counts_one_container_per_interpreter_and_the_rest_as_calls(
    monkeypatch,
):
    seen: list[dict] = []
    gw = hosted_gateway(
        monkeypatch, seen, hosted_tool_per_1k={**SIZES, "web_search": 10}
    )
    tools = [
        {"type": "web_search"},
        interpreter({"type": "auto", "memory_limit": "16g"}),
    ]
    # 50 calls at most: one 16 GB container ($0.48) and 49 searches ($0.01 each).
    worst = 0.48 + (HOSTED_CALLS_CAP - 1) * 0.01
    assert hosted_worst_case(
        {"hosted": tools}, {**SIZES, "web_search": 10}, HOSTED_CALLS_CAP
    ) == pytest.approx(worst)
    gw.cfg.safeguards.max_request_usd = worst - 0.001
    r = await client(gw).post("/v1/responses", headers=BEARER, json=ask(tools))
    assert r.status_code == 400 and "per-request limit" in r.text and seen == []
    gw.cfg.safeguards.max_request_usd = worst + 0.01
    r = await client(gw).post("/v1/responses", headers=BEARER, json=ask(tools))
    assert r.status_code == 200, r.text
    await gw.drain()
    assert gw.store.ledger[-1]["actual_cost"] == pytest.approx(
        TOKENS_ONLY + 20 * 10 / 1000 + 0.48
    )


def test_the_chat_shape_counts_containers_not_calls():
    """A Responses backend's reply goes through Chat Completions' shape on its way to the ledger (and to a Chat
    Completions client): the containers are counted there, once each."""
    second = {**CALLS[20], "id": "ci_3", "container_id": "cntr_2"}
    usage = chat_usage(
        {"input_tokens": 10, "output_tokens": 2},
        [CALLS[20], CALLS[21], second, MESSAGE],
    )
    assert usage["hosted_tool_calls"] == {"code_interpreter": 2}


def test_on_a_chat_completions_route_the_interpreter_is_left_out_as_web_search_is():
    """OpenAI's Chat Completions API has no code interpreter (nor Responses-style web search): priced or not, a route
    speaking it goes without both, and says so."""
    _, dropped = place_hosted(
        {"hosted": [interpreter({"type": "auto"}), {"type": "web_search"}]},
        "openai",
        "chat",
        priced={**SIZES, "web_search": 10},
    )
    assert [name for name, _ in dropped] == ["code_interpreter", "web_search"]


# ---------------------------------------------------------------- a container named by id: its size from the provider


def container_object(size: str) -> dict:
    """OpenAI's container object (GET /v1/containers/{id}), as its API reference shows it."""
    now = int(time.time())
    return {
        "id": "cntr_1",
        "object": "container",
        "created_at": now - 60,
        "status": "running",
        "expires_after": {"anchor": "last_active_at", "minutes": 20},
        "last_active_at": now,
        "memory_limit": size,
        "name": "My Container",
    }


def with_containers(gw, answer) -> list[httpx.Request]:
    """The provider answers GET /containers/{id} with ``answer(request)``; the lookups made are returned."""
    inner = gw.backends["oai"].client._transport.handler
    looked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.startswith("/v1/containers/"):
            looked.append(request)
            return answer(request)
        return inner(request)

    gw.backends["oai"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )
    return looked


@pytest.mark.parametrize("stream", [False, True])
async def test_a_named_container_is_charged_at_the_size_the_provider_gives(
    monkeypatch, stream
):
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k=SIZES)
    looked = with_containers(
        gw, lambda r: httpx.Response(200, json=container_object("4g"))
    )
    r = await client(gw).post(
        "/v1/responses", headers=BEARER, json=ask([interpreter("cntr_1")], stream)
    )
    assert r.status_code == 200, r.text
    await gw.drain()
    assert seen[-1]["tools"] == [interpreter("cntr_1")]
    # Asked once, of the route's own provider with its own key.
    assert [str(q.url) for q in looked] == [
        "https://api.openai.com/v1/containers/cntr_1"
    ]
    assert looked[0].headers["authorization"] == "Bearer k"
    row = gw.store.ledger[-1]
    assert row["actual_cost"] == pytest.approx(TOKENS_ONLY + 0.12)  # 4 GB, not 64
    assert "usage" not in row["tags"]
    if not stream:
        # The reply isn't held for the lookup: its header says what was known when it went (the size, or the dearest
        # while still looking); the row waits for the size.
        assert round(float(r.headers["x-meritorder-cost-usd"]), 6) in (
            round(row["actual_cost"], 6),
            round(TOKENS_ONLY + 1.92, 6),
        )


async def test_a_containers_size_is_asked_once_while_it_lives(monkeypatch):
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k=SIZES)
    looked = with_containers(
        gw, lambda r: httpx.Response(200, json=container_object("16g"))
    )
    for _ in range(3):
        r = await client(gw).post(
            "/v1/responses", headers=BEARER, json=ask([interpreter("cntr_1")])
        )
        assert r.status_code == 200, r.text
    await gw.drain()
    assert len(looked) == 1
    assert [row["actual_cost"] for row in gw.store.ledger[-3:]] == pytest.approx(
        [TOKENS_ONLY + 0.48] * 3
    )
    # Once it has expired, it's asked again (a new container could never have the same id, but nothing is kept forever).
    key = ("oai", "cntr_1")
    gw.containers._known[key] = (gw.containers._known[key][0], time.time() - 1)
    await client(gw).post(
        "/v1/responses", headers=BEARER, json=ask([interpreter("cntr_1")])
    )
    await gw.drain()
    assert len(looked) == 2


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "answer",
    [
        lambda r: httpx.Response(404, json={"error": {"message": "No container"}}),
        lambda r: httpx.Response(200, json={"id": "cntr_1", "object": "container"}),
        lambda r: (_ for _ in ()).throw(httpx.ConnectError("down")),
    ],
    ids=["not-found", "no-size", "unreachable"],
)
async def test_a_size_that_cant_be_found_out_is_charged_as_the_dearest_and_marked_estimated(
    monkeypatch, stream, answer
):
    seen: list[dict] = []
    gw = hosted_gateway(
        monkeypatch,
        seen,
        hosted_tool_per_1k={"code_interpreter": 30, "code_interpreter_64g": 1920},
    )
    looked = with_containers(gw, answer)
    r = await client(gw).post(
        "/v1/responses", headers=BEARER, json=ask([interpreter("cntr_1")], stream)
    )
    assert r.status_code == 200, r.text
    await gw.drain()
    assert len(looked) == 1
    row = gw.store.ledger[-1]
    assert row["actual_cost"] == pytest.approx(TOKENS_ONLY + 1.92)
    assert row["tags"]["usage"] == "estimated"
    # A failure isn't remembered: the next request asks again.
    await client(gw).post(
        "/v1/responses", headers=BEARER, json=ask([interpreter("cntr_1")])
    )
    await gw.drain()
    assert len(looked) == 2


async def test_a_container_the_reply_made_is_charged_the_size_asked_for_when_its_lookup_fails(
    monkeypatch,
):
    """The reply ran in cntr_1, which nothing in the request named: auto mode made it, at the size the tool asked for.
    It's looked up all the same (after the reply); when that fails, the size asked for stands, not an estimate."""
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k=SIZES)
    looked = with_containers(gw, lambda r: httpx.Response(500))
    r = await client(gw).post(
        "/v1/responses",
        headers=BEARER,
        json=ask([interpreter({"type": "auto", "memory_limit": "4g"})]),
    )
    assert r.status_code == 200, r.text
    assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx(
        TOKENS_ONLY + 0.12
    )
    await gw.drain()
    row = gw.store.ledger[-1]
    assert len(looked) == 1 and "usage" not in row["tags"]
    assert row["actual_cost"] == pytest.approx(TOKENS_ONLY + 0.12)
