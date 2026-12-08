"""Agents sign in to the MCP gateway in the browser (OAuth 2.1, decision 85): discovery, registration, the person's
approval in the console, PKCE, refresh, and signing out."""

from __future__ import annotations

import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from conftest import ADMIN_KEY, TEST_KEY, auth
from test_mcp_gateway import ACCEPT, FakeServer, config, rpc

from meritorder import accounts
from meritorder.auth import CSRF_HEADER

CONSOLE = {CSRF_HEADER: "1"}
PASSWORD = "correct horse battery staple"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
REDIRECT = "http://localhost:4567/callback"


@pytest.fixture(autouse=True)
def fast_hashing(monkeypatch):
    monkeypatch.setattr(accounts, "SCRYPT_N", 2**10)


@pytest.fixture
def cfg(tmp_path):
    return config(tmp_path, {"docs": {"url": "http://fake/mcp"}})


@pytest.fixture
def durable(gateway):
    kind = gateway.store.kind
    gateway.store.kind = "postgres"
    gateway.mcp.transport = httpx.ASGITransport(app=FakeServer().app)
    yield gateway
    gateway.store.kind = kind


async def sign_in(client, email="pat@example.com") -> None:
    r = await client.post("/v1/admin/invites", json={"email": email, "team": "default"}, headers=auth(ADMIN_KEY))
    r = await client.post("/auth/invite/accept", json={"token": r.json()["token"], "password": PASSWORD}, headers=CONSOLE)
    assert r.status_code == 200, r.text


async def register(client, uris=(REDIRECT,)) -> str:
    r = await client.post("/oauth/register", json={"client_name": "Claude Code", "redirect_uris": list(uris),
                                                   "grant_types": ["authorization_code", "refresh_token"],
                                                   "token_endpoint_auth_method": "none"})
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


async def approve(client, client_id: str, allow: bool = True, **extra) -> dict:
    q = {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
         "code_challenge_method": "S256", "state": "st8", "resource": "http://test/mcp/docs", "scope": "mcp", **extra}
    r = await client.get("/oauth/authorize", params=q)
    assert r.status_code == 303, r.text
    rid = r.headers["location"].split("#agent-sign-in=")[1]
    info = await client.post("/auth/oauth/request", json={"id": rid}, headers=CONSOLE)
    assert info.status_code == 200, info.text
    assert info.json()["client"] == "Claude Code" and info.json()["returns_to"] == "localhost:4567" and info.json()["days"] == 30
    r = await client.post("/auth/oauth/decide", json={"id": rid, "allow": allow}, headers=CONSOLE)
    assert r.status_code == 200, r.text
    back = urlsplit(r.json()["redirect"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == REDIRECT
    return {k: v[0] for k, v in parse_qs(back.query).items()}


async def exchange(client, client_id: str, code: str, verifier: str = VERIFIER):
    return await client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": client_id,
                                                   "redirect_uri": REDIRECT, "code_verifier": verifier, "resource": "http://test/mcp/docs"})


async def initialize(client, token: str):
    return await client.post("/mcp/docs", content=json.dumps(rpc("initialize")), headers={**ACCEPT, **auth(token)})


async def test_discovery_from_the_401(client, durable):
    r = await client.post("/mcp/docs", content=json.dumps(rpc("initialize")), headers=ACCEPT)
    assert r.status_code == 401
    challenge = r.headers["www-authenticate"]
    assert 'resource_metadata="http://test/.well-known/oauth-protected-resource/mcp/docs"' in challenge
    prm = (await client.get("/.well-known/oauth-protected-resource/mcp/docs")).json()
    assert prm["resource"] == "http://test/mcp/docs" and prm["authorization_servers"] == ["http://test"]
    assert (await client.get("/.well-known/oauth-protected-resource/mcp/nope")).status_code == 404
    meta = (await client.get("/.well-known/oauth-authorization-server")).json()
    assert meta["issuer"] == "http://test" and meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["token_endpoint"] == "http://test/oauth/token" and meta["registration_endpoint"] == "http://test/oauth/register"
    # A wrong token says so, for the agent to sign in again.
    r = await initialize(client, "mo-mcp-" + "x" * 43)
    assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]


async def test_registration_takes_loopback_redirects_only(client, durable):
    for uri in ("https://evil.example/cb", "http://localhost.evil.example/cb", "http://user@localhost/cb"):
        r = await client.post("/oauth/register", json={"redirect_uris": [uri]})
        assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri", uri
    for uri in ("http://127.0.0.1:1455/callback", "http://[::1]:9/cb", REDIRECT):
        assert await register(client, [uri])


async def test_sign_in_approve_and_use(client, durable):
    await sign_in(client)
    cid = await register(client)
    back = await approve(client, cid)
    assert back["state"] == "st8" and back["iss"] == "http://test" and "code" in back
    assert (await exchange(client, cid, back["code"], "w" * 50)).json()["error"] == "invalid_grant"  # wrong verifier
    back = await approve(client, cid)
    tok = await exchange(client, cid, back["code"])
    assert tok.status_code == 200 and tok.headers["cache-control"] == "no-store", tok.text
    t = tok.json()
    assert t["token_type"] == "Bearer" and t["expires_in"] == 3600 and t["access_token"].startswith("mo-mcp-")
    assert t["refresh_token"].startswith("mo-mcpr-")
    assert (await exchange(client, cid, back["code"])).json()["error"] == "invalid_grant"  # a code works once
    # The token reaches MCP servers as the person, and nothing else.
    assert (await initialize(client, t["access_token"])).status_code == 200
    r = await client.post("/v1/chat/completions", json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
                          headers=auth(t["access_token"]))
    assert r.status_code == 401 and "only for MCP servers" in r.text
    # The person sees it, and can sign it out.
    agents = (await client.get("/v1/me/agents")).json()["agents"]
    assert [a["client"] for a in agents] == ["Claude Code"]
    assert (await client.delete(f"/v1/me/agents/{agents[0]['id']}", headers=CONSOLE)).status_code == 200
    assert (await initialize(client, t["access_token"])).status_code == 401
    r = await client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": cid})
    assert r.json()["error"] == "invalid_grant"


async def test_a_refresh_naming_another_client_doesnt_spend_the_token(client, durable):
    await sign_in(client)
    cid, other = await register(client), await register(client, ["http://127.0.0.1:1455/callback"])
    t = (await exchange(client, cid, (await approve(client, cid))["code"])).json()
    r = await client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": other})
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert (await initialize(client, t["access_token"])).status_code == 200  # the agent's tokens are as they were
    r = await client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": cid})
    assert r.status_code == 200 and r.json()["refresh_token"] != t["refresh_token"]


async def test_refresh_replaces_both_tokens(client, durable):
    await sign_in(client)
    cid = await register(client)
    t = (await exchange(client, cid, (await approve(client, cid))["code"])).json()
    assert (await initialize(client, t["access_token"])).status_code == 200
    r = await client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": cid})
    assert r.status_code == 200, r.text
    t2 = r.json()
    assert t2["refresh_token"] != t["refresh_token"] and t2["access_token"] != t["access_token"]
    assert (await initialize(client, t2["access_token"])).status_code == 200
    assert (await initialize(client, t["access_token"])).status_code == 401  # the old access token is gone
    again = await client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": cid})
    assert again.json()["error"] == "invalid_grant"  # and so is the old refresh token
    # Revoking (RFC 7009) signs it out.
    assert (await client.post("/oauth/revoke", data={"token": t2["refresh_token"]})).status_code == 200
    assert (await initialize(client, t2["access_token"])).status_code == 401


async def test_denied_and_checked_requests(client, durable):
    await sign_in(client)
    cid = await register(client)
    back = await approve(client, cid, allow=False)
    assert back["error"] == "access_denied" and back["state"] == "st8"
    # Without PKCE, or with a redirect the agent didn't register, nothing is asked of the person.
    r = await client.get("/oauth/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT, "state": "s"})
    assert r.status_code == 303 and "error=invalid_request" in r.headers["location"] and r.headers["location"].startswith(REDIRECT)
    r = await client.get("/oauth/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": "http://localhost:1/other",
                                                     "code_challenge": CHALLENGE, "code_challenge_method": "S256"})
    assert r.status_code == 400 and "location" not in r.headers
    assert (await client.get("/oauth/authorize", params={"client_id": "made-up"})).status_code == 400
    # Another port on the registered loopback path is the same agent (RFC 8252).
    r = await client.get("/oauth/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": "http://localhost:9999/callback",
                                                     "code_challenge": CHALLENGE, "code_challenge_method": "S256"})
    assert r.status_code == 303 and "#agent-sign-in=" in r.headers["location"]
    # A token for another site's resource isn't given.
    r = await client.get("/oauth/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT,
                                                     "code_challenge": CHALLENGE, "code_challenge_method": "S256",
                                                     "resource": "https://elsewhere.example/mcp/docs"})
    assert "error=invalid_target" in r.headers["location"]


async def test_approval_needs_a_person_signed_in(client, durable):
    cid = await register(client)
    r = await client.get("/oauth/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT,
                                                     "code_challenge": CHALLENGE, "code_challenge_method": "S256"})
    rid = r.headers["location"].split("#agent-sign-in=")[1]
    assert (await client.post("/auth/oauth/request", json={"id": rid}, headers=CONSOLE)).status_code == 401
    # A console opened with a key can't approve: the sign-in would outlive the key.
    assert (await client.post("/auth/login", json={"api_key": TEST_KEY}, headers=CONSOLE)).status_code == 200
    r = await client.post("/auth/oauth/decide", json={"id": rid, "allow": True}, headers=CONSOLE)
    assert r.status_code == 403
    # Nor can a cross-site form.
    client.cookies.clear()
    await sign_in(client)
    assert (await client.post("/auth/oauth/decide", json={"id": rid, "allow": True})).status_code == 403


async def test_disabling_the_person_or_a_new_password_ends_it(client, durable):
    await sign_in(client)
    cid = await register(client)
    t = (await exchange(client, cid, (await approve(client, cid))["code"])).json()
    assert (await initialize(client, t["access_token"])).status_code == 200
    r = await client.post("/auth/password", json={"current": PASSWORD, "new": PASSWORD + " two"}, headers=CONSOLE)
    assert r.status_code == 200, r.text
    assert (await initialize(client, t["access_token"])).status_code == 401
    t = (await exchange(client, cid, (await approve(client, cid))["code"])).json()
    assert (await initialize(client, t["access_token"])).status_code == 200
    await durable.store.update_user("pat@example.com", disabled=True)
    durable.authn.forget_user("pat@example.com")
    assert (await initialize(client, t["access_token"])).status_code == 401


async def test_a_key_that_starts_like_a_sign_in_still_works(client, durable):
    from meritorder.auth import Principal
    from meritorder.store import hash_key

    key = "mo-mcp-" + "k" * 40  # keys are random after "mo-", so one may start this way
    durable.authn.static[hash_key(key)] = Principal(user_id="kim", team="default", role="user", key_id="static:kim")
    assert (await initialize(client, key)).status_code == 200
    r = await client.get("/v1/models", headers=auth(key))
    assert r.status_code == 200, r.text
