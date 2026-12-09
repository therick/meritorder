"""OpenAI's code interpreter after the fourth audit (decision 110): a stream cut off after its container ran is charged
the container; each container a reply ran in is charged at its own size (auto mode may reuse a bigger one from an
earlier turn), and the per-request limit counts that reuse; only ids shaped as OpenAI's are looked up; rows for
failed attempts and non-streamed replies settle the sizes without holding anything up."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from test_code_interpreter_price import (
    SIZES,
    ask,
    container_object,
    interpreter,
    with_containers,
)
from test_money_audit3 import (
    BEARER,
    CALLS,
    KEY,
    TOKENS_ONLY,
    client,
    hosted_gateway,
    sse,
)

from meritorder.containers import valid_id
from meritorder.formats.responses_tools import (
    context_price,
    hosted_worst_case,
    reply_container_price,
)
from meritorder.formats.sse import SSEEvent
from meritorder.formats.translate import UsageTracker

CALL = CALLS[20]  # a code_interpreter_call in cntr_1
SEARCH = CALLS[0]  # a web_search_call


def cut_stream(gw, seen: list, items: list[dict]) -> None:
    """The provider streams these items (the container ran: OpenAI bills the session), some text, and then the stream
    ends without response.completed: the connection broke."""

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(500)
        seen.append(json.loads(request.content))
        resp = {
            "id": "resp_1",
            "object": "response",
            "created_at": 1,
            "model": "gpt-x",
            "status": "in_progress",
            "output": [],
            "usage": None,
        }
        events = [{"type": "response.created", "response": resp}]
        events += [
            {"type": "response.output_item.done", "output_index": i, "item": item}
            for i, item in enumerate(items)
        ]
        events += [{"type": "response.output_text.delta", "delta": "the answer is"}]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse(events, done=False),
        )

    gw.backends["oai"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(upstream)
    )


# ---------------------------------------------------------------- 6: a stream cut off after a hosted call ran


async def test_a_stream_cut_off_after_the_container_ran_is_charged_its_container_and_searches(
    monkeypatch,
):
    seen: list[dict] = []
    gw = hosted_gateway(
        monkeypatch, seen, hosted_tool_per_1k={**SIZES, "web_search": 10}
    )
    cut_stream(gw, seen, [SEARCH, CALL])
    tools = [
        {"type": "web_search"},
        interpreter({"type": "auto", "memory_limit": "64g"}),
    ]
    r = await client(gw).post(
        "/v1/responses", headers=BEARER, json=ask(tools, stream=True)
    )
    assert (
        "code_interpreter_call" in r.text
    )  # the client got the call: the container ran
    await gw.drain()
    row = gw.store.ledger[-1]
    assert row["status"] == 502 and row["tags"]["usage"] == "estimated"
    tokens = (row["input_tokens"] * 2 + row["output_tokens"] * 8) / 1e6
    assert row["actual_cost"] == pytest.approx(
        tokens + 1.92 + 0.01
    )  # one 64 GB session, one search


async def test_a_client_that_goes_away_after_the_call_is_charged_its_container(
    monkeypatch,
):
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k=SIZES)
    cut_stream(gw, seen, [CALL])
    principal = await gw.authn.authenticate({"authorization": f"Bearer {KEY}"})
    body = ask([interpreter({"type": "auto", "memory_limit": "16g"})], stream=True)
    resp = await gw.respond(
        principal,
        body,
        {"authorization": f"Bearer {KEY}"},
        "openai",
        time.monotonic(),
        wire="responses",
    )
    it = resp.body_iterator
    async for chunk in it:
        if b"code_interpreter_call" in (
            chunk if isinstance(chunk, bytes) else chunk.encode()
        ):
            break
    await it.aclose()  # the client went away
    await gw.drain()
    row = gw.store.ledger[-1]
    assert row["status"] == 499 and row["tags"]["usage"] == "estimated"
    tokens = (row["input_tokens"] * 2 + row["output_tokens"] * 8) / 1e6
    assert row["actual_cost"] == pytest.approx(tokens + 0.48)


def test_a_cut_stream_remembers_the_calls_that_streamed():
    """What the gateway reads a stream with keeps the hosted calls (a Responses backend's items, Claude's web
    searches): the usage that counts them comes only at the end."""
    openai = UsageTracker("openai")
    openai.feed(
        SSEEvent(
            data=json.dumps(
                {"choices": [{"index": 0, "delta": {"hosted_items": [CALL]}}]}
            )
        )
    )
    assert openai.hosted_items == [CALL]
    claude = UsageTracker("anthropic")
    claude.feed(
        SSEEvent(
            data=json.dumps(
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {
                        "type": "server_tool_use",
                        "id": "srvtoolu_1",
                        "name": "web_search",
                        "input": {},
                    },
                }
            )
        )
    )
    assert claude.server_searches == 1


async def test_a_non_streamed_reply_whose_stream_broke_charges_its_container(
    monkeypatch,
):
    """A long non-streamed reply is read from a stream (assembled); when that breaks after the call, the request's row
    is charged the container."""
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k=SIZES)
    cut_stream(gw, seen, [CALL])
    body = {
        **ask([interpreter({"type": "auto", "memory_limit": "4g"})]),
        "max_output_tokens": 100_000,
    }
    r = await client(gw).post("/v1/responses", headers=BEARER, json=body)
    assert r.status_code == 502 and seen[-1]["stream"] is True
    await gw.drain()
    row = gw.store.ledger[-1]
    assert row["status"] == 502 and row["tags"]["usage"] == "estimated"
    tokens = (row["input_tokens"] * 2 + row["output_tokens"] * 8) / 1e6
    assert row["actual_cost"] == pytest.approx(tokens + 0.12)


# ---------------------------------------------------------------- 7: each container the reply ran in, at its own size


@pytest.mark.parametrize("stream", [False, True])
async def test_a_reply_that_ran_in_a_bigger_container_is_charged_its_size(
    monkeypatch, stream
):
    """Auto mode 'creates a new container, or reuses an active container that was used by a previous
    code_interpreter_call item in the model's context' (OpenAI's code interpreter guide). So a turn declaring 1 GB can
    run in the 64 GB container an earlier turn made. The reply names it; its size is looked up and charged."""
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k=SIZES)
    looked = with_containers(
        gw, lambda r: httpx.Response(200, json=container_object("64g"))
    )
    r = await client(gw).post(
        "/v1/responses",
        headers=BEARER,
        json=ask([interpreter({"type": "auto"})], stream),
    )
    assert r.status_code == 200, r.text
    await gw.drain()
    row = gw.store.ledger[-1]
    assert [q.url.path for q in looked] == ["/v1/containers/cntr_1"]
    assert (
        row["actual_cost"] == pytest.approx(TOKENS_ONLY + 1.92)
        and "usage" not in row["tags"]
    )


def earlier_turn(container_id: str) -> list[dict]:
    """A conversation whose earlier turn ran code in ``container_id``."""
    return [
        {"role": "user", "content": "make a big table"},
        {**CALL, "container_id": container_id},
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "made"}],
        },
        {"role": "user", "content": "now sum it"},
    ]


async def test_a_reused_container_whose_size_cant_be_found_out_is_charged_as_the_dearest(
    monkeypatch,
):
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k=SIZES)
    looked = with_containers(gw, lambda r: httpx.Response(500))
    body = {**ask([interpreter({"type": "auto"})]), "input": earlier_turn("cntr_1")}
    r = await client(gw).post("/v1/responses", headers=BEARER, json=body)
    assert r.status_code == 200, r.text
    await gw.drain()
    row = gw.store.ledger[-1]
    assert len(looked) == 1
    assert (
        row["actual_cost"] == pytest.approx(TOKENS_ONLY + 1.92)
        and row["tags"]["usage"] == "estimated"
    )


def test_each_container_is_priced_at_its_own_size():
    registry = {
        "hosted": [interpreter({"type": "auto", "memory_limit": "4g"})],
        "context_containers": ["cntr_old"],
    }
    # cntr_big is known (16g), cntr_new was made by the reply (the size asked for), cntr_old came from the conversation
    # and its size isn't known (the dearest), and one call named no container (the size asked for).
    box, guessed = reply_container_price(
        registry, SIZES, {"cntr_big": "16g"}, ["cntr_big", "cntr_new", "cntr_old"], 4
    )
    assert box * 4 == pytest.approx(480 + 120 + 1920 + 120) and guessed
    box, guessed = reply_container_price(
        registry, SIZES, {"cntr_old": "1g"}, ["cntr_old"], 1
    )
    assert box == pytest.approx(30) and not guessed


async def test_the_per_request_limit_counts_a_container_the_conversation_may_reuse(
    monkeypatch,
):
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k=SIZES)
    with_containers(gw, lambda r: httpx.Response(200, json=container_object("1g")))
    registry = {
        "hosted": [interpreter({"type": "auto"})],
        "context_containers": ["cntr_9"],
    }
    assert (
        context_price(registry, SIZES, lambda c: None) == 1920
    )  # unknown: the dearest
    assert context_price(registry, SIZES, lambda c: "4g") == 120
    assert hosted_worst_case(registry, SIZES, 50, 1920) == pytest.approx(1.92)
    body = {**ask([interpreter({"type": "auto"})]), "input": earlier_turn("cntr_9")}
    gw.cfg.safeguards.max_request_usd = (
        1.0  # a 1 GB container fits, a 64 GB one doesn't
    )
    r = await client(gw).post("/v1/responses", headers=BEARER, json=body)
    assert r.status_code == 400 and "per-request limit" in r.text and seen == []
    # Once the gateway knows cntr_9's size (it looked it up after an earlier reply), that size counts.
    gw.containers.remember("oai", "cntr_9", container_object("1g"))
    r = await client(gw).post("/v1/responses", headers=BEARER, json=body)
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------- 9: only ids shaped as OpenAI's are looked up


@pytest.mark.parametrize("named", ["..", ".", "cntr/../x", "%2e%2e", "a" * 129])
async def test_a_container_id_not_shaped_as_openais_is_never_looked_up(
    monkeypatch, named
):
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k=SIZES)
    inner = gw.backends["oai"].client._transport.handler
    got: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            got.append(request)
            return httpx.Response(
                200, json={"object": "list", "data": [container_object("1g")]}
            )
        return inner(request)

    gw.backends["oai"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )
    r = await client(gw).post(
        "/v1/responses", headers=BEARER, json=ask([interpreter(named)])
    )
    assert r.status_code == 200, r.text
    await gw.drain()
    # Only the reply's own container (cntr_1) is asked about; the odd id is charged as the dearest, an estimate.
    assert [q.url.raw_path.decode() for q in got] == ["/v1/containers/cntr_1"]
    row = gw.store.ledger[-1]
    assert (
        row["actual_cost"] == pytest.approx(TOKENS_ONLY + 1.92)
        and row["tags"]["usage"] == "estimated"
    )


def test_container_ids():
    assert valid_id(
        "cntr_682d513bb0c48191b10bd4f8b0b3312200e64562acc2e0af"
    ) and valid_id("cntr_abc123")
    assert not any(
        valid_id(x) for x in ("", ".", "..", "a/b", "a%2e", "a b", "a" * 129, None, 5)
    )


async def test_retrieve_container_refuses_an_id_that_isnt_one(monkeypatch):
    gw = hosted_gateway(monkeypatch, [], hosted_tool_per_1k=SIZES)
    with pytest.raises(Exception, match="isn't a container id"):
        await gw.backends["oai"].retrieve_container("..")


# ---------------------------------------------------------------- rows wait for the lookup; replies don't


def slow_containers(gw, size: str, delay: float) -> list[httpx.Request]:
    """GET /containers/{id} answers ``size`` after ``delay`` seconds; everything else as before."""
    inner = gw.backends["oai"].client._transport.handler
    looked: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            looked.append(request)
            await asyncio.sleep(delay)
            return httpx.Response(200, json=container_object(size))
        return inner(request)

    gw.backends["oai"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )
    return looked


async def test_a_non_streamed_reply_isnt_held_for_the_lookup_and_its_row_settles_later(
    monkeypatch,
):
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k=SIZES)
    slow_containers(gw, "4g", 1.0)
    t = time.monotonic()
    r = await client(gw).post(
        "/v1/responses", headers=BEARER, json=ask([interpreter("cntr_1")])
    )
    took = time.monotonic() - t
    assert r.status_code == 200, r.text
    assert took < 0.8, f"the reply waited {took:.2f}s for the container's size"
    # The header says what was known when the reply went: the size not yet found out, at the dearest.
    assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx(
        TOKENS_ONLY + 1.92
    )
    assert gw.store.ledger == []  # the row waits for the size
    await gw.drain()
    row = gw.store.ledger[-1]
    assert (
        row["actual_cost"] == pytest.approx(TOKENS_ONLY + 0.12)
        and "usage" not in row["tags"]
    )


async def test_the_row_for_a_cut_attempt_waits_for_the_named_containers_size(
    monkeypatch,
):
    """A failed attempt's row (here the last attempt's, a non-streamed reply whose stream broke) is written when the
    size is known, not at the dearest size while it's still being looked up."""
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k=SIZES)
    cut_stream(gw, seen, [CALL])
    slow_containers(gw, "4g", 0.2)
    body = {**ask([interpreter("cntr_1")]), "max_output_tokens": 100_000}
    r = await client(gw).post("/v1/responses", headers=BEARER, json=body)
    assert r.status_code == 502
    await gw.drain()
    row = gw.store.ledger[-1]
    tokens = (row["input_tokens"] * 2 + row["output_tokens"] * 8) / 1e6
    assert row["actual_cost"] == pytest.approx(tokens + 0.12)
