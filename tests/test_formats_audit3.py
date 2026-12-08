"""Third audit, formats: usage counted from Chat Completions replies (thinking outside completion_tokens, usage sent in
several chunks), streamed replies assembled whole, the WebSocket's memory of a turn, files on their way to Gemini,
compression rules on skipped tools, Anthropic blocks with no Chat part, cached replies replayed as streams, malformed
shapes at the door, JSON mode and n, tool history without tools on a Claude route, cut-off Responses tool calls, and a
cut-off Responses stream's error event."""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import TEST_KEY, auth, ledger  # noqa: F401
from test_api_fidelity import chunk, fake_gateway
from test_http_backend import Upstream, post, stream_response
from test_responses_ws import connect, said, spy

from meritorder.app import create_app
from meritorder.compression import CompressionConfig, compress_tool_results
from meritorder.config import StoredResponsesConfig
from meritorder.formats.assemble import openai_completion
from meritorder.formats.gemini_upstream import chat_to_gemini_request
from meritorder.formats.responses import ChatToResponsesStream, ResponsesError, responses_to_chat
from meritorder.formats.responses_upstream import ResponsesToChatStream, chat_to_responses_request, responses_to_chat_completion
from meritorder.formats.shapes import bad_shape
from meritorder.formats.sse import event
from meritorder.formats.translate import (
    JSON_OBJECT_INSTRUCTION,
    OpenAIToAnthropicStream,
    TranslationError,
    UsageTracker,
    anthropic_to_openai_request,
    check_choices,
    check_file_ids,
    openai_to_anthropic_request,
    openai_to_anthropic_response,
    usage_from_openai,
)
from meritorder.response_cache import replay_stream


@pytest.fixture
async def http(gateway):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gateway)), base_url="http://test") as c:
        yield c


# ---------------------------------------------------------------- S1: thinking outside completion_tokens

# Vertex's OpenAI-compatible endpoint, google/gemini-4-carbon, reasoning_effort medium, 8 December 2026.
VERTEX = {"completion_tokens": 6, "completion_tokens_details": {"reasoning_tokens": 187}, "prompt_tokens": 49, "total_tokens": 242}
VERTEX_STREAMED = {"completion_tokens": 6, "completion_tokens_details": {"reasoning_tokens": 361}, "prompt_tokens": 49, "total_tokens": 416}


def test_thinking_left_out_of_completion_tokens_is_counted_as_output():
    u = usage_from_openai(VERTEX)
    assert (u.input_tokens, u.output_tokens, u.reasoning_tokens) == (49, 193, 187)
    assert u.total_tokens == 242
    u = usage_from_openai(VERTEX_STREAMED)
    assert (u.input_tokens, u.output_tokens, u.reasoning_tokens) == (49, 367, 361)
    # No details at all (the shape forum threads report for the same endpoint): the whole difference is output.
    assert usage_from_openai({"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 620}).output_tokens == 520


@pytest.mark.parametrize("usage, output", [
    # OpenAI, Azure: reasoning inside completion_tokens, total = prompt + completion.
    ({"prompt_tokens": 100, "completion_tokens": 500, "total_tokens": 600, "completion_tokens_details": {"reasoning_tokens": 450}}, 500),
    # OpenRouter: cached tokens inside prompt_tokens, a cost alongside.
    ({"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050, "cost": 0.001,
      "prompt_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 0}, "completion_tokens_details": {"reasoning_tokens": 0}}, 50),
    # DeepSeek: its own cache fields next to the standard ones.
    ({"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050, "prompt_cache_hit_tokens": 900, "prompt_cache_miss_tokens": 100,
      "prompt_tokens_details": {"cached_tokens": 900}}, 50),
    # Mistral: no details.
    ({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}, 5),
    # No total (some self-hosted servers), and a total that is plainly wrong: completion stands.
    ({"prompt_tokens": 10, "completion_tokens": 5}, 5),
    ({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 0}, 5),
    ({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": "x"}, 5),
    # A prompt count that left the cached part out: the difference is the cache, not output.
    ({"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 1050, "prompt_tokens_details": {"cached_tokens": 900}}, 50),
    # Reasoning reported, and a total larger than it explains: only the reasoning is added.
    ({"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 1000, "completion_tokens_details": {"reasoning_tokens": 200}}, 250),
])
def test_the_rule_changes_nothing_where_the_total_adds_up_and_cant_overcount(usage, output):
    assert usage_from_openai(usage).output_tokens == output


def vertex_reply(req):
    return httpx.Response(200, json={"id": "c1", "object": "chat.completion", "created": 1, "model": "kimi-x", "usage": VERTEX,
                                     "choices": [{"index": 0, "message": {"role": "assistant", "content": "Paris."}, "finish_reason": "stop"}]})


def vertex_stream(req):
    parts = [chunk({"role": "assistant", "content": "Paris."}), chunk({}, "stop"), {**chunk(), "choices": [], "usage": VERTEX_STREAMED}]
    return stream_response(("".join(f"data: {json.dumps(d)}\n\n" for d in parts) + "data: [DONE]\n\n").encode())


async def test_the_ledger_the_header_and_a_translated_reply_use_the_corrected_output(monkeypatch):
    gw = fake_gateway(monkeypatch, chat=Upstream(vertex_reply))
    ask = {"model": "kimi", "max_tokens": 1000, "messages": [{"role": "user", "content": "capital of France?"}]}
    r = await post(gw, ask)
    assert r.status_code == 200
    row = (await ledger(gw))[-1]
    assert (row["input_tokens"], row["output_tokens"]) == (49, 193)
    cost = (49 * 1 + 193 * 4) / 1e6  # kimi's price: $1 in, $4 out per million
    assert row["actual_cost"] == pytest.approx(cost) and float(r.headers["x-meritorder-cost-usd"]) == pytest.approx(cost, abs=1e-6)
    # A Messages client's usage is made from the count: it says what was billed.
    r = await post(gw, ask, path="/v1/messages")
    assert r.json()["usage"]["output_tokens"] == 193
    # Streamed: the usage chunk's numbers, corrected the same way.
    gw = fake_gateway(monkeypatch, chat=Upstream(vertex_stream))
    r = await post(gw, {**ask, "stream": True})
    assert r.status_code == 200 and "Paris." in r.text
    row = (await ledger(gw))[-1]
    assert (row["input_tokens"], row["output_tokens"]) == (49, 367)
    assert row["actual_cost"] == pytest.approx((49 * 1 + 367 * 4) / 1e6)


# ---------------------------------------------------------------- S2: usage sent in several chunks


def test_usage_from_two_chunks_is_the_latest_not_the_larger_of_each_field():
    t = UsageTracker("openai")
    t.feed(event({"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 0}}))  # the prompt's count first
    assert t.usage.prompt_tokens == 1000 and not t.output_reported
    t.feed(event({"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 50, "prompt_tokens_details": {"cached_tokens": 900}}}))
    assert (t.usage.input_tokens, t.usage.cache_read_tokens, t.usage.output_tokens) == (100, 900, 50)
    assert t.usage.prompt_tokens == 1000 and t.output_reported


def test_a_usage_report_without_a_prompt_count_adds_to_what_is_known_and_a_cost_is_kept():
    t = UsageTracker("openai")
    t.feed(event({"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 0, "cost": 0.5}}))
    t.feed(event({"choices": [], "usage": {"completion_tokens": 70}}))
    assert (t.usage.prompt_tokens, t.usage.output_tokens, t.usage.billed_usd) == (1000, 70, 0.5)
    t.feed(event({"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 80}}))
    assert (t.usage.output_tokens, t.usage.billed_usd) == (80, 0.5)


def test_the_stream_converters_count_the_same_way():
    reports = [{"prompt_tokens": 1000, "completion_tokens": 0},
               {"prompt_tokens": 1000, "completion_tokens": 50, "prompt_tokens_details": {"cached_tokens": 900}}]
    to_claude, to_responses = OpenAIToAnthropicStream("m"), ChatToResponsesStream("m")
    for u in reports:
        to_claude.feed(event({"choices": [], "usage": u}))
        to_responses.feed(event({"choices": [], "usage": u}))
    assert to_claude.usage.prompt_tokens == 1000 and to_responses.usage.prompt_tokens == 1000


# ---------------------------------------------------------------- B2: a streamed reply assembled whole

LOGPROBS = {"content": [{"token": "Hi", "logprob": -0.01, "bytes": [72, 105], "top_logprobs": []}], "refusal": None}
CITATION = {"type": "url_citation", "url_citation": {"url": "https://example.com", "title": "t", "start_index": 0, "end_index": 2}}


def logprobs_upstream(req):
    body = json.loads(req.content)
    assert body.get("stream") is True and body.get("logprobs") is True  # the gateway asked the provider for both
    first = chunk({"role": "assistant", "content": "Hi"})
    first["choices"][0]["logprobs"] = LOGPROBS
    last = chunk({}, "stop", usage={"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6})
    parts = (first, chunk({"annotations": [CITATION]}), last)
    return stream_response(("".join(f"data: {json.dumps(d)}\n\n" for d in parts) + "data: [DONE]\n\n").encode())


async def test_a_non_streaming_request_read_as_a_stream_keeps_logprobs_and_annotations(monkeypatch):
    gw = fake_gateway(monkeypatch, chat=Upstream(logprobs_upstream))
    # No max_tokens: the reply "may run long", so the gateway streams from the provider and assembles (backends/http.py).
    r = await post(gw, {"model": "kimi", "logprobs": True, "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    choice = r.json()["choices"][0]
    assert choice["logprobs"] == LOGPROBS
    assert choice["message"]["annotations"] == [CITATION] and choice["message"]["content"] == "Hi"


def test_openai_completion_keeps_logprobs_audio_and_unknown_fields():
    one, two = chunk({"content": "Hi"}), chunk({"content": " there", "audio": {"id": "a1", "data": "AAAA", "transcript": "Hi"}})
    one["choices"][0]["logprobs"] = LOGPROBS
    two["choices"][0]["logprobs"] = {"content": [{"token": " there", "logprob": -0.2}], "refusal": None}
    three = chunk({"audio": {"data": "BBBB", "transcript": " there", "expires_at": 9}, "vendor_note": "x", "annotations": [CITATION]})
    four = chunk({"annotations": [CITATION]}, "stop")
    four["choices"][0]["native_finish_reason"] = "STOP"
    out = openai_completion([one, two, three, four])["choices"][0]
    assert [t["token"] for t in out["logprobs"]["content"]] == ["Hi", " there"] and out["logprobs"]["refusal"] is None
    assert out["message"]["audio"] == {"id": "a1", "data": "AAAABBBB", "transcript": "Hi there", "expires_at": 9}
    assert out["message"]["annotations"] == [CITATION, CITATION] and out["message"]["vendor_note"] == "x"
    assert out["native_finish_reason"] == "STOP" and out["finish_reason"] == "stop" and out["message"]["content"] == "Hi there"
    # A reply with none of these is as before.
    assert openai_completion([chunk({"content": "a"}), chunk({}, "stop")])["choices"] == [
        {"index": 0, "message": {"role": "assistant", "content": "a"}, "finish_reason": "stop"}]


# ---------------------------------------------------------------- B3: the WebSocket's memory of a turn


async def test_a_store_false_turn_after_a_stored_one_keeps_the_stored_history(gateway, monkeypatch):
    monkeypatch.setenv("MERITORDER_RESPONSES_KEY", "test-responses-key")
    gateway.cfg.team("default").stored_responses = StoredResponsesConfig(enabled=True, retention_days=30)
    sent = spy(gateway)
    ws = await connect(gateway).open()
    one = await ws.turn(model="small", input="first question")  # store defaults to true: kept by the gateway
    assert one[-1]["type"] == "response.completed" and one[-1]["response"]["store"] is True
    two = await ws.turn(model="small", input="second question", previous_response_id=one[-1]["response"]["id"], store=False)
    assert two[-1]["type"] == "response.completed" and two[-1]["response"]["store"] is False
    assert said(sent[1]) == ["first question", "second question"]  # rebuilt from what was stored
    three = await ws.turn(model="small", input="third question", previous_response_id=two[-1]["response"]["id"], store=False)
    assert three[-1]["type"] == "response.completed", three
    four = await ws.turn(model="small", input="fourth question", previous_response_id=three[-1]["response"]["id"], store=False)
    await ws.close()
    assert said(sent[2]) == ["first question", "second question", "third question"]
    assert four[-1]["type"] == "response.completed" and said(sent[3])[0] == "first question" and len(said(sent[3])) == 4


# ---------------------------------------------------------------- B4: files on their way to Gemini, and OpenAI file ids


def test_gemini_gets_a_url_document_as_file_data():
    # An Anthropic client's URL document (or a Responses client's file_url), on its way to a backend with api: gemini.
    chat = anthropic_to_openai_request({"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": [
        {"type": "document", "source": {"type": "url", "url": "https://example.com/report.pdf"}}, {"type": "text", "text": "summarize"}]}]})
    assert chat["messages"][0]["content"][0] == {"type": "file", "file": {"filename": "report.pdf", "file_data": "https://example.com/report.pdf"}}
    part = chat_to_gemini_request(chat)["contents"][0]["parts"][0]
    assert part == {"fileData": {"mimeType": "application/pdf", "fileUri": "https://example.com/report.pdf"}}
    chat = responses_to_chat({"model": "m", "input": [{"role": "user", "content": [{"type": "input_file", "file_url": "https://example.com/notes.txt"}]}]})
    assert chat_to_gemini_request(chat)["contents"][0]["parts"][0] == {"fileData": {"mimeType": "text/plain", "fileUri": "https://example.com/notes.txt"}}
    # Bytes still go inline.
    inline = {"model": "m", "messages": [{"role": "user", "content": [{"type": "file", "file": {"filename": "a.pdf", "file_data": "data:application/pdf;base64,AAAA"}}]}]}
    assert chat_to_gemini_request(inline)["contents"][0]["parts"][0] == {"inlineData": {"mimeType": "application/pdf", "data": "AAAA"}}


def test_an_openai_file_id_is_refused_where_it_cant_be_opened():
    image = responses_to_chat({"model": "m", "input": [{"role": "user", "content": [{"type": "input_image", "file_id": "file-abc123"}]}]})
    file = {"model": "m", "messages": [{"role": "user", "content": [{"type": "file", "file": {"file_id": "file-abc123"}}]}]}
    for convert in (chat_to_gemini_request, lambda b: openai_to_anthropic_request(b, 100), lambda b: check_file_ids(b, "openai", "chat"),
                    lambda b: check_file_ids(b, "openai", "gemini")):
        with pytest.raises(TranslationError, match="file-abc123"):
            convert(image)
    for convert in (chat_to_gemini_request, lambda b: openai_to_anthropic_request(b, 100), lambda b: check_file_ids(b, "openai", "gemini")):
        with pytest.raises(TranslationError, match="file-abc123"):
            convert(file)
    # A Chat Completions backend takes a file part by id as the client sent it; the Responses API gets the image's id back.
    check_file_ids(file, "openai", "chat")
    check_file_ids(image, "openai", "responses")
    assert chat_to_responses_request(image)["input"][0]["content"] == [{"type": "input_image", "file_id": "file-abc123"}]


async def test_an_image_by_file_id_is_a_400_that_names_it(gateway, http):
    for model in ("small", "big"):
        r = await http.post("/v1/responses", headers=auth(), json={"model": model, "input": [
            {"role": "user", "content": [{"type": "input_image", "file_id": "file-abc123"}, {"type": "input_text", "text": "what is it?"}]}]})
        assert r.status_code == 400 and "file-abc123" in r.json()["error"]["message"], r.text


# ---------------------------------------------------------------- B5: the rules leave skipped tools' results alone

PY = "import os\n\n\ndef a():\n    return 1   \n\n\ndef b():\n    return 2\n\n\n" + "\n\n\n".join(f"def f{i}():\n    return {i}" for i in range(3000))


def tool_body(fmt: str, tool: str, text: str) -> dict:
    if fmt == "openai":
        return {"messages": [{"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": tool, "arguments": "{}"}}]},
                             {"role": "tool", "tool_call_id": "c1", "content": text}]}
    return {"messages": [{"role": "assistant", "content": [{"type": "tool_use", "id": "c1", "name": tool, "input": {}}]},
                         {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": text}]}]}


def result_text(body: dict, fmt: str) -> str:
    return body["messages"][1]["content"] if fmt == "openai" else body["messages"][1]["content"][0]["content"]


@pytest.mark.parametrize("fmt, tool", [("openai", "read_file"), ("anthropic", "Read"), ("openai", "view"), ("anthropic", "str_replace_based_edit_tool")])
def test_the_rules_leave_a_file_read_exactly_as_it_came(fmt, tool):
    cfg = CompressionConfig(enabled=True)
    assert len(PY) > cfg.max_chars  # long enough for every rule, head and tail included
    out, result = compress_tool_results(tool_body(fmt, tool, PY), fmt, cfg)
    assert result_text(out, fmt) == PY and result.removed_chars_new == 0


@pytest.mark.parametrize("fmt", ["openai", "anthropic"])
def test_the_rules_still_shorten_other_tools_and_follow_the_teams_own_list(fmt):
    cfg = CompressionConfig(enabled=True)
    out, result = compress_tool_results(tool_body(fmt, "Bash", PY), fmt, cfg)
    sent = result_text(out, fmt)
    assert len(sent) < len(PY) and "omitted by Merit Order" in sent and "return 1   \n" not in sent and result.removed_chars_new > 0
    cfg = CompressionConfig(enabled=True, model={"skip_tools": ["ba*"]})
    assert result_text(compress_tool_results(tool_body(fmt, "Bash", PY), fmt, cfg)[0], fmt) == PY
    assert result_text(compress_tool_results(tool_body(fmt, "read_file", PY), fmt, cfg)[0], fmt) != PY


# ---------------------------------------------------------------- B6: Anthropic blocks with no Chat Completions part

HIT = {"type": "search_result", "source": "https://kb.example/refunds", "title": "Refund policy",
       "content": [{"type": "text", "text": "Refunds are issued within 14 days."}], "citations": {"enabled": True}}


def test_search_results_in_a_tool_result_reach_a_chat_backend_as_text():
    body = {"model": "m", "max_tokens": 100, "messages": [
        {"role": "user", "content": "what is the refund window?"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "kb_search", "input": {"q": "refund"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [HIT, {**HIT, "title": "Returns"}]}]}],
        "tools": [{"name": "kb_search", "input_schema": {"type": "object"}}]}
    out = anthropic_to_openai_request(body)
    tool = next(m for m in out["messages"] if m["role"] == "tool")
    assert tool["content"] == ("Search result: Refund policy\nSource: https://kb.example/refunds\nRefunds are issued within 14 days.\n"
                               "Search result: Returns\nSource: https://kb.example/refunds\nRefunds are issued within 14 days.")
    assert [m["role"] for m in out["messages"]] == ["user", "assistant", "tool"]  # text, not an attachment that follows


def test_search_results_in_a_user_turn_reach_a_chat_backend_as_text():
    out = anthropic_to_openai_request({"model": "m", "max_tokens": 9, "messages": [
        {"role": "user", "content": [{**HIT, "content": "Refunds are issued within 14 days."}, {"type": "text", "text": "what is the window?"}]}]})
    assert out["messages"][0]["content"] == ("Search result: Refund policy\nSource: https://kb.example/refunds\n"
                                             "Refunds are issued within 14 days.\n\nwhat is the window?")


def test_a_block_with_no_conversion_is_refused_by_name_and_a_tool_reference_is_text():
    for content in ([{"type": "container_upload", "file_id": "file_1"}], [{"type": "tool_result", "tool_use_id": "t", "content": [{"type": "mystery", "x": 1}]}]):
        with pytest.raises(TranslationError, match="container_upload|mystery"):
            anthropic_to_openai_request({"model": "m", "max_tokens": 9, "messages": [{"role": "user", "content": content}]})
    out = anthropic_to_openai_request({"model": "m", "max_tokens": 9, "messages": [
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [{"type": "tool_reference", "tool_name": "get_weather"}]}]}]})
    assert out["messages"][0] == {"role": "tool", "tool_call_id": "t", "content": "Tool found: get_weather"}


async def test_an_unknown_block_is_a_400_on_a_chat_backend_and_passes_to_claude(gateway, http):
    body = {"max_tokens": 50, "messages": [{"role": "user", "content": [{"type": "container_upload", "file_id": "file_1"}, {"type": "text", "text": "hi"}]}]}
    r = await http.post("/v1/messages", headers=auth(), json={"model": "small", **body})
    assert r.status_code == 400 and r.json()["type"] == "error" and "container_upload" in r.json()["error"]["message"], r.text
    r = await http.post("/v1/messages", headers=auth(), json={"model": "big", **body})  # Claude's own block, to Claude: untouched
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------- B7: a cached reply replayed as a stream

CACHED = {"id": "c", "created": 1, "model": "m", "choices": [
    {"index": 0, "message": {"role": "assistant", "content": "one", "reasoning_content": "thought", "annotations": [CITATION]},
     "finish_reason": "stop", "logprobs": LOGPROBS},
    {"index": 1, "message": {"role": "assistant", "content": None, "refusal": "no"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}


def test_a_cached_reply_is_replayed_with_every_choice_its_reasoning_and_usage():
    chunks = [json.loads(e.data) for e in replay_stream("openai", CACHED, include_usage=True) if e.data != "[DONE]"]
    said_by = {c["choices"][0]["index"]: c["choices"][0] for c in chunks if c["choices"] and c["choices"][0]["delta"]}
    assert said_by[0]["delta"] == {"role": "assistant", "content": "one", "reasoning_content": "thought", "annotations": [CITATION]}
    assert said_by[0]["logprobs"] == LOGPROBS
    assert said_by[1]["delta"] == {"role": "assistant", "content": "", "refusal": "no"}
    assert sorted(c["choices"][0]["index"] for c in chunks if c["choices"] and c["choices"][0]["finish_reason"] == "stop") == [0, 1]
    assert chunks[-1] == {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": [], "usage": CACHED["usage"]}
    # Without include_usage: no usage chunk, as the API has it.
    plain = replay_stream("openai", CACHED)
    assert not any("usage" in (e.json() or {}) for e in plain) and plain[-1].data == "[DONE]"
    # The whole of it reads back as the reply that was stored.
    whole = openai_completion(chunks)
    assert [c["message"].get("content") for c in whole["choices"]] == ["one", ""] and whole["choices"][1]["message"]["refusal"] == "no"


async def test_a_cache_hit_streams_the_usage_chunk_a_client_asked_for(gateway, http):
    ask = {"model": "small", "messages": [{"role": "user", "content": "say hi"}]}
    headers = {**auth(), "x-meritorder-cache": "on"}
    first = await http.post("/v1/chat/completions", headers=headers, json=ask)
    assert first.status_code == 200
    await gateway.drain()  # the entry is written after the reply
    again = await http.post("/v1/chat/completions", headers=headers, json={**ask, "stream": True, "stream_options": {"include_usage": True}})
    assert again.headers["x-meritorder-backend"] == "response-cache"
    chunks = [json.loads(line[6:]) for line in again.text.splitlines() if line.startswith("data: {")]
    assert {c["choices"][0]["index"] for c in chunks if c["choices"]} == {c["index"] for c in first.json()["choices"]}
    assert chunks[-1]["choices"] == [] and chunks[-1]["usage"] == first.json()["usage"]


# ---------------------------------------------------------------- B8: malformed shapes are 400s that name the field

U = {"role": "user", "content": "hi"}
CHAT = [
    {"messages": [U], "tool_choice": "auto"},
    {"messages": [U], "stop": None, "response_format": {"type": "text"}, "stream_options": None},
    {"messages": [U], "response_format": {"type": "json_object"}},
    {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}, "plain string part"]}]},
    {"messages": [U, {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": ""}}]},
                  {"role": "tool", "tool_call_id": "c1", "content": None}], "tools": [{"type": "function", "function": {"name": "f"}}]},
    {"messages": [U, {"role": "assistant", "content": [{"type": "refusal", "refusal": "no"}]}, U]},
    {"messages": [U], "tools": [{"type": "function", "function": {"name": "f", "parameters": None}}], "tool_choice": {"type": "allowed_tools", "allowed_tools": {"mode": "auto", "tools": []}}},
    {"messages": [U], "tools": [{"type": "custom", "custom": {"name": "c"}}]},
    {"messages": [U, {"role": "assistant", "content": "", "function_call": {"name": "f", "arguments": "{}"}}, {"role": "function", "name": "f", "content": "1"}]},
    {"messages": [{"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}}]}]},
    {"messages": [U], "reasoning_effort": "none", "max_completion_tokens": 5, "logprobs": True, "top_logprobs": 2},
    {"messages": [U], "metadata": None, "user": 5},
    {"messages": [U, None]},
    {"messages": [{"role": "user", "content": [None]}]},
    {"messages": [U], "tools": [None]},
    {"messages": [U], "tools": "x"},
    {"messages": [U, {"role": "assistant", "tool_calls": [None]}]},
    {"messages": [U, {"role": "assistant", "tool_calls": [{"id": "c", "function": None}]}]},
    {"messages": [U], "response_format": "json"},
    {"messages": [U], "stop": 5},
    {"messages": [U], "tool_choice": 5, "tools": [{"type": "function", "function": {"name": "f"}}]},
    {"messages": [U], "stream_options": "x"},
    {"messages": [U], "max_tokens": "ten"},
    {"messages": [U], "messages_extra": 1, "tools": [{"type": "function", "function": "f"}]},
    {"messages": [U], "metadata": "abc"},
    {"messages": [U], "stream": True, "stream_options": "yes"},
    {"messages": [U], "reasoning": {"effort": ["high"]}},
    {"messages": [U], "reasoning_effort": {"a": 1}},
]
MSG = [
    {"messages": [U], "system": "s", "tool_choice": {"type": "auto"}, "tools": [{"name": "f", "input_schema": {"type": "object"}}]},
    {"messages": [U], "system": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}], "thinking": {"type": "enabled", "budget_tokens": 2000}},
    {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "x"}, {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}], "is_error": True}]}]},
    {"messages": [U, {"role": "assistant", "content": [{"type": "thinking", "thinking": "t", "signature": "s"}, {"type": "tool_use", "id": "t1", "name": "f", "input": None}]},
                  {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1"}]}], "tools": [{"name": "f", "input_schema": {"type": "object"}}]},
    {"messages": [U], "tools": [{"type": "web_search_20250305", "name": "web_search"}], "metadata": None},
    {"messages": [U], "output_config": {"format": {"type": "json_schema", "schema": {"type": "object"}}, "effort": "high"}},
    {"messages": [U], "stop_sequences": ["a"], "temperature": 0.2, "top_k": 5},
    {"messages": [{"role": "user", "content": [{"type": "search_result", "source": "u", "title": "t", "content": [{"type": "text", "text": "x"}]}]}]},
    {"messages": [U, None]},
    {"messages": [{"role": "user", "content": ["str"]}]},
    {"messages": [{"role": "user", "content": [None]}]},
    {"messages": [{"role": "assistant", "content": [None]}, U]},
    {"messages": [U], "tools": [None]},
    {"messages": [U], "tools": "x"},
    {"messages": [U], "tool_choice": "any", "tools": [{"name": "f", "input_schema": {"type": "object"}}]},
    {"messages": [U], "system": 5},
    {"messages": [U], "system": [None]},
    {"messages": [U], "stop_sequences": "a"},
    {"messages": [U], "thinking": "on"},
    {"messages": [U], "metadata": "x"},
    {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [None]}]}]},
    {"messages": [{"role": "user", "content": [{"type": "document", "source": None}]}]},
    {"messages": [{"role": "user", "content": [{"type": "image", "source": "x"}]}]},
    {"messages": [U], "max_tokens": "ten"},
    {"messages": [U], "output_config": {"effort": ["high"]}},
    {"messages": [U], "output_config": {"effort": {"a": 1}}},
]
RESP = [
    {"input": "hi", "tool_choice": {"type": "allowed_tools", "mode": "auto", "tools": []}, "tools": [{"type": "function", "name": "f"}]},
    {"input": [{"type": "function_call", "call_id": "c", "name": "f", "arguments": ""}, {"type": "function_call_output", "call_id": "c", "output": None}]},
    {"input": [{"type": "reasoning", "summary": [], "encrypted_content": "x"}, {"role": "user", "content": "hi"}], "include": ["reasoning.encrypted_content"], "text": {"verbosity": "low"}},
    {"input": "hi", "text": {"format": {"type": "json_object"}}},
    {"input": "hi", "text": "x"},
    {"input": "hi", "tools": [None, "x"]},
    {"input": "hi", "tools": "x"},
    {"input": "hi", "tools": [{"type": "namespace", "name": "n", "tools": "x"}]},
    {"input": [{"type": "message", "role": 5, "content": "x"}]},
    {"input": [{"type": "custom_tool_call", "call_id": "c", "name": "p", "input": 5}, {"type": "custom_tool_call_output", "call_id": "c", "output": {"a": 1}}]},
    {"input": [{"type": "local_shell_call", "call_id": "c", "action": "x"}]},
    {"input": "hi", "tool_choice": 5, "tools": [{"type": "function", "name": "f"}]},
    {"input": "hi", "instructions": ["a"]},
    {"input": "hi", "max_output_tokens": "x"},
    {"input": [{"type": "image_generation_call", "result": 5}]},
    {"input": [{"type": "tool_search_output", "call_id": "c", "tools": "x"}]},
    {"input": "hi", "tools": [{"type": "custom", "name": "p", "format": "x"}]},
    {"input": "hi", "text": {"format": "json"}},
    {"input": "hi", "metadata": "abc"},
    {"input": "hi", "text": "plain"},
]
# What each malformed case must say, by endpoint and index: the field, by name.
NAMED = {
    ("/v1/chat/completions", 3): "messages[0].content[1]", ("/v1/chat/completions", 12): "messages[1]",
    ("/v1/chat/completions", 13): "messages[0].content[0]", ("/v1/chat/completions", 14): "tools[0]", ("/v1/chat/completions", 15): "tools",
    ("/v1/chat/completions", 16): "messages[1].tool_calls[0]", ("/v1/chat/completions", 18): "response_format", ("/v1/chat/completions", 19): "stop",
    ("/v1/chat/completions", 21): "stream_options", ("/v1/chat/completions", 22): "max_tokens", ("/v1/chat/completions", 23): "tools[0].function",
    ("/v1/chat/completions", 24): "metadata", ("/v1/chat/completions", 25): "stream_options",
    ("/v1/messages", 8): "messages[1]", ("/v1/messages", 9): "messages[0].content[0]", ("/v1/messages", 10): "messages[0].content[0]",
    ("/v1/messages", 11): "messages[0].content[0]", ("/v1/messages", 12): "tools[0]", ("/v1/messages", 13): "tools", ("/v1/messages", 14): "tool_choice",
    ("/v1/messages", 15): "system", ("/v1/messages", 16): "system[0]", ("/v1/messages", 17): "stop_sequences", ("/v1/messages", 18): "thinking",
    ("/v1/messages", 19): "metadata", ("/v1/messages", 20): "messages[0].content[0].content[0]", ("/v1/messages", 22): "messages[0].content[0].source",
    ("/v1/messages", 23): "max_tokens",
    ("/v1/responses", 4): "text", ("/v1/responses", 6): "tools", ("/v1/responses", 10): "input[0].action", ("/v1/responses", 12): "instructions",
    ("/v1/responses", 13): "max_output_tokens", ("/v1/responses", 17): "text.format",
    ("/v1/responses", 18): "metadata", ("/v1/responses", 19): "text",
}


@pytest.mark.parametrize("stream", [False, True])
async def test_odd_and_malformed_requests_are_never_a_500_and_the_malformed_ones_name_the_field(gateway, stream):
    if gateway.store.kind != "memory":
        pytest.skip("memory only")
    app = create_app(gateway=gateway)
    bad = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as c:
        for path, cases, extra in (("/v1/chat/completions", CHAT, {}), ("/v1/messages", MSG, {"max_tokens": 50}), ("/v1/responses", RESP, {})):
            for i, case in enumerate(cases):
                for model in ("big", "small", "auto"):
                    r = await c.post(path, json={"model": model, "stream": stream, **extra, **case}, headers={**auth(), "x-session-id": f"p{path}{i}{model}{stream}"})
                    named = NAMED.get((path, i))
                    if r.status_code >= 500 or (stream and r.status_code == 200 and "upstream stream failed" in r.text):
                        bad.append((path, i, model, r.status_code, r.text[:160]))
                    elif named is not None:
                        error = r.json().get("error") or {}
                        shaped = r.json().get("type") == "error" if path == "/v1/messages" else "type" in error  # the client's own format
                        if r.status_code != 400 or f"'{named}'" not in error.get("message", "").replace(f"{named} ", f"'{named}' ") or not shaped:
                            bad.append((path, i, model, r.status_code, r.text[:200]))
    assert not bad, bad


def test_bad_shape_passes_what_the_apis_allow():
    for body in CHAT[:3] + CHAT[4:12]:
        assert bad_shape({"model": "m", **body}, "openai") is None, body
    for body in MSG[:8]:
        assert bad_shape({"model": "m", "max_tokens": 5, **body}, "anthropic") is None, body
    assert bad_shape({"messages": [U], "max_tokens": 5.0}, "openai") is None
    assert bad_shape({"messages": [U], "max_tokens": True}, "openai") == "'max_tokens' must be a whole number, not a boolean"
    assert bad_shape({"messages": [U, None]}, "anthropic") == "'messages[1]' must be an object (a message), not null"


# ---------------------------------------------------------------- B9: JSON mode without a schema, and n


def test_json_object_reaches_claude_as_an_instruction_and_a_responses_request_carries_it():
    up = openai_to_anthropic_request({"model": "m", "messages": [{"role": "system", "content": "be brief"}, U], "response_format": {"type": "json_object"}}, 100)
    assert [b["text"] for b in up["system"]] == ["be brief", JSON_OBJECT_INSTRUCTION] and "output_config" not in up
    assert "system" not in openai_to_anthropic_request({"model": "m", "messages": [U], "response_format": {"type": "text"}}, 100)
    chat = responses_to_chat({"model": "m", "input": "hi", "text": {"format": {"type": "json_object"}}})
    assert chat["response_format"] == {"type": "json_object"}
    assert openai_to_anthropic_request(chat, 100)["system"] == [{"type": "text", "text": JSON_OBJECT_INSTRUCTION}]
    assert chat_to_responses_request(chat)["text"] == {"format": {"type": "json_object"}}
    assert chat_to_gemini_request(chat)["generationConfig"]["responseMimeType"] == "application/json"
    with pytest.raises(ResponsesError, match="text.format"):
        responses_to_chat({"model": "m", "input": "hi", "text": {"format": "json"}})


async def test_n_above_one_is_refused_by_name_where_one_reply_is_written(gateway, http):
    ask = {"n": 2, "messages": [U]}
    r = await http.post("/v1/chat/completions", headers=auth(), json={"model": "big", **ask})  # a Claude backend
    assert r.status_code == 400 and "'n': 2" in r.json()["error"]["message"], r.text
    r = await http.post("/v1/chat/completions", headers=auth(), json={"model": "small", **ask})  # Chat Completions: as sent
    assert r.status_code == 200, r.text
    r = await http.post("/v1/chat/completions", headers=auth(), json={"model": "big", "n": 1, "messages": [U]})
    assert r.status_code == 200
    for api in ("gemini", "responses"):
        with pytest.raises(TranslationError, match="'n': 3"):
            check_choices({"n": 3}, api)
    check_choices({"n": 3}, "chat")
    check_choices({"n": 1}, "gemini")


# ---------------------------------------------------------------- S3: tool history without tools, on a Claude route

CODEX = [{"role": "user", "content": "fix the bug"},
         {"type": "function_call", "call_id": "c1", "name": "exec_command", "arguments": "{\"cmd\":\"ls\"}"},
         {"type": "function_call_output", "call_id": "c1", "output": [{"type": "input_text", "text": "a.py"},
                                                                       {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}]}]


def test_tool_history_without_tools_reaches_claude_as_text():
    chat = responses_to_chat({"model": "big", "input": CODEX})
    chat["messages"].append({"role": "user", "content": "Summarize the conversation."})
    up = openai_to_anthropic_request(chat, 4096)
    kinds = [b["type"] for m in up["messages"] for b in m["content"]]
    assert "tool_use" not in kinds and "tool_result" not in kinds and "tools" not in up and "image" in kinds
    text = "\n".join(b["text"] for m in up["messages"] for b in m["content"] if b["type"] == "text")
    assert '[Called tool exec_command with input {"cmd":"ls"}]' in text and "[Result of tool exec_command]\na.py" in text
    assert [m["role"] for m in up["messages"]] == ["user", "assistant", "user"]
    # With tools, the blocks stay what they are.
    chat = responses_to_chat({"model": "big", "input": CODEX, "tools": [{"type": "function", "name": "exec_command", "parameters": {"type": "object"}}]})
    kinds = [b["type"] for m in openai_to_anthropic_request(chat, 4096)["messages"] for b in m["content"]]
    assert "tool_use" in kinds and "tool_result" in kinds


async def test_compaction_sends_the_requests_tools_never_to_be_called(gateway, http):
    sent = spy(gateway, "mock-anthropic")
    tools = [{"type": "function", "name": "exec_command", "parameters": {"type": "object"}}]
    r = await http.post("/v1/responses/compact", headers=auth(), json={"model": "big", "input": CODEX, "tools": tools})
    assert r.status_code == 200, r.text
    up = sent[-1]
    assert [t["name"] for t in up["tools"]] == ["exec_command"] and up["tool_choice"] == {"type": "none"}
    assert "tool_use" in [b["type"] for m in up["messages"] for b in m["content"]]
    r = await http.post("/v1/responses/compact", headers=auth(), json={"model": "big", "input": CODEX})  # no tools: as text
    assert r.status_code == 200, r.text
    assert "tools" not in sent[-1] and "tool_use" not in [b["type"] for m in sent[-1]["messages"] for b in m["content"]]


# ---------------------------------------------------------------- S4: a Responses call cut off by the output limit


def test_a_cut_off_responses_function_call_isnt_reported_as_a_finished_call():
    call = {"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "f", "arguments": "{\"path\": \"/tm", "status": "incomplete"}
    cut = {"id": "r", "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": [call]}
    assert responses_to_chat_completion(cut)["choices"][0]["finish_reason"] == "length"
    whole = {"id": "r", "status": "completed", "output": [{**call, "arguments": "{}", "status": "completed"}]}
    assert responses_to_chat_completion(whole)["choices"][0]["finish_reason"] == "tool_calls"
    # A finished call, then text cut off by the limit: the call stands.
    late = {**cut, "output": [{**call, "status": "completed"}, {"type": "message", "content": [{"type": "output_text", "text": "and"}]}]}
    assert responses_to_chat_completion(late)["choices"][0]["finish_reason"] == "tool_calls"
    stream = ResponsesToChatStream()
    stream.feed(event({"type": "response.created", "response": {"id": "r", "model": "m"}}))
    stream.feed(event({"type": "response.output_item.added", "output_index": 0, "item": {**call, "arguments": ""}}))
    out = stream.feed(event({"type": "response.incomplete", "response": cut}))
    assert json.loads(out[0].data)["choices"][0]["finish_reason"] == "length"
    # The Anthropic client's stop reason for it: max_tokens, not tool_use with half its input.
    assert openai_to_anthropic_response(responses_to_chat_completion(cut), "m")["stop_reason"] == "max_tokens"


# ---------------------------------------------------------------- a Responses stream cut off after content


def test_a_cut_off_responses_stream_sends_error_then_response_failed():
    conv = ChatToResponsesStream("m")
    conv.feed(event(chunk({"role": "assistant", "content": "Hel"})))
    kinds = [json.loads(e.data)["type"] for e in conv.fail_events("upstream stream failed: the stream ended early")]
    assert kinds == ["error", "response.failed"] and conv.fail_events("again") == []
    # The provider's own error event: the same two, once.
    conv = ChatToResponsesStream("m")
    out = conv.feed(event({"error": {"message": "overloaded", "type": "overloaded_error"}}))
    assert [json.loads(e.data)["type"] for e in out][-2:] == ["error", "response.failed"]
    assert [json.loads(e.data)["type"] for e in out].count("error") == 1


def cut_stream(req):
    parts = [chunk({"role": "assistant", "content": "Hel"}), chunk({"content": "lo"})]
    return stream_response("".join(f"data: {json.dumps(d)}\n\n" for d in parts).encode())  # no finish, no [DONE]


async def test_a_cut_off_stream_reaches_a_responses_client_as_error_then_failed(monkeypatch):
    gw = fake_gateway(monkeypatch, chat=Upstream(cut_stream))
    r = await post(gw, {"model": "kimi", "stream": True, "input": "hi"}, path="/v1/responses")
    kinds = [json.loads(line[6:])["type"] for line in r.text.splitlines() if line.startswith("data: {")]
    assert kinds[-2:] == ["error", "response.failed"], kinds
