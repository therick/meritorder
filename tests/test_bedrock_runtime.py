"""Claude through Bedrock's bedrock-runtime endpoint (flavor: bedrock-runtime): the request's shape, AWS's event stream
in any cut, its errors, and the ids, prices and thinking rules that go with it. The endpoint is a fake; frames are built
here by the published framing, and read by botocore's own parser."""

import base64
import json
import struct
import zlib

import httpx
import pytest
from test_http_backend import ANTHROPIC_OK, Upstream, collect, wire

from meritorder import catalog
from meritorder.backends.auth import ApiKeyAuth, SigV4Auth, make_auth
from meritorder.backends.base import BackendError
from meritorder.cache_shaping import explicit_marker
from meritorder.config import BackendAuth, BackendConfig, ModelConfig, Route, batch_api, other_version
from meritorder.datapolicy import provider_of
from meritorder.failover import error_in
from meritorder.formats.sse import event
from meritorder.formats.thinking import fit_thinking
from meritorder.formats.translate import AnthropicToOpenAIStream, anthropic_to_openai_response
from meritorder.quality_data import model_keys

URL = "https://bedrock-runtime.us-east-1.amazonaws.com"
MODEL = "global.anthropic.claude-opus-5-6"


def cfg(**kw) -> BackendConfig:
    return BackendConfig(**{"name": "br", "format": "anthropic", "flavor": "bedrock-runtime", "base_url": URL, **kw})


def frame(payload: bytes, **headers) -> bytes:
    h = b"".join(struct.pack("!B", len(k)) + k.encode() + b"\x07" + struct.pack("!H", len(v)) + v.encode()
                 for k, v in ((":" + k.replace("_", "-"), v) for k, v in headers.items()))
    prelude = struct.pack("!II", 16 + len(h) + len(payload), len(h))
    head = prelude + struct.pack("!I", zlib.crc32(prelude))
    return head + h + payload + struct.pack("!I", zlib.crc32(head + h + payload))


def chunk(data: dict) -> bytes:
    return frame(json.dumps({"bytes": base64.b64encode(json.dumps(data).encode()).decode(), "p": "abc"}).encode(),
                 event_type="chunk", content_type="application/json", message_type="event")


REPLY = [{"type": "message_start", "message": {**ANTHROPIC_OK, "content": [], "stop_reason": None, "usage": {"input_tokens": 10, "output_tokens": 1}}},
         {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
         {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "héllo"}},
         {"type": "content_block_stop", "index": 0},
         {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 2}},
         {"type": "message_stop", "amazon-bedrock-invocationMetrics": {"inputTokenCount": 10}}]


def stream(raw: bytes, size: int = 0) -> httpx.Response:
    async def gen():
        for i in range(0, len(raw), size or len(raw)):
            yield raw[i:i + (size or len(raw))]
    return httpx.Response(200, headers={"content-type": "application/vnd.amazon.eventstream"}, content=gen())


async def test_request_shape():
    up = Upstream(httpx.Response(200, json=ANTHROPIC_OK))
    b = wire(cfg(), up)
    body = {"model": MODEL, "stream": False, "max_tokens": 9, "cache_control": {"type": "ephemeral", "ttl": "1h"},
            "messages": [{"role": "user", "content": "hi"}]}
    resp = await b.send(body, False, {"anthropic-beta": "b1, b2", "anthropic-version": "2026-10-21"})
    req, sent = up.requests[0], up.body()
    assert str(req.url) == f"{URL}/model/{MODEL}/invoke" and resp.body["content"][0]["text"] == "hello"
    assert sent == {"anthropic_version": "bedrock-2023-05-31", "anthropic_beta": ["b1", "b2"], "max_tokens": 9, "messages": [
        {"role": "user", "content": [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral", "ttl": "1h"}}]}]}
    assert "anthropic-version" not in req.headers and "anthropic-beta" not in req.headers
    assert body["messages"][0]["content"] == "hi" and "cache_control" in body  # the caller's request is as it was
    assert await b.count_tokens({"model": MODEL}, {}) is None
    await b.send({"model": "arn:aws:bedrock:us-east-1:1:inference-profile/x.v1:0", "messages": []}, False, {})
    assert up.requests[1].url.raw_path == b"/model/arn%3Aaws%3Abedrock%3Aus-east-1%3A1%3Ainference-profile%2Fx.v1%3A0/invoke"


@pytest.mark.parametrize("size", [0, 1, 7, 100])
async def test_stream_however_it_is_cut(size):
    up = Upstream(stream(b"".join(map(chunk, REPLY)), size))
    resp = await wire(cfg(), up).send({"model": MODEL, "messages": []}, True, {})
    evs = await collect(resp.events)
    assert str(up.requests[0].url).endswith("/invoke-with-response-stream") and "stream" not in up.body()
    assert [e.event for e in evs] == [r["type"] for r in REPLY]
    assert evs[2].json()["delta"]["text"] == "héllo" and evs[-1].json() == {"type": "message_stop"}


async def test_long_reply_is_streamed_and_assembled():
    up = Upstream(stream(b"".join(map(chunk, REPLY)), 50))
    resp = await wire(cfg(), up).send({"model": MODEL, "max_tokens": 64000, "messages": []}, False, {})
    assert resp.body["content"][0]["text"] == "héllo" and resp.body["usage"]["output_tokens"] == 2


@pytest.mark.parametrize("raw, status", [
    (frame(b'{"message":"slow down"}', exception_type="throttlingException", message_type="exception"), 429),
    (frame(b'{"message":"busy"}', exception_type="serviceUnavailableException", message_type="exception"), 529),
    (frame(b'{"originalMessage":"bad"}', exception_type="modelStreamErrorException", message_type="exception"), 500),
    (frame(b'{"message":"no"}', exception_type="validationException", message_type="exception"), 400),
    (frame(b"", error_code="InternalFailure", error_message="oops", message_type="error"), 500),
])
async def test_errors_in_the_stream(raw, status):
    resp = await wire(cfg(), Upstream(stream(chunk(REPLY[0]) + raw))).send({"model": MODEL, "messages": []}, True, {})
    evs = await collect(resp.events)
    assert evs[-1].event == "error"
    got, message = error_in(evs[-1].json(), "anthropic")
    assert got == status and message in ("slow down", "busy", "bad", "no", "oops")


async def test_a_damaged_frame_ends_the_stream_like_a_lost_connection():
    raw = bytearray(chunk(REPLY[0]) + chunk(REPLY[2]))
    raw[-6] ^= 1
    resp = await wire(cfg(), Upstream(stream(bytes(raw)))).send({"model": MODEL, "messages": []}, True, {})
    with pytest.raises(httpx.ReadError, match="unreadable event stream"):
        await collect(resp.events)


@pytest.mark.parametrize("sent, kind, status, retryable", [
    (429, "ThrottlingException", 429, True), (400, "ServiceQuotaExceededException", 429, True),
    (424, "ModelErrorException:http://internal.amazon.com/coral/x/", 502, True), (400, "ValidationException", 400, False),
    (403, "AccessDeniedException", 403, False),
])
async def test_http_errors(sent, kind, status, retryable):
    up = Upstream(httpx.Response(sent, headers={"x-amzn-errortype": kind}, json={"message": "why"}))
    with pytest.raises(BackendError) as e:
        await wire(cfg(), up).send({"model": MODEL, "messages": []}, False, {})
    assert (e.value.status, e.value.retryable, e.value.said) == (status, retryable, "why")


@pytest.mark.parametrize("c", [cfg(), cfg(flavor="standard", base_url="https://bedrock-mantle.us-east-1.api.aws/anthropic")])
@pytest.mark.parametrize("sent, said", [
    (403, "anthropic.claude-haiku-5-5 is not available for this account. You can explore other available models on Amazon Bedrock."),
    (400, "data retention mode 'default' is not available for this model"),
    (403, "Model access is denied due to IAM user or service role is not authorized to perform the required AWS Marketplace "
          "actions (aws-marketplace:ViewSubscriptions, aws-marketplace:Subscribe) to enable access to this model."),
])
async def test_a_model_closed_to_the_account_is_skipped_alone(c, sent, said):
    b = wire(c, Upstream(httpx.Response(sent, json={"message": said})))
    with pytest.raises(BackendError) as e:
        await b.send({"model": "global.anthropic.claude-haiku-5-5", "messages": []}, False, {})
    assert e.value.status == 404
    b.record_failure(0, "haiku", e.value.status, message=e.value.message, body=e.value.body, who="a", said=e.value.said)
    assert not b.healthy(1, "haiku") and b.healthy(1, "sonnet")


CC = {"type": "ephemeral"}


@pytest.mark.parametrize("messages, where", [
    ([{"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "tool_result", "tool_use_id": "t", "content": "b"}]}], (0, 1)),
    ([{"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": " "}]}], (0, 0)),
    ([{"role": "user", "content": "q"}, {"role": "assistant", "content": [{"type": "thinking", "thinking": "", "signature": "s"}]}], (0, 0)),
    ([], None),
])
def test_the_marker_goes_on_the_last_block_that_can_carry_one(messages, where):
    before = json.dumps(messages)
    out = explicit_marker({"messages": messages, "cache_control": CC})
    marked = [(i, j) for i, m in enumerate(out["messages"]) for j, b in enumerate(m["content"]) if isinstance(b, dict) and "cache_control" in b]
    assert marked == ([where] if where else []) and "cache_control" not in out and json.dumps(messages) == before


def test_config_and_sign_in(monkeypatch):
    c = cfg(auth=BackendAuth(type="aws_sigv4"))
    assert c.auth.service == "bedrock" and provider_of(c) == "bedrock"
    assert batch_api(cfg(auth=BackendAuth(type="aws_sigv4"), batch={"bucket": "s3://b", "role_arn": "r"})) == ("bedrock", "")
    with pytest.raises(ValueError, match="needs format: anthropic"):
        cfg(format="openai")
    with pytest.raises(ValueError, match="needs flavor: bedrock-runtime"):
        cfg(flavor="standard")
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    assert isinstance(make_auth(c.auth), SigV4Auth)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "fake")
    a = make_auth(c.auth)
    assert isinstance(a, ApiKeyAuth) and (a.header, a.prefix) == ("authorization", "Bearer ")
    assert make_auth(BackendAuth(type="aws_sigv4")).header == "x-api-key"  # bedrock-mantle, as before
    assert isinstance(make_auth(BackendAuth(type="aws_sigv4", service="s3")), SigV4Auth)


def test_ids_and_prices():
    m = ModelConfig(name="claude-opus", routes=[Route(backend="br", model=MODEL)])
    assert not other_version(m, "claude-opus-5-6") and other_version(m, "claude-opus-5-5")
    assert "claude-opus-5-6" in model_keys(m)
    assert catalog.price_source(cfg()) == ("litellm", "")  # its ids are the list's own keys, us. and global. priced apart
    mantle = BackendConfig(name="b", format="anthropic", base_url="https://bedrock-mantle.us-east-1.api.aws/anthropic")
    assert catalog.price_source(mantle) == ("litellm", "bedrock_mantle/")  # in-region: 10% over the global price


async def test_discover_lists_the_inference_profiles(monkeypatch):
    seen = []

    def answer(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"inferenceProfileSummaries": [{"inferenceProfileId": i} for i in ("us.meta.llama", MODEL)]})

    real = httpx.AsyncClient
    monkeypatch.setattr(catalog.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer)))
    assert await catalog.discover(None, {"br": wire(cfg(), Upstream())}) == {"br": [MODEL]}
    assert seen == ["https://bedrock.us-east-1.amazonaws.com/inference-profiles?maxResults=1000&type=SYSTEM_DEFINED"]


@pytest.mark.parametrize("kind", ["disabled", "between_tools"])
@pytest.mark.parametrize("model", ["claude-sonnet-5-6", MODEL])
def test_thinking_off_on_5_6_is_low_effort(kind, model):
    up = {"thinking": {"type": kind}}
    assert fit_thinking(up, model, ["low", "medium", "high"]) and up == {"output_config": {"effort": "low"}}


def test_between_tools_stays_on_sonnet_5_5():
    up = {"thinking": {"type": "between_tools"}}
    assert fit_thinking(up, "claude-sonnet-5-5", ["low"]) is None and up == {"thinking": {"type": "between_tools"}}


def test_a_reply_that_missed_its_schema_is_never_a_finished_tool_call():
    resp = {**ANTHROPIC_OK, "stop_reason": "schema_enforcement_failed", "content": [{"type": "tool_use", "id": "t", "name": "f", "input": {}}]}
    assert anthropic_to_openai_response(resp, "m")["choices"][0]["finish_reason"] == "length"
    s = AnthropicToOpenAIStream("m", False)
    s.feed(event({"type": "message_delta", "delta": {"stop_reason": "schema_enforcement_failed"}, "usage": {"output_tokens": 1}}))
    assert s.finish == "length"
