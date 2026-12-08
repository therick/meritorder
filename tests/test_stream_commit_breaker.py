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


async def test_a_committed_stream_counts_as_a_success_when_its_reply_ends(monkeypatch):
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
    assert worked == ["kimi-x"] and failed == []  # once, when the reply had ended
    assert [row["status"] for row in await ledger(gw)] == [200]


async def test_a_stream_that_is_cut_off_counts_against_the_backend(monkeypatch):
    """Content, then the connection ends with no finish reason and no [DONE] (status 502 in the ledger)."""
    gw = fake_gateway(monkeypatch, chat=Upstream(stream_of(data(chunk({"content": "The answer is being wri"})))))
    failed, worked = breaker_calls(gw)
    for _ in range(2):
        await post(gw, BODY)
    assert [row["status"] for row in await ledger(gw)] == [502] * 2
    assert failed == [(502, "alice")] * 2
    assert worked == []  # each had started, and none ended as a reply does: no success to clear the count with


def breaks_after(*parts: bytes):
    """An upstream that sends the role chunk and the parts at once, and then its connection breaks."""
    def up(request):
        async def gen():
            yield data(chunk({"role": "assistant", "content": ""}))
            for p in parts:
                yield p
            raise httpx.ReadError("connection reset")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=gen())
    return up


SERVER_ERROR = {"error": {"message": "internal error", "type": "server_error"}}


async def test_a_backend_that_cuts_every_stream_after_its_first_words_is_skipped(monkeypatch):
    """The success was counted when the stream was handed over, and cleared the count: the cut-off that followed counted
    one, and the next stream's hand-over cleared it again. Such a backend was never skipped."""
    gw = fake_gateway(monkeypatch, chat=Upstream(breaks_after(data(chunk({"content": "Hello"})))))
    failed, worked = breaker_calls(gw)
    for _ in range(3):
        r = await post(gw, BODY)
        assert r.status_code == 200
    assert [row["status"] for row in await ledger(gw)] == [502] * 3
    assert failed == [(502, "alice")] * 3 and worked == []
    assert not gw.backends["kimi"].healthy(time.time(), "kimi-x")
    r = await post(gw, BODY)
    assert r.status_code == 503  # skipped now: nothing else serves the model


async def test_a_stream_that_finishes_clears_the_count(monkeypatch):
    gw = fake_gateway(monkeypatch, chat=Upstream(stream_of(data(chunk({"content": "Hello"})), data(chunk({}, "stop")), data("[DONE]"))))
    failed, worked = breaker_calls(gw)
    gw.backends["kimi"]._failures = 2
    r = await post(gw, BODY)
    assert r.status_code == 200 and worked == ["kimi-x"] and failed == []
    assert gw.backends["kimi"]._failures == 0


async def test_an_error_event_and_then_a_broken_connection_is_one_failure_and_one_error(monkeypatch):
    """How a failing provider's stream usually ends. It was counted twice (two such streams opened a breaker that needs
    three failures), and the client was sent two error events."""
    gw = fake_gateway(monkeypatch, chat=Upstream(breaks_after(data(chunk({"content": "Hello"})), data(SERVER_ERROR))))
    failed, worked = breaker_calls(gw)
    for _ in range(2):
        r = await post(gw, BODY)
        assert r.status_code == 200 and r.content.count(b'"error"') == 1, r.content
    assert [row["status"] for row in await ledger(gw)] == [500] * 2
    assert failed == [(500, "alice")] * 2 and worked == []
    assert gw.backends["kimi"].healthy(time.time(), "kimi-x")  # two failed requests: the breaker opens at three


async def test_the_same_on_the_responses_api_ends_with_one_error_and_response_failed(monkeypatch):
    gw = fake_gateway(monkeypatch, chat=Upstream(breaks_after(data(chunk({"content": "Hello"})), data(SERVER_ERROR))))
    failed, _ = breaker_calls(gw)
    status, sent = await asgi_stream(create_app(gateway=gw), "/v1/responses", {"model": "kimi", "stream": True, "input": "hi"})
    body = b"".join(b for _, b in sent)
    assert status == 200 and body.count(b"event: error") == 1 and body.count(b"event: response.failed") == 1, body
    assert failed == [(500, "alice")]


def test_an_error_in_a_200_body_is_read_without_the_backends_name():
    """`said` keeps the backend's own name out of what a 403 or 404 is taken to be about: a backend named after its
    deployment made every 404 about one request's own item read as "the deployment is missing"."""
    from meritorder.backends.base import Backend, BackendError, UpstreamResponse
    from meritorder.config import BackendConfig

    be = Backend(BackendConfig(name="azure-deployment-eu", kind="mock", format="openai"))
    body = {"error": {"message": "Item with id 'rs_123' not found.", "type": "invalid_request_error", "code": 404}}
    try:
        failover.check_body(UpstreamResponse(200, {}, body=body), "openai", be.name)
        raise AssertionError("no error")
    except BackendError as e:
        err = e
    assert err.status == 404 and err.said == "Item with id 'rs_123' not found."
    assert be.record_failure(time.time(), "gpt-x", err.status, None, err.message, None, "alice", said=err.said) is None


async def test_an_error_event_before_content_carries_the_providers_own_words():
    from meritorder.backends.base import BackendError, UpstreamResponse
    from meritorder.formats.sse import SSEEvent

    async def events():
        yield SSEEvent(data=json.dumps({"error": {"message": "File file_abc was not found.", "code": 404}}))

    try:
        await failover.start_stream(UpstreamResponse(200, {}, events=events()), "openai", "deployment-eu", None)
        raise AssertionError("no error")
    except BackendError as e:
        assert e.status == 404 and e.said == "File file_abc was not found."


async def test_an_error_event_after_the_commit_is_counted_by_the_providers_own_words(monkeypatch):
    """A 404 about one request's own file, in a stream from a backend whose name has "deployment" in it."""
    missing = {"error": {"message": "File file_abc was not found.", "code": 404}}
    gw = fake_gateway(monkeypatch, chat=Upstream(stream_of(data(chunk({"content": "Hello"})), data(missing), data("[DONE]"))))
    said = []
    real = gw.backend_failed
    gw.backend_failed = lambda backend, model, e, served, who=None: (said.append(e.said), real(backend, model, e, served, who))[1]
    await post(gw, BODY)
    assert said == ["File file_abc was not found."]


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
    # The commit wait is far above the first chunk's 20 ms: at 50 ms a busy machine committed first, and sent a keepalive.
    gw.cfg.routing.stream_commit_seconds, gw.cfg.routing.stream_keepalive_seconds = 5, 5
    status, sent = await asgi_stream(create_app(gateway=gw), "/v1/chat/completions", BODY)
    body = b"".join(b for _, b in sent)
    assert status == 200 and body.count(b"reasoning_content") == 40 and b": keepalive" not in body


async def test_no_keepalive_when_they_are_turned_off(monkeypatch):
    gw = fake_gateway(monkeypatch, chat=Upstream(reasoning(0.3)))
    gw.cfg.routing.stream_commit_seconds, gw.cfg.routing.stream_keepalive_seconds = 0.05, None
    status, sent = await asgi_stream(create_app(gateway=gw), "/v1/responses", {"model": "kimi", "stream": True, "input": "hi"})
    body = b"".join(b for _, b in sent)
    assert status == 200 and b"response.completed" in body and b": keepalive" not in body


async def test_no_keepalive_at_the_commit_either_when_they_are_turned_off(monkeypatch):
    """The model says nothing for 0.5 s (ten times the commit wait), then answers: the stream is committed to before its
    content, which sent one keepalive whatever the setting said."""
    up = stream_of(data(chunk({"content": "Hello"})), data(chunk({}, "stop")), data("[DONE]"), wait=0.5)
    gw = fake_gateway(monkeypatch, chat=Upstream(up))
    gw.cfg.routing.stream_commit_seconds, gw.cfg.routing.stream_keepalive_seconds = 0.05, None
    status, sent = await asgi_stream(create_app(gateway=gw), "/v1/chat/completions", BODY)
    body = b"".join(b for _, b in sent)
    assert status == 200 and b"Hello" in body and b": keepalive" not in body
    gw.cfg.routing.stream_keepalive_seconds = 5
    status, sent = await asgi_stream(create_app(gateway=gw), "/v1/chat/completions", BODY)
    assert status == 200 and b"".join(b for _, b in sent).startswith(b": keepalive")  # on: one at the commit, as before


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
    assert rows[0]["error"] == "gateway stopping"  # it said "client disconnected", who was still there
    # The cancellation ends in the app: the server logged it as "Exception in ASGI application", with a traceback.
    status, sent = await task
    assert status == 200 and sent


async def test_a_client_that_goes_away_is_still_recorded_as_one(monkeypatch):
    words = [data(chunk({"content": "word "}))] * 2000
    gw = fake_gateway(monkeypatch, chat=Upstream(stream_of(*words, every=0.01)))
    task = asyncio.create_task(asgi_stream(create_app(gateway=gw), "/v1/chat/completions", BODY))
    await asyncio.sleep(0.3)
    task.cancel()  # no word from the server: not a shutdown
    await gw.drain(streams=5.0)
    rows = await ledger(gw)
    assert [(row["status"], row["error"]) for row in rows] == [(499, "client disconnected")]
    assert (await asyncio.gather(task, return_exceptions=True))[0].__class__ is asyncio.CancelledError


async def test_a_request_not_yet_answered_when_the_server_stops_gets_a_503(monkeypatch):
    def up(request):
        async def slow():
            await asyncio.sleep(30)
            yield b"{}"
        return httpx.Response(200, headers={"content-type": "application/json"}, content=slow())

    gw = fake_gateway(monkeypatch, chat=Upstream(up))
    task = asyncio.create_task(asgi_stream(create_app(gateway=gw), "/v1/chat/completions", {**BODY, "stream": False}))
    await asyncio.sleep(0.2)
    task.cancel("Task cancelled, timeout graceful shutdown exceeded")
    status, sent = await task
    assert status == 503 and b"this gateway is stopping" in sent[0][1] and gw.stopping
