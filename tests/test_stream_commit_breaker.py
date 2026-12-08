"""After the gateway commits to a stream (decision 91): the backend's circuit breaker still hears how the stream went,
keepalives are timed by what the client was sent, and a shutdown's drain waits for a cut stream's ledger write."""

from __future__ import annotations

import asyncio
import json
import time
import uuid

import httpx
from conftest import auth, ledger
from test_api_fidelity import chunk, fake_gateway
from test_http_backend import Upstream, post

from meritorder import failover
from meritorder.app import create_app

BODY = {"model": "kimi", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
OVERLOADED = {"error": {"message": "overloaded", "type": "server_error", "code": 529}}


def data(d: dict | str) -> bytes:
    return f"data: {d if isinstance(d, str) else json.dumps(d)}\n\n".encode()


def stream_of(*parts: bytes, wait: float = 0.0, every: float = 0.0):
    """An upstream that sends the role chunk, waits, then the parts (a pause before each)."""
    def up(request):
        async def gen():
            yield data(chunk({"role": "assistant", "content": ""}))
            await asyncio.sleep(wait)
            for p in parts:
                if every:
                    await asyncio.sleep(every)
                yield p
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=gen())
    return up


def breaker_calls(gw) -> tuple[list, list]:
    """What the gateway tells the kimi backend's breaker: (failures as (status, who), successes as the model)."""
    failed, worked = [], []
    real_failed, b = gw.backend_failed, gw.backends["kimi"]
    real_success = b.record_success

    def backend_failed(backend, model, e, served, who=None):
        failed.append((e.status, who))
        return real_failed(backend, model, e, served, who)

    def record_success(model=None):
        worked.append(model)
        return real_success(model)

    gw.backend_failed, b.record_success = backend_failed, record_success
    return failed, worked


async def asgi_stream(app, path: str, body: dict) -> tuple[int | None, list[tuple[float, bytes]]]:
    """POST through the ASGI app: the status, and each piece of the body with the time it was sent at (seconds from the
    request). httpx's ASGI transport hands a streamed body over only when it's complete."""
    raw = json.dumps(body).encode()
    headers = {**auth(), "x-session-id": uuid.uuid4().hex, "content-type": "application/json"}
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": path, "raw_path": path.encode(),
             "query_string": b"", "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
             "client": ("127.0.0.1", 1), "server": ("test", 80), "scheme": "http"}
    asked, never = [], asyncio.Event()
    t0, sent, status = time.monotonic(), [], {}

    async def receive():
        if not asked:
            asked.append(True)
            return {"type": "http.request", "body": raw, "more_body": False}
        await never.wait()

    async def send(msg):
        if msg["type"] == "http.response.start":
            status["code"] = msg["status"]
        elif msg["type"] == "http.response.body" and msg.get("body"):
            sent.append((time.monotonic() - t0, msg["body"]))

    await app(scope, receive, send)
    return status.get("code"), sent


# ------------------------------------------------------------------ the breaker


async def test_before_the_commit_an_overload_counts_against_the_backend(monkeypatch):
    gw = fake_gateway(monkeypatch, chat=Upstream(stream_of(data(OVERLOADED), data("[DONE]"), wait=0.1)))
    gw.cfg.routing.stream_commit_seconds = None
    failed, worked = breaker_calls(gw)
    r = await post(gw, BODY)
    assert r.status_code == 529 and failed == [(529, "alice")] and worked == []


async def test_after_the_commit_the_same_overload_counts_against_the_backend_too(monkeypatch):
    """The commit itself was the success (and cleared the breaker's count), and the error that followed in the stream
    was never counted: a backend that answered 200 and then failed every stream stayed in use."""
    gw = fake_gateway(monkeypatch, chat=Upstream(stream_of(data(OVERLOADED), data("[DONE]"), wait=0.15)))
    gw.cfg.routing.stream_commit_seconds = 0.05
    failed, worked = breaker_calls(gw)
    for _ in range(3):
        r = await post(gw, BODY)
        assert r.status_code == 200 and b'"error"' in r.content  # committed to: the client has the error in its stream
    assert [row["status"] for row in await ledger(gw)] == [529] * 3
    assert failed == [(529, "alice")] * 3 and worked == []
    out = gw.backends["kimi"].skipped(time.time(), "kimi-x")  # an overload: the model on this backend is skipped for a while
    assert out is not None and out.status == 529 and out.capacity


async def test_a_committed_stream_counts_as_a_success_when_its_content_starts(monkeypatch):
    gw = fake_gateway(monkeypatch, chat=Upstream(stream_of(data(chunk({"content": "Hello"})), data(chunk({}, "stop")), data("[DONE]"), wait=0.15)))
    gw.cfg.routing.stream_commit_seconds = 0.05
    failed, worked = breaker_calls(gw)
    real_start, after_commit = failover.start_stream, []

    async def start_stream(*a, **kw):
        resp = await real_start(*a, **kw)
        asyncio.get_running_loop().call_soon(lambda: after_commit.append((resp.content_started, list(worked))))
        return resp

    monkeypatch.setattr("meritorder.proxy.start_stream", start_stream)
    r = await post(gw, BODY)
    assert r.status_code == 200 and b"Hello" in r.content
    assert after_commit == [(False, [])]  # committed to with no content yet: nothing is counted for that
    assert worked == ["kimi-x"] and failed == []  # once, when the content came
    assert [row["status"] for row in await ledger(gw)] == [200]


async def test_a_stream_that_is_cut_off_counts_against_the_backend(monkeypatch):
    """Content, then the connection ends with no finish reason and no [DONE] (status 502 in the ledger)."""
    gw = fake_gateway(monkeypatch, chat=Upstream(stream_of(data(chunk({"content": "The answer is being wri"})))))
    failed, worked = breaker_calls(gw)
    for _ in range(2):
        await post(gw, BODY)
    assert [row["status"] for row in await ledger(gw)] == [502] * 2
    assert failed == [(502, "alice")] * 2
    assert worked == ["kimi-x"] * 2  # each had started: content came before the commit


async def test_a_client_error_in_a_stream_does_not_count_against_the_backend(monkeypatch):
    """As before the commit: only what would send a request to another backend is the backend's failure."""
    refused = {"error": {"message": "the request was refused", "type": "invalid_request_error", "code": 400}}
    gw = fake_gateway(monkeypatch, chat=Upstream(stream_of(data(refused), data("[DONE]"), wait=0.15)))
    gw.cfg.routing.stream_commit_seconds = 0.05
    failed, _ = breaker_calls(gw)
    await post(gw, BODY)
    assert [row["status"] for row in await ledger(gw)] == [400] and failed == []


# ------------------------------------------------------------------ keepalives


def reasoning(seconds: float = 0.8, every: float = 0.02):
    """A model that reasons for a while, saying so as it goes, then answers."""
    thinking = [data(chunk({"reasoning_content": "hmm "}))] * int(seconds / every)
    return stream_of(*thinking, data(chunk({"content": "Hello"})), data(chunk({}, "stop")), data("[DONE]"), every=every)


async def test_a_responses_client_gets_keepalives_while_the_model_streams_reasoning(monkeypatch):
    """The Responses stream has no event for a chat backend's reasoning, so the client is sent nothing while it lasts.
    The keepalive was timed on the backend's silence, and a backend sending reasoning every 20 ms is never silent."""
    gw = fake_gateway(monkeypatch, chat=Upstream(reasoning()))
    gw.cfg.routing.stream_commit_seconds, gw.cfg.routing.stream_keepalive_seconds = 0.05, 0.05
    status, sent = await asgi_stream(create_app(gateway=gw), "/v1/responses", {"model": "kimi", "stream": True, "input": "hi"})
    assert status == 200
    times = [t for t, _ in sent]
    body = b"".join(b for _, b in sent)
    assert max(b - a for a, b in zip(times, times[1:])) < 0.6  # it was 0.8 s and more: the whole of the reasoning
    assert body.count(b": keepalive") >= 5 and b"response.completed" in body and b"Hello" in body
    assert [row["status"] for row in await ledger(gw)] == [200]


async def test_a_chat_client_that_gets_the_reasoning_gets_no_keepalive_with_it(monkeypatch):
    gw = fake_gateway(monkeypatch, chat=Upstream(reasoning()))
    gw.cfg.routing.stream_commit_seconds, gw.cfg.routing.stream_keepalive_seconds = 0.05, 5
    status, sent = await asgi_stream(create_app(gateway=gw), "/v1/chat/completions", BODY)
    body = b"".join(b for _, b in sent)
    assert status == 200 and body.count(b"reasoning_content") == 40 and b": keepalive" not in body


async def test_no_keepalive_when_they_are_turned_off(monkeypatch):
    gw = fake_gateway(monkeypatch, chat=Upstream(reasoning(0.3)))
    gw.cfg.routing.stream_commit_seconds, gw.cfg.routing.stream_keepalive_seconds = 0.05, None
    status, sent = await asgi_stream(create_app(gateway=gw), "/v1/responses", {"model": "kimi", "stream": True, "input": "hi"})
    body = b"".join(b for _, b in sent)
    assert status == 200 and b"response.completed" in body and b": keepalive" not in body


# ------------------------------------------------------------------ the drain at shutdown


async def test_drain_waits_for_a_cut_streams_ledger_write_to_start(monkeypatch):
    """At shutdown the server cancels the streams still open and goes straight on to Gateway.drain(streams=5.0). A cut
    stream gives its in-flight slot back when its upstream is closed, and starts its ledger write a moment later (once
    the read under way is given up): a drain that looked in between saw nothing open and no task, and returned."""
    real_stop = failover.Reader.stop

    async def stop(self):
        try:
            await real_stop(self)
        finally:
            until = time.monotonic() + 0.2  # giving the read up takes a moment (here a long one), cancelled or not
            while time.monotonic() < until:
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:  # the request's task is cancelled: every wait in it ends at once
                    pass

    monkeypatch.setattr(failover.Reader, "stop", stop)
    words = [data(chunk({"content": "word "}))] * 2000
    gw = fake_gateway(monkeypatch, chat=Upstream(stream_of(*words, every=0.01)))
    task = asyncio.create_task(asgi_stream(create_app(gateway=gw), "/v1/chat/completions", BODY))
    await asyncio.sleep(0.3)  # well into its content
    task.cancel("Task cancelled, timeout graceful shutdown exceeded")  # uvicorn, when the shutdown time is over
    await gw.drain(streams=5.0)
    rows = await ledger(gw)
    assert [row["status"] for row in rows] == [499] and rows[0]["output_tokens"] > 0
    await asyncio.gather(task, return_exceptions=True)
