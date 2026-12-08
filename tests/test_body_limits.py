"""Oversized request bodies are refused before a handler reads them."""

import httpx
import pytest
from conftest import auth

from meritorder.app import create_app


@pytest.fixture
async def small_client(gateway, monkeypatch):
    monkeypatch.setenv("MERITORDER_MAX_BODY_MB", "0.01")  # ~10 KB for the API routes
    app = create_app(gateway=gateway)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_api_body_limit(small_client):
    ok = {"model": "small", "messages": [{"role": "user", "content": "hi"}]}
    assert (await small_client.post("/v1/chat/completions", json=ok, headers=auth())).status_code == 200
    big = {"model": "small", "messages": [{"role": "user", "content": "x" * 20_000}]}
    r = await small_client.post("/v1/chat/completions", json=big, headers=auth())
    assert r.status_code == 413 and r.json()["error"]["type"] == "request_too_large"


async def test_streamed_body_without_length_is_counted(small_client):
    async def chunks():
        for _ in range(30):
            yield b"x" * 1000

    r = await small_client.post("/v1/chat/completions", content=chunks(), headers={**auth(), "content-type": "application/json"})
    assert r.status_code == 413


async def test_sign_in_exchange_is_small_and_type_checked(client):
    assert (await client.post("/auth/exchange", content=b"{" + b" " * 70_000 + b"}")).status_code == 413
    assert (await client.post("/auth/exchange", json=[1, 2])).status_code == 400
    assert (await client.post("/auth/exchange", content=b"not json")).status_code == 400


async def test_oauth_endpoints_take_small_bodies(client):
    """Regression: /oauth/register, /oauth/token and /oauth/revoke answer without a key, and took the API's 32 MB: that much
    nested JSON cost some 700 MB of memory to parse."""
    from meritorder.guards import _limit

    for path in ("/oauth/register", "/oauth/token", "/oauth/revoke"):
        assert _limit(path, 32 * 1024 * 1024) == 64 * 1024
        r = await client.post(path, content=b'{"a":[' + b"[]," * 30_000 + b"[]]}", headers={"content-type": "application/json"})
        assert r.status_code == 413 and r.json()["error"]["type"] == "request_too_large", path
    r = await client.post("/oauth/register", json={"client_name": "an agent", "redirect_uris": ["http://127.0.0.1:7777/callback"]})
    assert r.status_code == 201, r.text


@pytest.mark.parametrize("depth", [500, 5000])
async def test_a_body_nested_too_deeply_is_a_400(client, depth):
    """Regression: JSON nested hundreds of levels deep parsed, then overflowed the stack where the request was walked:
    a 500 from a chat endpoint."""
    nest = "[" * depth + "]" * depth
    deep_schema = '{"a":' * depth + "1" + "}" * depth
    bodies = [("/v1/messages", '{"model":"big","max_tokens":5,"messages":[{"role":"user","content":%s}]}' % nest),
              ("/v1/chat/completions", '{"model":"small","messages":[{"role":"user","content":%s}]}' % nest),
              ("/v1/chat/completions", '{"model":"small","messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function",'
                                       '"function":{"name":"x","parameters":%s}}]}' % deep_schema),
              ("/v1/embeddings", '{"model":"embed-small","input":%s}' % nest),
              ("/v1/messages/count_tokens", '{"model":"big","messages":[{"role":"user","content":%s}]}' % nest)]
    for path, body in bodies:
        r = await client.post(path, content=body, headers={**auth(), "content-type": "application/json"})
        assert r.status_code in (200, 400), (path, r.status_code)  # some paths never walk it; none may answer 500
        if r.status_code == 400:
            assert r.json()["error"]["type"] == "invalid_request_error"
    # Arrays where a content part belongs are refused for their shape, before anything walks them (formats/shapes.py);
    # the guard that answers a RecursionError ("nested too deeply", guards.py) stays behind it.
    r = await client.post("/v1/messages", content=bodies[0][1], headers={**auth(), "content-type": "application/json"})
    assert r.status_code == 400 and "must be an object" in r.json()["error"]["message"]
    # The gateway is fine afterwards.
    ok = await client.post("/v1/chat/completions", json={"model": "small", "messages": [{"role": "user", "content": "hi"}]}, headers=auth())
    assert ok.status_code == 200


async def test_console_cannot_be_framed(client):
    r = await client.get("/ui/")
    if r.status_code == 200:  # only when the UI has been built
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"] and r.headers["x-frame-options"] == "DENY"
    api = await client.get("/healthz")
    assert api.headers["x-content-type-options"] == "nosniff" and "content-security-policy" not in api.headers


async def test_the_interactive_api_pages_are_off_unless_asked_for(client, gateway, monkeypatch):
    """/docs and /redoc run scripts from a CDN on the console's origin, outside its Content-Security-Policy: a script there
    could act with the session of any admin who opened the page. They were served to anyone by default."""
    for path in ("/docs", "/redoc", "/docs/oauth2-redirect"):
        assert (await client.get(path)).status_code == 404, path
    spec = await client.get("/openapi.json")  # the description itself is plain JSON: nothing runs
    assert spec.status_code == 200 and spec.json()["info"]["title"] == "Merit Order"
    monkeypatch.setenv("MERITORDER_API_DOCS", "on")  # for development
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gateway)), base_url="http://test") as dev:
        for path in ("/docs", "/redoc"):
            r = await dev.get(path)
            assert r.status_code == 200 and "<script" in r.text and r.headers["x-frame-options"] == "DENY", path
            assert r.headers["referrer-policy"] == "no-referrer"
    for value in ("off", "0", "", "no"):
        monkeypatch.setenv("MERITORDER_API_DOCS", value)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gateway)), base_url="http://test") as off:
            assert (await off.get("/docs")).status_code == 404


async def test_console_says_how_to_build_it_when_it_isnt(gateway, monkeypatch, tmp_path):
    """`uv run meritorder serve` from a fresh clone has no console yet: /ui/ says how to get one, rather than a bare 404."""
    from meritorder import app as app_module

    monkeypatch.setattr(app_module, "UI_DIR", tmp_path / "missing")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gateway)), base_url="http://test") as c:
        for path in ("/ui/", "/ui", "/ui/index.html"):
            r = await c.get(path)
            assert r.status_code == 404 and "npm run build" in r.text and r.headers["content-type"].startswith("text/html")
        assert (await c.get("/", follow_redirects=False)).headers["location"] == "/ui/"

    built = tmp_path / "built"
    built.mkdir()
    (built / "index.html").write_text('<div id="root"></div>')
    (built / "third-party-notices.txt").write_text("Name: react\nLicense: MIT\n")  # the build writes it (vite.config.ts)
    monkeypatch.setattr(app_module, "UI_DIR", built)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gateway)), base_url="http://test") as c:
        r = await c.get("/ui/")
        assert r.status_code == 200 and '<div id="root">' in r.text
        notices = await c.get("/ui/third-party-notices.txt")  # linked from the console's footer, and from GET /about
        assert notices.status_code == 200 and "License: MIT" in notices.text
        assert (await c.get("/about")).json()["third_party_notices"] == "/ui/third-party-notices.txt"


def test_batch_uploads_get_the_providers_own_limits():
    from meritorder.guards import _limit

    assert _limit("/v1/files", 32) == 512 * 1024 * 1024 and _limit("/v1/messages/batches", 32) == 256 * 1024 * 1024
    assert _limit("/v1/messages", 32) == 32


async def test_admin_requests_are_authenticated_before_their_body_is_read(client, gateway, monkeypatch):
    """A route with a typed body had its body parsed and validated before the handler asked who was calling: without a
    key, 422 (after parsing up to 32 MB) instead of 401."""
    from conftest import ADMIN_KEY, TEST_KEY

    bodies = [("post", "/v1/admin/keys", {"nonsense": True}), ("put", "/v1/admin/config", {"yaml": 5}),
              ("patch", "/v1/admin/evals/runs/1", {"status": []}), ("post", "/v1/admin/gpu/stop-all", {"confirm": {}}),
              ("post", "/v1/admin/invites", {"email": 3})]
    for method, path, body in bodies:
        r = await client.request(method, path, json=body)
        assert r.status_code == 401 and "sign in" in r.json()["detail"], (path, r.text)
        r = await client.request(method, path, json=body, headers=auth("mo-not-a-key"))
        assert r.status_code == 401, (path, r.text)
    # Not read at all: a body that can't be received is never asked for.
    read = []

    async def body_that_counts():
        read.append(1)
        yield b"[" * 100_000

    r = await client.post("/v1/admin/keys", content=body_that_counts(), headers={"content-type": "application/json"})
    assert r.status_code == 401 and not read
    # With a key, the body is read and checked as before; a role that may not is told so by the handler.
    assert (await client.post("/v1/admin/keys", json={"nonsense": True}, headers=auth(ADMIN_KEY))).status_code == 422
    assert (await client.put("/v1/admin/config", json={"yaml": "x: 1"}, headers=auth(TEST_KEY))).status_code == 403
    big = {"status": "running", "results": [{"output": "x" * 5_000_000}]}  # an eval run's report: large, and read for an admin
    r = await client.patch("/v1/admin/evals/runs/00000000-0000-0000-0000-000000000000", json=big, headers=auth(ADMIN_KEY))
    assert r.status_code == 404 and r.json()["detail"] == "no such eval run"
    assert (await client.get("/v1/admin/keys", headers=auth(ADMIN_KEY))).status_code == 200
    assert (await client.get("/v1/admin/keys")).status_code == 401
