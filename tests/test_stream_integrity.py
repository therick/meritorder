"""Streams that are cut off, silent or failing, what the ledger says they cost, and what a client may put in a request:
the gateway's own body keys, a turn in someone else's conversation, the response cache's keys and what it keeps, and
parallel tool calls a provider sends on one index."""

from __future__ import annotations

import asyncio
import copy
import json
import time

import httpx
import pytest

from conftest import LEAD_KEY, TEST_CONFIG, TEST_KEY, auth, ledger
from meritorder.app import build_gateway, create_app
from meritorder.backends.base import BackendError, UpstreamResponse
from meritorder.batches.service import parse_anthropic, parse_openai_file
from meritorder.config import StoredResponsesConfig, build_config
from meritorder.failover import start_stream
from meritorder.formats import gemini_upstream
from meritorder.formats.assemble import openai_completion
from meritorder.formats.responses import ChatToResponsesStream
from meritorder.formats.responses_tools import TOOLS_KEY, without_internal
from meritorder.formats.responses_upstream import PROVIDER_CHAIN, to_chat_stream
from meritorder.formats.sse import SSEEvent, event, from_list
from meritorder.formats.translate import OpenAIToAnthropicStream
from meritorder.response_cache import ResponseCacheConfig, cache_key, cacheable, replay_stream
from meritorder.state import MemoryState
from meritorder.store import MemoryStore
from test_api_fidelity import accumulate_anthropic, chunk, fake_gateway, parse_sse, sse
from test_http_backend import Upstream, post, stream_response


def data(d: dict | str) -> bytes:
    return f"data: {d if isinstance(d, str) else json.dumps(d)}\n\n".encode()


LONG = {"role": "user", "content": "x " * 4000}


# ------------------------------------------------------------------ the gateway's own body keys


def responses_gateway(monkeypatch, up):
    monkeypatch.setenv("MO_TEST_KEY", "k")
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"] = {"oai": {"kind": "api", "format": "openai", "api": "responses", "base_url": "https://api.openai.example/v1",
                               "auth": {"type": "api_key", "value_env": "MO_TEST_KEY"}}}
    raw["models"] = {"gpt": {"quality": {"coding": 4, "general": 4},
                             "routes": [{"backend": "oai", "model": "gpt-x", "price": {"input": 1, "output": 4}}]}}
    raw["baseline_model"] = "gpt"
    gw = build_gateway(build_config(raw, quiet=True), store=MemoryStore(), state=MemoryState())
    gw.backends["oai"].client = httpx.AsyncClient(transport=httpx.MockTransport(up))
    return gw


async def test_a_client_cannot_set_the_gateways_own_body_keys(monkeypatch):
    """``_meritorder_provider_chain`` in a chat body used to reach a Responses backend as store: true and a
    previous_response_id of the client's choosing."""
    seen = []

    def up(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-x",
                                         "output": [{"type": "message", "content": [{"type": "output_text", "text": "hi"}]}],
                                         "usage": {"input_tokens": 5, "output_tokens": 1}})

    gw = responses_gateway(monkeypatch, up)
    r = await post(gw, {"model": "gpt", "max_tokens": 50, "messages": [{"role": "user", "content": "hello"}],
                        PROVIDER_CHAIN: {"previous_response_id": "resp_someone_elses", "held": 0}, TOOLS_KEY: {"x": 1}})
    assert r.status_code == 200
    assert seen[0]["store"] is False and "previous_response_id" not in seen[0]
    assert not any(k.startswith("_meritorder_") for k in seen[0])


def test_internal_keys_come_out_of_every_kind_of_client_body():
    body = {"model": "m", "messages": [], PROVIDER_CHAIN: {"previous_response_id": "resp_x"}, "_meritorder_anything": 1}
    assert without_internal(body) == {"model": "m", "messages": []}
    assert without_internal({"model": "m"}) == {"model": "m"} and without_internal([1]) == [1]
    line = {"custom_id": "a", "method": "POST", "url": "/v1/chat/completions", "body": {**body, "messages": [{"role": "user", "content": "hi"}]}}
    (parsed,) = parse_openai_file(json.dumps(line).encode(), "/v1/chat/completions")
    assert not any(k.startswith("_meritorder_") for k in parsed.body)
    (parsed,) = parse_anthropic([{"custom_id": "a", "params": {**body, "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}}])
    assert not any(k.startswith("_meritorder_") for k in parsed.body)


# ------------------------------------------------------------------ a stream that stops without ending


async def test_a_stream_cut_off_after_content_is_an_error_to_the_client_and_a_failure_on_the_ledger(monkeypatch):
    parts = [data(chunk({"role": "assistant", "content": ""})), data(chunk({"content": "The answer is being wri"}))]
    # A Messages client of a Chat Completions backend: no stop reason is made up for it.
    gw = fake_gateway(monkeypatch, chat=Upstream(lambda req: stream_response(*parts)))
    r = await post(gw, {"model": "kimi", "stream": True, "max_tokens": 100, "messages": [LONG]}, path="/v1/messages")
    evs = parse_sse(r.content)
    names = [n for n, _ in evs]
    assert names[-1] == "error" and "message_stop" not in names and "message_delta" not in names
    assert "ended before the reply was finished" in json.loads(evs[-1][1])["error"]["message"]
    row = (await ledger(gw))[-1]
    assert row["status"] == 502 and "ended before the reply was finished" in row["error"]
    assert row["input_tokens"] > 1000 and row["output_tokens"] > 0 and row["actual_cost"] > 0
    assert row["tags"]["usage"] == "estimated"

    # The same API on both sides: what came is passed on, then the error, and no [DONE].
    gw = fake_gateway(monkeypatch, chat=Upstream(lambda req: stream_response(*parts)))
    r = await post(gw, {"model": "kimi", "stream": True, "messages": [LONG]})
    evs = parse_sse(r.content)
    assert "error" in json.loads(evs[-1][1]) and not any(d == "[DONE]" for _, d in evs)
    assert (await ledger(gw))[-1]["status"] == 502

    # Claude's stream without message_delta or message_stop.
    cut = sse({"type": "message_start", "message": {"id": "msg_s", "usage": {"input_tokens": 900, "output_tokens": 1}}},
              {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
              {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Working on it " * 20}})
    gw = fake_gateway(monkeypatch, claude=Upstream(lambda req: stream_response(cut)))
    r = await post(gw, {"model": "claude", "stream": True, "max_tokens": 100, "messages": [LONG]}, path="/v1/messages")
    assert parse_sse(r.content)[-1][0] == "error"
    row = (await ledger(gw))[-1]
    assert row["status"] == 502 and row["input_tokens"] == 900 and row["output_tokens"] > 1  # its own count; the output counted


async def test_a_finished_stream_is_still_a_200(monkeypatch):
    for end in ([data(chunk({}, "stop")), data("[DONE]")], [data(chunk({}, "stop"))], [data("[DONE]")]):
        parts = [data(chunk({"role": "assistant", "content": ""})), data(chunk({"content": "Hello"})), *end]
        gw = fake_gateway(monkeypatch, chat=Upstream(lambda req, parts=parts: stream_response(*parts)))
        r = await post(gw, {"model": "kimi", "stream": True, "max_tokens": 100, "messages": [LONG]}, path="/v1/messages")
        assert parse_sse(r.content)[-1][0] == "message_stop"
        assert (await ledger(gw))[-1]["status"] == 200


async def test_a_stream_cut_off_before_any_content_goes_to_the_next_source(monkeypatch):
    monkeypatch.setenv("MO_TEST_KEY", "k")
    key = {"type": "api_key", "value_env": "MO_TEST_KEY"}
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"] = {n: {"kind": "api", "format": "openai", "base_url": f"https://{n}.example/v1", "auth": key} for n in ("a", "b")}
    raw["models"] = {"m": {"quality": {"coding": 4, "general": 4},
                           "routes": [{"backend": "a", "model": "m-a", "price": {"input": 1, "output": 4}},
                                      {"backend": "b", "model": "m-b", "price": {"input": 2, "output": 8}}]}}
    raw["baseline_model"] = "m"
    gw = build_gateway(build_config(raw, quiet=True), store=MemoryStore(), state=MemoryState())
    gw.backends["a"].client = httpx.AsyncClient(transport=httpx.MockTransport(
        Upstream(lambda req: stream_response(data(chunk({"role": "assistant", "content": ""}))))))
    gw.backends["b"].client = httpx.AsyncClient(transport=httpx.MockTransport(
        Upstream(lambda req: stream_response(data(chunk({"content": "Hello"})), data(chunk({}, "stop")), data("[DONE]")))))
    r = await post(gw, {"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]})
    assert r.headers["x-meritorder-backend"] == "b" and "a/m-a 502" in r.headers["x-meritorder-failed-over"]
    assert b"Hello" in r.content


async def test_a_responses_or_gemini_stream_cut_off_gets_no_made_up_end():
    cut = [event({"type": "response.output_text.delta", "delta": "Hel", "item_id": "m1", "output_index": 0}, "response.output_text.delta")]
    out = [e async for e in to_chat_stream(from_list(cut))]
    assert out and not any(e.data == "[DONE]" or ((e.json() or {}).get("choices") or [{}])[0].get("finish_reason") for e in out)
    whole = [*cut, event({"type": "response.completed", "response": {"status": "completed", "usage": {}}}, "response.completed")]
    assert [e async for e in to_chat_stream(from_list(whole))][-1].data == "[DONE]"

    part = {"candidates": [{"content": {"parts": [{"text": "Hel"}]}}]}
    out = [e async for e in gemini_upstream.to_chat_stream(from_list([event(part)]), "g")]
    assert out and not any(e.data == "[DONE]" or ((e.json() or {}).get("choices") or [{}])[0].get("finish_reason") for e in out)
    done = {"candidates": [{"content": {"parts": [{"text": "lo"}]}, "finishReason": "STOP"}]}
    assert [e async for e in gemini_upstream.to_chat_stream(from_list([event(part), event(done)]), "g")][-1].data == "[DONE]"


async def test_a_stored_response_cut_off_is_kept_as_failed(gateway, monkeypatch):
    monkeypatch.setenv("MERITORDER_RESPONSES_KEY", "test-responses-key")
    gateway.cfg.team("default").stored_responses = StoredResponsesConfig(enabled=True, retention_days=30)

    async def cut_send(body, stream, headers, **kw):
        return UpstreamResponse(200, events=from_list([event(chunk({"role": "assistant", "content": ""})), event(chunk({"content": "Half an ans"}))]))

    monkeypatch.setattr(gateway.backends["mock-openai"], "send", cut_send)
    app = create_app(gateway=gateway)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/v1/responses", headers=auth(), json={"model": "small", "input": "hello", "stream": True})
        evs = [json.loads(d) for _, d in parse_sse(r.content)]
        assert evs[-1]["type"] == "response.failed"
        kept = await c.get(f"/v1/responses/{evs[-1]['response']['id']}", headers=auth())
        assert kept.status_code == 200 and kept.json()["status"] == "failed"
    assert (await ledger(gateway))[-1]["status"] == 502


async def test_a_provider_error_after_content_is_not_recorded_as_free(monkeypatch):
    parts = [data(chunk({"content": "word " * 200})),
             data({"error": {"message": "overloaded", "type": "server_error", "code": "server_error"}}), data("[DONE]")]
    gw = fake_gateway(monkeypatch, chat=Upstream(lambda req: stream_response(*parts)))
    await post(gw, {"model": "kimi", "stream": True, "messages": [LONG]})
    row = (await ledger(gw))[-1]
    assert row["status"] == 500 and row["input_tokens"] > 1000 and row["output_tokens"] > 100 and row["actual_cost"] > 0
    assert row["tags"]["usage"] == "estimated"


# ------------------------------------------------------------------ a model that thinks before its first token


async def slow(first: list[SSEEvent], wait: float, rest: list[SSEEvent]):
    for ev in first:
        yield ev
    await asyncio.sleep(wait)
    for ev in rest:
        yield ev


async def test_start_stream_stops_waiting_for_content_and_loses_nothing():
    role, word, end = event(chunk({"role": "assistant", "content": ""})), event(chunk({"content": "Hi"})), event(chunk({}, "stop"))
    t0 = time.monotonic()
    resp = await start_stream(UpstreamResponse(200, events=slow([role], 0.3, [word, end])), "openai", "b", 5, commit_after=0.05)
    assert time.monotonic() - t0 < 0.25 and resp.content_started is False
    assert [e async for e in resp.events] == [role, word, end]  # the read under way when it stopped waiting went on

    resp = await start_stream(UpstreamResponse(200, events=slow([role, word], 0.0, [end])), "openai", "b", 5, commit_after=5)
    assert resp.content_started is True and [e async for e in resp.events] == [role, word, end]

    # Before the commit an error still fails over; and a stream that sends nothing at all is still given up on.
    err = event({"error": {"message": "busy", "code": 429}})
    with pytest.raises(BackendError) as e:
        await start_stream(UpstreamResponse(200, events=slow([role], 0.01, [err])), "openai", "b", 5, commit_after=1)
    assert e.value.status == 429
    with pytest.raises(BackendError) as e:
        await start_stream(UpstreamResponse(200, events=slow([], 1, [word])), "openai", "b", 0.05, commit_after=1)
    assert e.value.status == 504
    resp = await start_stream(UpstreamResponse(200, events=slow([], 1, [word])), "openai", "b", 0.1, commit_after=0.02)
    with pytest.raises(BackendError) as e:  # committed to first: the limit holds in the stream
        [x async for x in resp.events]
    assert e.value.status == 504


async def test_a_silent_stream_is_committed_to_and_kept_alive(monkeypatch):
    """Nothing used to reach the client until the first content token: a model reasoning for 90 seconds lost its client
    to a 60-second idle timeout. Now the headers and what came go out after routing.stream_commit_seconds, then keepalives."""
    def thinking(req):
        async def gen():
            yield data(chunk({"role": "assistant", "content": ""}))
            await asyncio.sleep(0.4)
            for p in (data(chunk({"content": "Hello"})), data(chunk({}, "stop")), data("[DONE]")):
                yield p
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=gen())

    gw = fake_gateway(monkeypatch, chat=Upstream(thinking))
    gw.cfg.routing.stream_commit_seconds, gw.cfg.routing.stream_keepalive_seconds = 0.05, 0.05
    app = create_app(gateway=gw)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/v1/chat/completions", headers=auth(), json={"model": "kimi", "stream": True, "messages": [{"role": "user", "content": "hi"}]})
    body = r.content
    assert r.status_code == 200
    first_content = body.index(b"Hello")
    assert body.count(b": keepalive\n\n") >= 3 and body.index(b": keepalive\n\n") < first_content
    assert body.index(b'"role"') < first_content  # what had come was sent on at the commit
    evs = parse_sse(body.replace(b": keepalive\n\n", b""))
    assert evs[-1][1] == "[DONE]" and "".join(json.loads(d)["choices"][0]["delta"].get("content") or "" for _, d in evs[:-1]) == "Hello"
    row = (await ledger(gw))[-1]
    assert row["status"] == 200 and row["ttft_ms"] >= 350  # the time to the first token, not to the commit

    # Claude's API has its own keepalive: a ping, once the message has started.
    def claude(req):
        async def gen():
            yield sse({"type": "message_start", "message": {"id": "msg_s", "type": "message", "role": "assistant", "model": "claude-x",
                                                            "content": [], "usage": {"input_tokens": 9, "output_tokens": 1}}})
            await asyncio.sleep(0.3)
            yield sse({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                      {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello"}},
                      {"type": "content_block_stop", "index": 0},
                      {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
                      {"type": "message_stop"})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=gen())

    gw = fake_gateway(monkeypatch, claude=Upstream(claude))
    gw.cfg.routing.stream_commit_seconds, gw.cfg.routing.stream_keepalive_seconds = 0.05, 0.05
    r = await post(gw, {"model": "claude", "stream": True, "max_tokens": 50, "messages": [{"role": "user", "content": "hi"}]}, path="/v1/messages")
    evs = parse_sse(r.content.replace(b": keepalive\n\n", b""))
    names = [n for n, _ in evs]
    assert names[0] == "message_start" and "ping" in names and names.index("ping") < names.index("content_block_delta")
    snap = accumulate_anthropic([SSEEvent(d, n) for n, d in evs if n != "ping"])
    assert snap.content[0].text == "Hello" and (await ledger(gw))[-1]["status"] == 200


async def test_a_stream_whose_content_comes_in_time_gets_no_keepalive(monkeypatch):
    parts = [data(chunk({"role": "assistant", "content": ""})), data(chunk({"content": "Hello"})), data(chunk({}, "stop")), data("[DONE]")]
    gw = fake_gateway(monkeypatch, chat=Upstream(lambda req: stream_response(*parts)))
    r = await post(gw, {"model": "kimi", "stream": True, "messages": [{"role": "user", "content": "hi"}]})
    assert b"keepalive" not in r.content and parse_sse(r.content)[-1][1] == "[DONE]"


# ------------------------------------------------------------------ stored conversations


async def test_a_reader_cannot_run_a_turn_in_someone_elses_conversation(gateway, monkeypatch):
    monkeypatch.setenv("MERITORDER_RESPONSES_KEY", "test-responses-key")
    gateway.cfg.team("default").stored_responses = StoredResponsesConfig(enabled=True, retention_days=30, readers=["team_lead"])
    app = create_app(gateway=gateway)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        alice, lee = auth(TEST_KEY), auth(LEAD_KEY)
        conv = (await c.post("/v1/conversations", headers=alice, json={"items": [{"role": "user", "content": "alice's plan"}]})).json()
        assert (await c.get(f"/v1/conversations/{conv['id']}/items", headers=lee)).status_code == 200  # a reader reads
        r = await c.post("/v1/responses", headers=lee, json={"model": "small", "conversation": conv["id"], "input": "ADDED BY LEE"})
        assert r.status_code == 404
        items = (await c.get(f"/v1/conversations/{conv['id']}/items?order=asc", headers=alice)).json()["data"]
        assert len(items) == 1 and "ADDED" not in json.dumps(items)
        r = await c.post("/v1/responses", headers=alice, json={"model": "small", "conversation": conv["id"], "input": "mine"})
        assert r.status_code == 200  # its owner still can


async def test_one_turns_session_does_not_stick_to_the_callers_headers(gateway, monkeypatch):
    """A WebSocket connection has one set of headers for all its turns: a chain's session id written into it used to
    become the session of every later, unrelated turn."""
    monkeypatch.setenv("MERITORDER_RESPONSES_KEY", "test-responses-key")
    gateway.cfg.team("default").stored_responses = StoredResponsesConfig(enabled=True, retention_days=30)
    p = await gateway.authn.authenticate(auth())
    headers = dict(auth())

    async def turn(body):
        r = await gateway.respond(p, body, headers, "openai", time.monotonic(), wire="responses")
        return json.loads(bytes(r.body)), r.headers.get("x-meritorder-session")

    a1, s1 = await turn({"model": "small", "input": "conversation A, first"})
    _, s2 = await turn({"model": "small", "input": "A second", "previous_response_id": a1["id"]})
    _, s3 = await turn({"model": "small", "input": "an unrelated conversation B"})
    assert s1 == s2 != s3 and headers == auth()


# ------------------------------------------------------------------ the response cache


def test_a_cached_reply_with_thinking_replays_every_block_in_order():
    resp = {"id": "msg_1", "type": "message", "role": "assistant", "model": "big", "stop_reason": "tool_use", "stop_sequence": None,
            "content": [{"type": "thinking", "thinking": "hm", "signature": "sig"}, {"type": "redacted_thinking", "data": "xx"},
                        {"type": "text", "text": "Hello"}, {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {"p": "a"}}],
            "usage": {"input_tokens": 3, "output_tokens": 2}}
    evs = replay_stream("anthropic", resp)
    assert [e.json()["index"] for e in evs if e.event == "content_block_start"] == [0, 1, 2, 3]
    snap = accumulate_anthropic(evs)  # the SDK's own accumulator: it refuses a gap in the indexes
    assert [b.type for b in snap.content] == ["thinking", "redacted_thinking", "text", "tool_use"]
    assert snap.content[0].thinking == "hm" and snap.content[0].signature == "sig" and snap.content[1].data == "xx"
    assert snap.content[2].text == "Hello" and snap.content[3].input == {"p": "a"}


async def test_only_a_reply_the_model_finished_is_cached(monkeypatch):
    calls = []

    def up(req):
        calls.append(1)
        finish = "length" if len(calls) <= 2 else "stop"
        return httpx.Response(200, json={"id": "c", "object": "chat.completion", "model": "kimi-x",
                                         "choices": [{"index": 0, "message": {"role": "assistant", "content": "The answer is being wri"},
                                                      "finish_reason": finish}],
                                         "usage": {"prompt_tokens": 9, "completion_tokens": 5}})

    gw = fake_gateway(monkeypatch, chat=Upstream(up))
    body = {"model": "kimi", "max_tokens": 5, "messages": [{"role": "user", "content": "question"}]}
    on = {"x-meritorder-cache": "on"}
    await post(gw, body, **on)
    await gw.drain()
    r = await post(gw, body, **on)
    assert r.headers["x-meritorder-backend"] == "kimi" and len(calls) == 2  # cut off by max_tokens: asked again
    await post(gw, body, **on)  # this one finished
    await gw.drain()
    r = await post(gw, body, **on)
    assert r.headers["x-meritorder-backend"] == "response-cache" and len(calls) == 3

    assert cacheable("anthropic", {"stop_reason": "end_turn"}) and cacheable("anthropic", {"stop_reason": "tool_use"})
    assert not cacheable("anthropic", {"stop_reason": "max_tokens"}) and not cacheable("anthropic", {"stop_reason": "refusal"})
    assert not cacheable("openai", {"choices": [{"finish_reason": "content_filter"}]}) and not cacheable("openai", {"choices": []})
    assert cacheable("openai", {"choices": [{"finish_reason": "tool_calls"}]}) and cacheable("transcription", {"text": "hi"})


def test_cache_key_has_the_routing_headers_and_a_scope_no_name_can_fake():
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    team, user = ResponseCacheConfig(scope="team"), ResponseCacheConfig(scope="user")
    k = cache_key("openai", body, "t", "alice", team, {"authorization": "Bearer x", "user-agent": "a"})
    assert k == cache_key("openai", body, "t", "alice", team) == cache_key("openai", body, "t", "alice", team, {"user-agent": "b"})
    for h, v in (("x-route-floor", "coding:4"), ("x-route-hint", "smart"), ("x-meritorder-priority", "low"),
                 ("x-meritorder-allowed-providers", "anthropic"), ("x-meritorder-zero-retention", "true")):
        assert cache_key("openai", body, "t", "alice", team, {h: v}) != k, h
    assert cache_key("openai", body, "t", "alice", team, {"x-route-hint": "Smart "}) == cache_key("openai", body, "t", "alice", team, {"x-route-hint": "smart"})
    # Team "a/b" and user "c" used to share a scope with team "a" and user "b/c".
    assert cache_key("openai", body, "a/b", "c", user) != cache_key("openai", body, "a", "b/c", user)
    assert cache_key("openai", body, "a/b", "c", user) != cache_key("openai", body, "a/b", "d", user)
    assert cache_key("openai", body, "a", "x", team) == cache_key("openai", body, "a", "y", team)


# ------------------------------------------------------------------ parallel tool calls on one index


def test_a_new_id_on_the_same_tool_index_is_another_call():
    def call(cid, arg, index=0):
        return chunk({"tool_calls": [{"index": index, "id": cid, "type": "function", "function": {"name": "read", "arguments": arg}}]})

    chunks = [chunk({"role": "assistant", "content": ""}), call("call_a", '{"p":"a"}'), call("call_b", '{"p":'),
              chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"b"}'}}]}), chunk({}, "tool_calls")]
    calls = openai_completion(chunks)["choices"][0]["message"]["tool_calls"]
    assert [(c["id"], c["function"]["arguments"]) for c in calls] == [("call_a", '{"p":"a"}'), ("call_b", '{"p":"b"}')]

    conv = OpenAIToAnthropicStream("m")
    out = [e.json() for c in chunks for e in conv.feed(event(c))] + [e.json() for e in conv.feed(SSEEvent(data="[DONE]"))]
    blocks = {d["index"]: d["content_block"]["id"] for d in out if d["type"] == "content_block_start"}
    args = {i: "".join(d["delta"]["partial_json"] for d in out if d["type"] == "content_block_delta" and d["index"] == i) for i in blocks}
    assert [(blocks[i], args[i]) for i in sorted(blocks)] == [("call_a", '{"p":"a"}'), ("call_b", '{"p":"b"}')]
    assert [d["index"] for d in out if d["type"] == "content_block_stop"] == [0, 1]

    conv = ChatToResponsesStream("m")
    out = [e for c in chunks for e in conv.feed(event(c))] + conv.feed(SSEEvent(data="[DONE]"))
    items = [i for i in conv.final["output"] if i["type"] == "function_call"]
    assert [(i["call_id"], i["arguments"]) for i in items] == [("call_a", '{"p":"a"}'), ("call_b", '{"p":"b"}')]

    # The usual way (each call its own index, the id only on its first chunk, or repeated) is one call each, as before.
    usual = [call("call_a", '{"p":', 0), call("call_a", '"a"}', 0), call("call_b", '{"p":"b"}', 1), chunk({}, "tool_calls")]
    calls = openai_completion(usual)["choices"][0]["message"]["tool_calls"]
    assert [(c["id"], c["function"]["arguments"]) for c in calls] == [("call_a", '{"p":"a"}'), ("call_b", '{"p":"b"}')]


async def test_a_long_reply_read_as_a_stream_and_cut_off_is_a_failure_not_half_a_reply(monkeypatch):
    backend = fake_gateway(monkeypatch).backends["kimi"]
    cut = [event(chunk({"role": "assistant", "content": ""})), event(chunk({"content": "Half an ans"}))]
    with pytest.raises(BackendError) as e:
        await backend._collect(UpstreamResponse(200, events=from_list(cut)))
    assert e.value.status == 502 and e.value.retryable
    whole = await backend._collect(UpstreamResponse(200, events=from_list([*cut, event(chunk({}, "stop")), SSEEvent(data="[DONE]")])))
    assert whole.body["choices"][0]["message"]["content"] == "Half an ans" and whole.body["choices"][0]["finish_reason"] == "stop"
