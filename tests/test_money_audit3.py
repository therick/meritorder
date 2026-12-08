"""What a request is charged and limited at, where the provider bills more than tokens at the route's price or says
nothing of what it used: cache writes in the per-request limit's worst case, a finished reply with no usage, an error
event after Claude wrote something, OpenAI's hosted tools on a Responses backend, and Claude's price-raising options."""

import copy
import json

import httpx
import pytest

from meritorder.app import build_gateway, create_app
from meritorder.batches.poller import ledger_row
from meritorder.batches.providers import Outcome
from meritorder.config import Price, build_config
from meritorder.formats.responses_tools import HOSTED_CALLS_CAP, hosted_calls
from meritorder.formats.responses_upstream import to_chat_stream
from meritorder.formats.sse import SSEEvent
from meritorder.pricing import Usage, cost, prompt_ceiling
from meritorder.state import MemoryState
from meritorder.store import MemoryStore, month_start

KEY = "mo-test-key"
AUTH = {
    "static_keys": [{"key": KEY, "user": "alice", "team": "default", "role": "user"}]
}
H = {"x-api-key": KEY, "anthropic-version": "2023-06-01"}
BEARER = {"authorization": f"Bearer {KEY}"}


def client(gw) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(gateway=gw)),
        base_url="http://test",
    )


def sse(chunks: list[dict], done: bool = True) -> bytes:
    return b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks) + (
        b"data: [DONE]\n\n" if done else b""
    )


# ------------------------------------------------------------------ the per-request limit counts cache writes

CACHING = {
    "baseline_model": "big",
    "backends": {
        "mock-anthropic": {"kind": "mock", "format": "anthropic", "mock_latency_ms": 0}
    },
    "models": {
        "big": {
            "quality": {"coding": 5, "general": 5},
            "max_output_tokens": 64000,
            "context_window": 1000000,
            "routes": [
                {
                    "backend": "mock-anthropic",
                    "model": "big-1",
                    "price": {
                        "input": 3,
                        "output": 15,
                        "cache_read": 0.3,
                        "cache_write": 3.75,
                        "cache_write_1h": 6,
                    },
                }
            ],
        }
    },
    "teams": {"default": {}},
    "auth": AUTH,
}


def long_prompt(seed: str, ttl: str | None = None) -> dict:
    text = (
        f"{seed} the quick brown fox jumps over the lazy dog and keeps running through the forest. "
    ) * 4000
    content = [
        {
            "type": "text",
            "text": text,
            **({"cache_control": {"type": "ephemeral", "ttl": ttl}} if ttl else {}),
        }
    ]
    return {
        "model": "big",
        "max_tokens": 1,
        "messages": [{"role": "user", "content": content}],
    }


@pytest.mark.parametrize("ttl", [None, "1h"])
async def test_a_request_admitted_under_the_limit_is_never_charged_more_than_it(
    tmp_path, ttl
):
    """A cold prompt is billed at the cache-write price (the gateway turns caching on itself), and at the 1-hour price
    with an hour marker: the worst case counts the prompt at that, not at the input price."""
    gw = build_gateway(
        build_config(copy.deepcopy(CACHING), tmp_path),
        store=MemoryStore(),
        state=MemoryState(),
    )
    c = client(gw)
    r = await c.post("/v1/messages", headers=H, json=long_prompt("alpha", ttl))
    assert r.status_code == 200, r.text
    await gw.drain()
    first = gw.store.ledger[-1]
    prompt = (
        first["input_tokens"] + first["cache_read_tokens"] + first["cache_write_tokens"]
    )
    at_input_price = (prompt * 3 + 1 * 15) / 1e6
    gw.cfg.safeguards.max_request_usd = round(
        at_input_price * 1.10, 4
    )  # 10% above the prompt at the input price
    r = await c.post(
        "/v1/messages", headers=H, json=long_prompt("bravo", ttl)
    )  # same size, cold cache
    assert (
        r.status_code == 400 and "per-request limit" in r.text
    )  # it could cost 1.25x (or 2x) that
    write = 6 if ttl else 3.75
    gw.cfg.safeguards.max_request_usd = round(
        (prompt * write * 1.10 + 15) / 1e6, 4
    )  # above the prompt at the cache-write price
    r = await c.post("/v1/messages", headers=H, json=long_prompt("charlie", ttl))
    assert r.status_code == 200, r.text
    await gw.drain()
    row = gw.store.ledger[-1]
    assert (
        row["cache_write_tokens"] > 0
        and row["actual_cost"] <= gw.cfg.safeguards.max_request_usd
    )


def test_the_prompts_worst_price_is_the_dearest_way_it_can_be_billed():
    p = Price(input=3, output=15, cache_write=3.75, cache_write_1h=6)
    assert prompt_ceiling(p) == 3.75 and prompt_ceiling(p, hour=True) == 6
    assert (
        prompt_ceiling(Price(input=2, output=8)) == 2
        and prompt_ceiling(Price(input=2, output=8), hour=True) == 4
    )


async def test_the_output_allowance_leaves_room_for_the_cache_write(tmp_path):
    gw = build_gateway(
        build_config(copy.deepcopy(CACHING), tmp_path),
        store=MemoryStore(),
        state=MemoryState(),
    )
    c = client(gw)
    body = long_prompt("delta")
    del body["max_tokens"]
    body_chat = {
        "model": "big",
        "messages": [
            {"role": "user", "content": body["messages"][0]["content"][0]["text"]}
        ],
    }
    gw.cfg.safeguards.max_request_usd = 0.40
    r = await c.post("/v1/chat/completions", headers=BEARER, json=body_chat)
    assert r.status_code == 200, r.text
    await gw.drain()
    row = gw.store.ledger[-1]
    prompt = row["input_tokens"] + row["cache_read_tokens"] + row["cache_write_tokens"]
    allowed = int(r.headers["x-meritorder-max-tokens"])
    assert r.headers["x-meritorder-max-tokens-source"] == "cost limit"
    assert (
        (prompt * 3.75 + allowed * 15) / 1e6 <= 0.40 * 1.05
    )  # the prompt at its cache-write price, plus the allowance (the prompt count is an estimate)


# ------------------------------------------------------------------ a finished reply with no usage

PLAIN = {
    "baseline_model": "p",
    "backends": {
        "plain": {
            "kind": "api",
            "format": "openai",
            "base_url": "https://plain.example/v1",
            "auth": {"type": "api_key", "value_env": "MO_TEST_PLAIN"},
        }
    },
    "models": {
        "p": {
            "quality": {"coding": 4, "general": 4},
            "routes": [
                {
                    "backend": "plain",
                    "model": "p-1",
                    "price": {"input": 10, "output": 30},
                }
            ],
        }
    },
    "teams": {"default": {"user_budget_usd_month": 0.01}},
    "auth": AUTH,
}
TEXT = "word " * 2000


def no_usage(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    if body.get(
        "stream"
    ):  # a provider that ignores stream_options.include_usage: a complete stream, no usage chunk
        chunks = [
            {
                "id": "c",
                "object": "chat.completion.chunk",
                "model": "p-1",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": TEXT},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "c",
                "object": "chat.completion.chunk",
                "model": "p-1",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
        ]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse(chunks)
        )
    return httpx.Response(
        200,
        json={
            "id": "c",
            "object": "chat.completion",
            "created": 1,
            "model": "p-1",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": TEXT},
                    "finish_reason": "stop",
                }
            ],
        },
    )


@pytest.mark.parametrize("stream", [False, True])
async def test_a_finished_reply_without_usage_is_charged_at_an_estimate_and_budgets_see_it(
    monkeypatch, stream
):
    monkeypatch.setenv("MO_TEST_PLAIN", "k")
    gw = build_gateway(
        build_config(copy.deepcopy(PLAIN), quiet=True),
        store=MemoryStore(),
        state=MemoryState(),
    )
    gw.backends["plain"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(no_usage)
    )
    c = client(gw)
    ask = {
        "model": "p",
        "stream": stream,
        "messages": [{"role": "user", "content": "please summarise this. " * 3000}],
    }
    r = await c.post("/v1/chat/completions", headers=BEARER, json=ask)
    assert r.status_code == 200, r.text
    await gw.drain()
    (row,) = gw.store.ledger
    assert row["status"] == 200 and row["tags"]["usage"] == "estimated"
    assert (
        row["input_tokens"] > 10000 and row["output_tokens"] > 1000
    )  # the prompt's estimate, and the text that came back
    assert row["actual_cost"] == pytest.approx(
        (row["input_tokens"] * 10 + row["output_tokens"] * 30) / 1e6
    )
    assert await gw.store.spend_since("user_id", "alice", month_start()) > 0.1
    r = await c.post("/v1/chat/completions", headers=BEARER, json=ask)
    assert r.status_code == 429  # the $0.01 budget is used up


async def test_a_reply_with_usage_is_not_estimated(monkeypatch):
    monkeypatch.setenv("MO_TEST_PLAIN", "k")
    gw = build_gateway(
        build_config(copy.deepcopy(PLAIN), quiet=True),
        store=MemoryStore(),
        state=MemoryState(),
    )
    reply = {
        "id": "c",
        "object": "chat.completion",
        "created": 1,
        "model": "p-1",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9},
    }
    gw.backends["plain"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=reply))
    )
    r = await client(gw).post(
        "/v1/chat/completions",
        headers=BEARER,
        json={"model": "p", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 200
    await gw.drain()
    (row,) = gw.store.ledger
    assert "usage" not in row["tags"] and (
        row["input_tokens"],
        row["output_tokens"],
    ) == (7, 2)


def test_a_batch_result_without_usage_is_charged_at_what_was_reserved_for_it(tmp_path):
    cfg = build_config(copy.deepcopy(PLAIN), quiet=True)
    b = {
        "id": "batch_1",
        "user_id": "alice",
        "team": "default",
        "tags": {"project": "x"},
        "client_format": "openai",
    }
    job = {
        "backend": "plain",
        "provider": {"format": "openai"},
        "prices": {
            "p|p-1": {
                "standard": {"input": 10, "output": 30},
                "batch": {"input": 5, "output": 15},
            }
        },
    }
    line = {
        "idx": 0,
        "kind": "chat",
        "model": "p",
        "upstream_model": "p-1",
        "estimated_cost": 0.05,
    }
    reply = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": TEXT},
                "finish_reason": "stop",
            }
        ]
    }
    row = ledger_row(cfg, b, job, line, Outcome("r0", "succeeded", reply), None)
    assert (
        row["tags"] == {"project": "x", "usage": "estimated"}
        and row["output_tokens"] > 1000
        and row["input_tokens"] > 1
    )
    assert row["actual_cost"] == pytest.approx(
        0.05, rel=0.01
    )  # the line's reservation: its estimate when the batch was made
    counted = ledger_row(
        cfg,
        b,
        job,
        line,
        Outcome(
            "r0",
            "succeeded",
            {**reply, "usage": {"prompt_tokens": 100, "completion_tokens": 10}},
        ),
        None,
    )
    assert counted["tags"] == {"project": "x"} and counted[
        "actual_cost"
    ] == pytest.approx((100 * 5 + 10 * 15) / 1e6)
    failed = ledger_row(
        cfg, b, job, line, Outcome("r0", "errored", code=500, message="no"), None
    )
    assert failed["actual_cost"] == 0 and failed["tags"] == {"project": "x"}


# ------------------------------------------------------------------ an error event after Claude wrote something

CLAUDE = {
    "baseline_model": "opus",
    "backends": {
        "anthropic": {
            "kind": "api",
            "format": "anthropic",
            "base_url": "https://api.anthropic.com",
            "auth": {
                "type": "api_key",
                "header": "x-api-key",
                "value_env": "MO_TEST_ANT",
            },
        }
    },
    "models": {
        "opus": {
            "quality": {"coding": 5, "general": 5},
            "max_output_tokens": 64000,
            "routes": [
                {
                    "backend": "anthropic",
                    "model": "claude-opus-5-5",
                    "price": {
                        "input": 4,
                        "output": 20,
                        "cache_read": 0.2,
                        "cache_write": 5,
                    },
                }
            ],
        }
    },
    "teams": {"default": {}},
    "auth": AUTH,
}


def claude_gateway(monkeypatch, upstream, **price) -> object:
    monkeypatch.setenv("MO_TEST_ANT", "k")
    raw = copy.deepcopy(CLAUDE)
    raw["models"]["opus"]["routes"][0]["price"].update(price)
    gw = build_gateway(
        build_config(raw, quiet=True), store=MemoryStore(), state=MemoryState()
    )
    gw.backends["anthropic"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(upstream)
    )
    return gw


async def test_an_error_event_after_claude_wrote_text_gets_its_output_estimated(
    monkeypatch,
):
    def ev(name: str, d: dict) -> bytes:
        return f"event: {name}\ndata: {json.dumps(d)}\n\n".encode()

    stream = (
        ev(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "content": [],
                    "usage": {"input_tokens": 50, "output_tokens": 1},
                },
            },
        )
        + ev(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        )
        + ev(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": TEXT},
            },
        )
        + ev(
            "error",
            {
                "type": "error",
                "error": {"type": "overloaded_error", "message": "Overloaded"},
            },
        )
    )
    gw = claude_gateway(
        monkeypatch,
        lambda r: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=stream
        ),
    )
    r = await client(gw).post(
        "/v1/messages",
        headers=H,
        json={
            "model": "opus",
            "max_tokens": 4000,
            "stream": True,
            "messages": [{"role": "user", "content": "write"}],
        },
    )
    assert r.status_code == 200 and "overloaded_error" in r.text
    await gw.drain()
    (row,) = gw.store.ledger
    assert row["status"] == 529 and row["tags"]["usage"] == "estimated"
    assert row["input_tokens"] == 50  # Claude's own prompt count stands
    assert (
        row["output_tokens"] > 1000 and row["actual_cost"] > 1000 * 20 / 1e6
    )  # not the 1 token of message_start


# ------------------------------------------------------------------ Claude's price-raising options

CLAUDE_REPLY = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-opus-5-5",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {
        "input_tokens": 100000,
        "output_tokens": 10000,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    },
}
STANDARD = (100000 * 4 + 10000 * 20) / 1e6


@pytest.mark.parametrize(
    "extra",
    [
        {"inference_geo": "us"},
        {"speed": "fast"},
        {"speed": "fast", "inference_geo": "us"},
    ],
)
async def test_a_price_raising_option_is_refused_by_name_where_no_route_prices_it(
    monkeypatch, extra
):
    seen = []

    def upstream(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=CLAUDE_REPLY)

    gw = claude_gateway(monkeypatch, upstream)
    ask = {
        "model": "opus",
        "max_tokens": 10000,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await client(gw).post("/v1/messages", headers=H, json={**ask, **extra})
    assert (
        r.status_code == 400
        and all(f"{k} '{v}'" in r.text for k, v in extra.items())
        and "price.option_multipliers" in r.text
    )
    assert seen == []  # never sent
    # The values that cost nothing extra pass.
    r = await client(gw).post(
        "/v1/messages",
        headers=H,
        json={**ask, "inference_geo": "global", "speed": "standard"},
    )
    assert r.status_code == 200 and seen[-1]["inference_geo"] == "global"


@pytest.mark.parametrize(
    "extra,factor",
    [
        ({"inference_geo": "us"}, 1.1),
        ({"speed": "fast"}, 2.0),
        ({"speed": "fast", "inference_geo": "us"}, 2.2),
    ],
)
async def test_a_priced_option_is_sent_and_charged_and_limited_at_its_price(
    monkeypatch, extra, factor
):
    seen = []

    def upstream(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=CLAUDE_REPLY)

    gw = claude_gateway(
        monkeypatch,
        upstream,
        option_multipliers={"inference_geo": {"us": 1.1}, "speed": {"fast": 2}},
    )
    ask = {
        "model": "opus",
        "max_tokens": 10000,
        "messages": [{"role": "user", "content": "hi"}],
        **extra,
    }
    r = await client(gw).post("/v1/messages", headers=H, json=ask)
    assert r.status_code == 200, r.text
    await gw.drain()
    assert all(seen[-1].get(k) == v for k, v in extra.items())
    row = gw.store.ledger[-1]
    assert row["actual_cost"] == pytest.approx(STANDARD * factor)
    assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx(
        STANDARD * factor, abs=1e-6
    )
    # The per-request limit counts it at the raised price too: 10,000 output tokens at $20 x factor.
    gw.cfg.safeguards.max_request_usd = (
        10000 * 20 / 1e6 * (1 + factor) / 2
    )  # between the standard worst case and the real one
    r = await client(gw).post("/v1/messages", headers=H, json=ask)
    assert r.status_code == 400 and "per-request limit" in r.text
    r = await client(gw).post(
        "/v1/messages", headers=H, json={k: v for k, v in ask.items() if k not in extra}
    )
    assert r.status_code == 200  # the same request at the standard price fits


def test_a_multiplier_raises_every_token_price_and_nothing_charged_per_call():
    p = Price(
        input=4,
        output=20,
        cache_read=0.4,
        cache_write=5,
        web_search_per_1k=10,
        hosted_tool_per_1k={"web_search": 10},
        tiers=[{"above": 200000, "input": 8, "output": 30}],
    ).times(1.1)
    assert (p.input, p.output, p.cache_read, p.cache_write) == pytest.approx(
        (4.4, 22, 0.44, 5.5)
    )
    assert p.write_1h() == pytest.approx(8.8) and p.tiers[0].input == pytest.approx(8.8)
    assert p.web_search_per_1k == 10 and p.hosted_tool_per_1k == {"web_search": 10}


def test_a_price_that_sets_only_extras_keeps_the_listed_price(tmp_path):
    raw = copy.deepcopy(CLAUDE)
    raw["models"]["opus"]["routes"][0]["price"] = {
        "option_multipliers": {"speed": {"fast": 2}},
        "hosted_tool_per_1k": {"web_search": 10},
    }
    listed = {
        "prices": {
            "anthropic:claude-opus-5-5": {"input": 4, "output": 20, "source": "litellm"}
        }
    }
    cfg = build_config(raw, quiet=True, prices_data=listed)
    price = cfg.model("opus").routes[0].price
    assert price is not None and (price.input, price.output) == (4, 20)
    assert price.option_multipliers == {
        "speed": {"fast": 2}
    } and price.hosted_tool_per_1k == {"web_search": 10}


# ------------------------------------------------------------------ OpenAI's hosted tools on a Responses backend

HOSTED = {
    "baseline_model": "g",
    "backends": {
        "oai": {
            "kind": "api",
            "format": "openai",
            "api": "responses",
            "base_url": "https://api.openai.com/v1",
            "auth": {"type": "api_key", "value_env": "MO_TEST_OAI"},
        }
    },
    "models": {
        "g": {
            "quality": {"coding": 4, "general": 4},
            "routes": [
                {"backend": "oai", "model": "gpt-x", "price": {"input": 2, "output": 8}}
            ],
        }
    },
    "teams": {"default": {}},
    "auth": AUTH,
}
TOOLS = [
    {"type": "web_search"},
    {"type": "code_interpreter", "container": {"type": "auto"}},
    {"type": "image_generation"},
    {
        "type": "function",
        "name": "lookup",
        "parameters": {"type": "object", "properties": {}},
    },
]
CALLS = [
    {
        "type": "web_search_call",
        "id": f"ws_{i}",
        "status": "completed",
        "action": {"type": "search", "query": "x"},
    }
    for i in range(20)
] + [
    {
        "type": "code_interpreter_call",
        "id": "ci_1",
        "status": "completed",
        "container_id": "cntr_1",
        "code": "1+1",
        "outputs": [],
    },
    {
        "type": "code_interpreter_call",
        "id": "ci_2",
        "status": "completed",
        "container_id": "cntr_1",
        "code": "2+2",
        "outputs": [],
    },
    {
        "type": "image_generation_call",
        "id": "ig_1",
        "status": "completed",
        "result": "aGk=",
    },
]
MESSAGE = {
    "type": "message",
    "id": "m1",
    "role": "assistant",
    "status": "completed",
    "content": [{"type": "output_text", "text": "done", "annotations": []}],
}
TOKENS_ONLY = (1000 * 2 + 100 * 8) / 1e6


def hosted_gateway(monkeypatch, seen: list, **price):
    def upstream(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        seen.append(sent)
        kinds = {t["type"] for t in sent.get("tools") or []}
        output = [c for c in CALLS if c["type"][: -len("_call")] in kinds] + [
            MESSAGE
        ]  # it runs only the tools it was given
        resp = {
            "id": "resp_1",
            "object": "response",
            "created_at": 1,
            "model": "gpt-x",
            "status": "completed",
            "output": output,
            "usage": {
                "input_tokens": 1000,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens": 100,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 1100,
            },
        }
        if sent.get("stream"):
            events = [
                {
                    "type": "response.created",
                    "response": {
                        **resp,
                        "status": "in_progress",
                        "output": [],
                        "usage": None,
                    },
                }
            ]
            events += [
                {"type": "response.output_item.done", "output_index": i, "item": item}
                for i, item in enumerate(output)
            ]
            events += [
                {"type": "response.output_text.delta", "delta": "done"},
                {"type": "response.completed", "response": resp},
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse(events, done=False),
            )
        return httpx.Response(200, json=resp)

    monkeypatch.setenv("MO_TEST_OAI", "k")
    raw = copy.deepcopy(HOSTED)
    raw["models"]["g"]["routes"][0]["price"].update(price)
    gw = build_gateway(
        build_config(raw, quiet=True), store=MemoryStore(), state=MemoryState()
    )
    gw.backends["oai"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(upstream)
    )
    return gw


@pytest.mark.parametrize("stream", [False, True])
async def test_hosted_tool_calls_are_charged_per_call_at_the_routes_prices(
    monkeypatch, stream
):
    seen: list[dict] = []
    gw = hosted_gateway(
        monkeypatch,
        seen,
        hosted_tool_per_1k={
            "web_search": 10,
            "code_interpreter": 30,
            "image_generation": 40,
        },
    )
    r = await client(gw).post(
        "/v1/responses",
        headers=BEARER,
        json={
            "model": "g",
            "input": "research this and draw it",
            "tools": TOOLS,
            "max_output_tokens": 200,
            "stream": stream,
        },
    )
    assert r.status_code == 200, r.text
    await gw.drain()
    assert [t["type"] for t in seen[-1]["tools"]] == [
        "web_search",
        "code_interpreter",
        "image_generation",
        "function",
    ]
    assert (
        seen[-1]["max_tool_calls"] == HOSTED_CALLS_CAP
    )  # so the worst case below is one
    row = gw.store.ledger[-1]
    # 20 searches at $10 per 1,000, one container (two calls in it) at $30, one image at $40, on top of the tokens.
    assert row["actual_cost"] == pytest.approx(
        TOKENS_ONLY + (20 * 10 + 1 * 30 + 1 * 40) / 1000
    )
    assert "x-meritorder-dropped-tools" not in r.headers
    if not stream:
        assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx(
            row["actual_cost"], abs=1e-6
        )


async def test_the_per_request_limit_counts_the_hosted_calls_a_reply_may_make(
    monkeypatch,
):
    seen: list[dict] = []
    gw = hosted_gateway(
        monkeypatch,
        seen,
        hosted_tool_per_1k={
            "web_search": 10,
            "code_interpreter": 30,
            "image_generation": 40,
        },
    )
    gw.cfg.safeguards.max_request_usd = (
        0.01  # the tokens fit under it; 50 calls at up to $0.04 each don't
    )
    ask = {
        "model": "g",
        "input": "research this and draw it",
        "tools": TOOLS,
        "max_output_tokens": 200,
    }
    r = await client(gw).post("/v1/responses", headers=BEARER, json=ask)
    assert r.status_code == 400 and "per-request limit" in r.text and seen == []
    gw.cfg.safeguards.max_request_usd = HOSTED_CALLS_CAP * 40 / 1000 + 0.01
    r = await client(gw).post("/v1/responses", headers=BEARER, json=ask)
    assert r.status_code == 200, r.text
    await gw.drain()
    assert gw.store.ledger[-1]["actual_cost"] <= gw.cfg.safeguards.max_request_usd


async def test_a_hosted_tool_with_no_price_on_the_route_is_not_sent_and_is_named(
    monkeypatch,
):
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k={"web_search": 10})
    gw.cfg.safeguards.max_request_usd = 1.0
    r = await client(gw).post(
        "/v1/responses",
        headers=BEARER,
        json={
            "model": "g",
            "input": "research this and draw it",
            "tools": [
                *TOOLS,
                {
                    "type": "mcp",
                    "server_label": "docs",
                    "server_url": "https://mcp.example",
                },
            ],
            "max_output_tokens": 200,
        },
    )
    assert r.status_code == 200, r.text
    await gw.drain()
    # Web search has a price; a remote MCP server's tools cost nothing per call; the other two would be billed unseen.
    assert [t["type"] for t in seen[-1]["tools"]] == ["web_search", "function", "mcp"]
    assert (
        r.headers["x-meritorder-dropped-tools"] == "code_interpreter, image_generation"
    )
    assert gw.store.ledger[-1]["actual_cost"] == pytest.approx(
        TOKENS_ONLY + 20 * 10 / 1000
    )
    # With no prices at all, none of the charged ones go, and the reply costs its tokens.
    seen.clear()
    gw = hosted_gateway(monkeypatch, seen)
    r = await client(gw).post(
        "/v1/responses",
        headers=BEARER,
        json={
            "model": "g",
            "input": "research this",
            "tools": TOOLS,
            "max_output_tokens": 200,
        },
    )
    assert (
        r.status_code == 200
        and [t["type"] for t in seen[-1]["tools"]] == ["function"]
        and "max_tool_calls" not in seen[-1]
    )
    assert (
        r.headers["x-meritorder-dropped-tools"]
        == "web_search, code_interpreter, image_generation"
    )
    await gw.drain()
    assert gw.store.ledger[-1]["actual_cost"] == pytest.approx(TOKENS_ONLY)


def test_hosted_calls_are_counted_by_tool_and_client_run_calls_are_not():
    items = [
        *CALLS,
        MESSAGE,
        {"type": "function_call", "call_id": "c1", "name": "lookup", "arguments": "{}"},
        {"type": "local_shell_call", "call_id": "c2"},
        {"type": "mcp_call", "id": "m"},
        {"type": "file_search_call", "id": "fs"},
        {"type": "web_search_preview_call", "id": "w"},
        {"type": "computer_call", "id": "cu"},
        {"type": "reasoning", "id": "r"},
    ]
    assert hosted_calls(items) == {
        "web_search": 21,
        "code_interpreter": 1,
        "image_generation": 1,
        "file_search": 1,
        "computer_use": 1,
    }
    u = Usage(
        input_tokens=1000,
        output_tokens=100,
        hosted_calls={"web_search": 20, "unknown": 3},
    )
    assert cost(
        Price(input=2, output=8, hosted_tool_per_1k={"web_search": 10}), u
    ) == pytest.approx(TOKENS_ONLY + 0.2)


async def test_a_stream_whose_last_event_has_no_output_still_counts_the_calls_it_showed():
    events = [
        SSEEvent(
            data=json.dumps(
                {"type": "response.created", "response": {"id": "r", "model": "m"}}
            )
        )
    ]
    events += [
        SSEEvent(data=json.dumps({"type": "response.output_item.done", "item": c}))
        for c in CALLS[:3]
    ]
    events += [
        SSEEvent(
            data=json.dumps(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "r",
                        "usage": {"input_tokens": 5, "output_tokens": 1},
                    },
                }
            )
        )
    ]

    async def source():
        for e in events:
            yield e

    out = [e.json() async for e in to_chat_stream(source())]
    usage = next(d["usage"] for d in out if d and d.get("usage"))
    assert (
        usage["hosted_tool_calls"] == {"web_search": 3} and usage["prompt_tokens"] == 5
    )


# ---------------------------------------------------------------- hosted calls in the client's reply, and its own cap


@pytest.mark.parametrize("stream", [False, True])
async def test_the_client_gets_the_hosted_call_items_it_was_charged_for(
    monkeypatch, stream
):
    """The reply went through Chat Completions' shape, which has nothing for a web_search_call: the client was charged
    for 20 searches and saw none of them."""
    seen: list[dict] = []
    gw = hosted_gateway(
        monkeypatch, seen, hosted_tool_per_1k={"web_search": 10, "code_interpreter": 30}
    )
    body = {
        "model": "g",
        "input": "research this",
        "tools": TOOLS,
        "max_output_tokens": 200,
        "stream": stream,
    }
    r = await client(gw).post("/v1/responses", headers=BEARER, json=body)
    assert r.status_code == 200, r.text
    await gw.drain()
    if stream:
        events = [
            json.loads(line[6:])
            for line in r.text.splitlines()
            if line.startswith("data: {")
        ]
        done = [e for e in events if e["type"] == "response.output_item.done"]
        added = [e for e in events if e["type"] == "response.output_item.added"]
        output = next(e for e in events if e["type"] == "response.completed")[
            "response"
        ]["output"]
        assert [e["item"] for e in done] == output
        assert [e["output_index"] for e in done] == list(range(len(output)))
        assert [e["item"]["id"] for e in added] == [e["item"]["id"] for e in done]
    else:
        output = r.json()["output"]
    kinds = [item["type"] for item in output]
    assert kinds == ["web_search_call"] * 20 + ["code_interpreter_call"] * 2 + [
        "message"
    ]
    assert output[0] == CALLS[0] and output[20]["container_id"] == "cntr_1"
    assert output[-1]["content"][0]["text"] == "done"
    assert gw.store.ledger[-1]["actual_cost"] == pytest.approx(
        TOKENS_ONLY + (20 * 10 + 30) / 1000
    )


async def test_a_clients_own_max_tool_calls_is_sent_and_never_above_the_gateways_cap(
    monkeypatch,
):
    seen: list[dict] = []
    gw = hosted_gateway(monkeypatch, seen, hosted_tool_per_1k={"web_search": 10})
    body = {
        "model": "g",
        "input": "research this",
        "tools": TOOLS,
        "max_output_tokens": 200,
    }
    for asked, sent in (
        (3, 3),
        (HOSTED_CALLS_CAP + 100, HOSTED_CALLS_CAP),
        (None, HOSTED_CALLS_CAP),
    ):
        r = await client(gw).post(
            "/v1/responses",
            headers=BEARER,
            json={**body, **({"max_tool_calls": asked} if asked else {})},
        )
        assert r.status_code == 200 and seen[-1]["max_tool_calls"] == sent, r.text
    r = await client(gw).post(
        "/v1/responses", headers=BEARER, json={**body, "max_tool_calls": "many"}
    )
    assert r.status_code == 400 and "max_tool_calls" in r.text
    # The cost limit counts the client's lower cap: 3 searches at most, not 50.
    from meritorder.formats.responses import responses_to_chat
    from meritorder.formats.responses_tools import TOOLS_KEY, calls_cap

    chat = responses_to_chat({**body, "max_tool_calls": 3})
    assert (
        calls_cap(chat[TOOLS_KEY], True) == 3 and calls_cap(chat[TOOLS_KEY], False) == 3
    )
    assert calls_cap(responses_to_chat(body)[TOOLS_KEY], False) is None
