"""Agents sign in to the MCP gateway in the browser (OAuth 2.1, decision 85, docs/guides/security.md#mcp-gateway).

An agent that finds no key gets a 401 naming where to read how to sign in (RFC 9728), registers itself (RFC 7591),
and opens the person's browser at the gateway's authorization endpoint. The person approves it in the console, signed
in as they are there (a password or SSO), and the agent trades the code for tokens (PKCE, S256 only):

* GET  /.well-known/oauth-protected-resource[/mcp/{name}]   the resource and its authorization server
* GET  /.well-known/oauth-authorization-server              the endpoints below (RFC 8414)
* POST /oauth/register      an agent registers: its name and loopback redirect URIs, kept in the client_id itself
* GET  /oauth/authorize     checked, then to the console (/ui/#agent-sign-in=<id>) to approve or deny
* POST /auth/oauth/request  the console: what's asking (the person's session)
* POST /auth/oauth/decide   the console: allow or deny, then back to the agent with a code
* POST /oauth/token         a code (with its verifier) or a refresh token for an access token and a new refresh token
* POST /oauth/revoke        an agent signs out (RFC 7009)
* GET  /v1/me/agents         the agents signed in as you
* DELETE /v1/me/agents/{id}  sign one out

Access tokens (``mo-mcp-…``) last an hour and work only on /mcp/{name}; refresh tokens (``mo-mcpr-…``) are replaced on
each use, and the sign-in ends ``auth.agent_sign_in_days`` after it was approved. Both are stored only as hashes. The
sign-in acts as its person: their record's team, and the lower of its role and the role they had when they approved it.
Disabling the person, changing their password or two-factor, or signing them out everywhere ends it.

A program that registers with the scope ``models`` (`meritorder login`, decision 123) gets a sign-in for the whole API
instead: ``mo-app-…`` tokens that work like the person's own key, always with the role ``user``, so a laptop never holds
admin rights. The scope is in the client_id, and the token's prefix says which kind it is.

Redirect URIs must be loopback (http://localhost, 127.0.0.1 or [::1], any port, RFC 8252): the code then only ever
reaches a program on the person's own computer. Claude Code and Codex both listen there.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import trail
from .auth import AuthError, Principal
from .store import hash_key

log = logging.getLogger("meritorder.oauth")

ACCESS_PREFIX = "mo-mcp-"
REFRESH_PREFIX = "mo-mcpr-"
ACCESS_SECONDS = 3600
REQUEST_SECONDS = 600  # an authorization request waiting for the person, and a code waiting for the agent
CLIENT_PREFIX = "mcp-client."
SCOPE = "mcp"
MODELS = "models"  # a person's own tools: the API as them, with the role "user"
PREFIXES = {SCOPE: (ACCESS_PREFIX, REFRESH_PREFIX), MODELS: ("mo-app-", "mo-appr-")}
LOOPBACK = {"localhost", "127.0.0.1", "[::1]", "::1"}
SIGNED_IN_BY = {"password", "sso"}  # console sessions that may approve an agent (not one opened with a key)


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def is_loopback(uri: str) -> bool:
    try:
        u = urlsplit(uri)
        u.port  # noqa: B018 (raises on a port that isn't a number)
    except ValueError:
        return False
    return u.scheme == "http" and (u.hostname or "").lower() in LOOPBACK and not u.fragment and not u.username


def _without_port(uri: str) -> tuple:
    u = urlsplit(uri)
    return (u.scheme, (u.hostname or "").lower(), u.path or "/", u.query)


def redirect_matches(registered: list[str], given: str) -> bool:
    """A loopback redirect URI matches a registered one whatever its port (RFC 8252 7.3): agents pick a free one."""
    return is_loopback(given) and any(_without_port(r) == _without_port(given) for r in registered)


def scope_of(client_id: str) -> str:
    return (parse_client(client_id) or {}).get("scope", SCOPE)


def new_tokens(scope: str) -> tuple[str, str]:
    access, refresh = PREFIXES[scope]
    return access + secrets.token_urlsafe(32), refresh + secrets.token_urlsafe(32)


def client_id_for(name: str, redirect_uris: list[str], scope: str = SCOPE) -> str:
    """A registration is kept in the client_id itself, so registering stores nothing. It's not a secret and needs no
    signature: what it holds (a name, loopback URIs) is only what the agent said, and is checked on each use."""
    d = {"n": name, "r": redirect_uris} | ({"s": scope} if scope != SCOPE else {})
    return CLIENT_PREFIX + _b64url(json.dumps(d, separators=(",", ":")).encode())


def parse_client(client_id: str) -> dict | None:
    if not client_id.startswith(CLIENT_PREFIX) or len(client_id) > 4000:
        return None
    raw = client_id[len(CLIENT_PREFIX):]
    try:
        d = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict) or not isinstance(d.get("n"), str) or not isinstance(d.get("r"), list):
        return None
    uris = [u for u in d["r"] if isinstance(u, str) and is_loopback(u)]
    scope = d.get("s", SCOPE)
    if not uris or scope not in PREFIXES:
        return None
    return {"name": d["n"][:100] or "An agent", "redirect_uris": uris, "scope": scope}


def public_base(request: Request) -> str:
    from .accounts import public_base as base

    return base(request)


def resource_ok(base: str, resource: str | None) -> bool:
    """A token is asked for this gateway's MCP servers: the gateway itself, or any /mcp/{name} on it (one sign-in serves
    every server the person's team may use)."""
    if not resource:
        return True
    r, b = urlsplit(resource), urlsplit(base)
    return (r.scheme, r.netloc.lower()) == (b.scheme, b.netloc.lower()) and (r.path.rstrip("/") in ("", "/mcp") or r.path.startswith("/mcp/"))


def resource_metadata_url(request: Request, name: str) -> str:
    return f"{public_base(request)}/.well-known/oauth-protected-resource/mcp/{name}"


def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": description}, status_code=status,
                        headers={"cache-control": "no-store", "pragma": "no-cache"})


def _with_query(uri: str, params: dict[str, str]) -> str:
    return uri + ("&" if urlsplit(uri).query else "?") + urlencode({k: v for k, v in params.items() if v is not None})


class Pending(BaseModel):
    id: str = Field(max_length=200)


class Decision(Pending):
    allow: bool


def build_oauth_router(gateway) -> APIRouter:
    router = APIRouter(tags=["agent sign-in"])

    def days() -> int:
        return gateway.cfg.auth.agent_sign_in_days

    # ------------------------------------------------------------------ discovery

    def protected_resource(request: Request, path: str) -> dict:
        base = public_base(request)
        return {"resource": f"{base}{path}", "authorization_servers": [base], "scopes_supported": [SCOPE],
                "bearer_methods_supported": ["header"], "resource_name": "Merit Order MCP gateway"}

    @router.get("/.well-known/oauth-protected-resource", include_in_schema=False)
    async def resource_root(request: Request):
        return protected_resource(request, "/mcp")

    @router.get("/.well-known/oauth-protected-resource/mcp/{name}", include_in_schema=False)
    async def resource_server(name: str, request: Request):
        if gateway.cfg.mcp.server(name) is None:
            raise HTTPException(404, f"no MCP server named '{name}' is registered")
        return protected_resource(request, f"/mcp/{name}")

    @router.get("/.well-known/oauth-authorization-server", include_in_schema=False)
    async def server_metadata(request: Request):
        base = public_base(request)
        return {"issuer": base, "authorization_endpoint": f"{base}/oauth/authorize", "token_endpoint": f"{base}/oauth/token",
                "registration_endpoint": f"{base}/oauth/register", "revocation_endpoint": f"{base}/oauth/revoke",
                "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
                "revocation_endpoint_auth_methods_supported": ["none"], "scopes_supported": list(PREFIXES),
                "authorization_response_iss_parameter_supported": True}

    # ------------------------------------------------------------------ registration

    @router.post("/oauth/register", include_in_schema=False)
    async def register(request: Request):
        try:
            body = await request.json()
        except ValueError:
            return _oauth_error("invalid_client_metadata", "the registration isn't JSON")
        if not isinstance(body, dict):
            return _oauth_error("invalid_client_metadata", "the registration isn't a JSON object")
        uris = body.get("redirect_uris")
        if not isinstance(uris, list) or not uris or len(uris) > 10 or not all(isinstance(u, str) and len(u) <= 500 for u in uris):
            return _oauth_error("invalid_redirect_uri", "give one to ten redirect_uris")
        bad = [u for u in uris if not is_loopback(u)]
        if bad:
            return _oauth_error("invalid_redirect_uri", "this gateway signs in agents on the person's own computer only: redirect "
                                                        "URIs must be http://localhost, http://127.0.0.1 or http://[::1]")
        grants = body.get("grant_types") or ["authorization_code"]
        if not isinstance(grants, list) or "authorization_code" not in grants or set(grants) - {"authorization_code", "refresh_token"}:
            return _oauth_error("invalid_client_metadata", "grant_types may be authorization_code and refresh_token")
        name = str(body.get("client_name") or "An agent").strip()[:100] or "An agent"
        # Only "models" alone asks for the API: an MCP agent that names every scope it reads about still gets MCP's.
        scope = MODELS if str(body.get("scope") or "").split() == [MODELS] else SCOPE
        cid = client_id_for(name, uris, scope)
        return JSONResponse({"client_id": cid, "client_id_issued_at": int(datetime.now(UTC).timestamp()), "client_name": name,
                             "redirect_uris": uris, "grant_types": ["authorization_code", "refresh_token"],
                             "response_types": ["code"], "token_endpoint_auth_method": "none", "scope": scope},
                            status_code=201, headers={"cache-control": "no-store"})

    # ------------------------------------------------------------------ authorization

    @router.get("/oauth/authorize", include_in_schema=False)
    async def authorize(request: Request):
        q = request.query_params
        client = parse_client(q.get("client_id") or "")
        if client is None:
            return PlainTextResponse("This sign-in link isn't valid: the agent isn't registered with this gateway. Start the "
                                     "sign-in again from the agent.", status_code=400)
        redirect_uri = q.get("redirect_uri") or (client["redirect_uris"][0] if len(client["redirect_uris"]) == 1 else "")
        if not redirect_matches(client["redirect_uris"], redirect_uri):
            return PlainTextResponse("This sign-in link isn't valid: it would send you somewhere the agent didn't register. "
                                     "Start the sign-in again from the agent.", status_code=400)
        base = public_base(request)
        state = q.get("state")

        def back(error: str, description: str) -> RedirectResponse:
            return RedirectResponse(_with_query(redirect_uri, {"error": error, "error_description": description, "state": state,
                                                               "iss": base}), status_code=303)

        if q.get("response_type") != "code":
            return back("unsupported_response_type", "only response_type=code")
        challenge = q.get("code_challenge") or ""
        if q.get("code_challenge_method") != "S256" or not 43 <= len(challenge) <= 128:
            return back("invalid_request", "PKCE with code_challenge_method=S256 is required")
        if not resource_ok(base, q.get("resource")):
            return back("invalid_target", "the resource must be this gateway's MCP servers")
        rid = secrets.token_urlsafe(24)
        await gateway.state.set_json(f"oauth-request:{hash_key(rid)}", {
            "client_id": q["client_id"], "name": client["name"], "redirect_uri": redirect_uri, "challenge": challenge,
            "state": state, "resource": q.get("resource")}, ttl=REQUEST_SECONDS)
        return RedirectResponse(f"/ui/#agent-sign-in={rid}", status_code=303)

    async def signed_in(request: Request) -> Principal:
        try:
            p = await gateway.authn.authenticate_console(request)
        except AuthError as e:
            raise HTTPException(e.status, e.message)
        if p.session not in SIGNED_IN_BY:
            raise HTTPException(403, "sign in to the console with your email address or your organization's sign-in to approve an agent "
                                     "(a console opened with an API key can't)")
        return p

    async def pending(rid: str) -> tuple[str, dict]:
        key = f"oauth-request:{hash_key(rid)}"
        req = await gateway.state.get_json(key)
        if not req or req.get("used"):
            raise HTTPException(410, "this sign-in request has expired or was already answered; start it again from the agent")
        return key, req

    @router.post("/auth/oauth/request")
    async def request_info(body: Pending, request: Request):
        """What's asking to sign in, for the console's approval page."""
        p = await signed_in(request)
        _, req = await pending(body.id)
        u = urlsplit(req["redirect_uri"])
        return {"client": req["name"], "scope": scope_of(req["client_id"]), "returns_to": f"{u.hostname}:{u.port}" if u.port else u.hostname, "user": p.user_id,
                "team": p.team, "days": days()}

    @router.post("/auth/oauth/decide")
    async def decide(body: Decision, request: Request):
        """The person allows or denies it; the browser goes back to the agent either way."""
        p = await signed_in(request)
        key, req = await pending(body.id)
        mark = secrets.token_hex(8)
        if (await gateway.state.set_json_once({f"{key}:answered": mark}, ttl=REQUEST_SECONDS))[f"{key}:answered"] != mark:
            raise HTTPException(410, "this sign-in request was already answered")
        await gateway.state.set_json(key, {"used": True}, ttl=REQUEST_SECONDS)
        base = public_base(request)
        trail.note(req["name"], scope=scope_of(req["client_id"]), answer="allowed" if body.allow else "denied")
        if not body.allow:
            log.info("%s denied a sign-in (%s) for %s", p.user_id, scope_of(req["client_id"]), req["name"])
            return {"redirect": _with_query(req["redirect_uri"], {"error": "access_denied", "error_description": "the person denied it",
                                                                  "state": req.get("state"), "iss": base})}
        code = secrets.token_urlsafe(32)
        await gateway.state.set_json(f"oauth-code:{hash_key(code)}", {
            "user_id": p.user_id, "team": p.team, "role": "user" if scope_of(req["client_id"]) == MODELS else p.role, "client_id": req["client_id"], "name": req["name"],
            "redirect_uri": req["redirect_uri"], "challenge": req["challenge"]}, ttl=REQUEST_SECONDS)
        log.info("%s approved a sign-in (%s) for %s", p.user_id, scope_of(req["client_id"]), req["name"])
        return {"redirect": _with_query(req["redirect_uri"], {"code": code, "state": req.get("state"), "iss": base})}

    # ------------------------------------------------------------------ tokens

    def tokens(access: str, refresh: str, scope: str) -> JSONResponse:
        return JSONResponse({"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_SECONDS, "refresh_token": refresh,
                             "scope": scope}, headers={"cache-control": "no-store", "pragma": "no-cache"})

    @router.post("/oauth/token", include_in_schema=False)
    async def token(request: Request):
        form = await request.form()
        f: dict[str, Any] = {k: str(v) for k, v in form.items()}
        grant = f.get("grant_type")
        if not resource_ok(public_base(request), f.get("resource")):
            return _oauth_error("invalid_target", "the resource must be this gateway's MCP servers")
        if grant == "authorization_code":
            code = f.get("code") or ""
            key = f"oauth-code:{hash_key(code)}"
            got = await gateway.state.get_json(key) if code else None
            mark = secrets.token_hex(8)
            if not got or (await gateway.state.set_json_once({f"{key}:used": mark}, ttl=REQUEST_SECONDS))[f"{key}:used"] != mark:
                return _oauth_error("invalid_grant", "the code has expired or was already used; sign in again")
            if f.get("client_id") != got["client_id"]:
                return _oauth_error("invalid_grant", "the code was issued to another client")
            if f.get("redirect_uri") and f["redirect_uri"] != got["redirect_uri"]:
                return _oauth_error("invalid_grant", "redirect_uri doesn't match the authorization request")
            verifier = f.get("code_verifier") or ""
            if not 43 <= len(verifier) <= 128 or not hmac.compare_digest(_b64url(hashlib.sha256(verifier.encode()).digest()), got["challenge"]):
                return _oauth_error("invalid_grant", "code_verifier doesn't match the code_challenge")
            user = await gateway.store.get_user(got["user_id"])
            if user and user.get("disabled_at"):
                return _oauth_error("invalid_grant", "this account is disabled")
            scope = scope_of(got["client_id"])
            access, refresh = new_tokens(scope)
            now = datetime.now(UTC)
            await gateway.store.create_grant(
                user_id=got["user_id"], team=got["team"], role=got["role"], client_id=got["client_id"], client_name=got["name"],
                access_hash=hash_key(access), refresh_hash=hash_key(refresh), access_expires_at=now + timedelta(seconds=ACCESS_SECONDS),
                expires_at=now + timedelta(days=days()))
            return tokens(access, refresh, scope)
        if grant == "refresh_token":
            refresh = f.get("refresh_token") or ""
            scope = MODELS if refresh.startswith(PREFIXES[MODELS][1]) else SCOPE
            access, new_refresh = new_tokens(scope)
            # The client is checked in the same statement that rotates: a call naming another client is refused without
            # spending the refresh token (the agent it belongs to can still use it).
            row = await gateway.store.refresh_grant(hash_key(refresh), hash_key(access), hash_key(new_refresh),
                                                    datetime.now(UTC) + timedelta(seconds=ACCESS_SECONDS),
                                                    client_id=f.get("client_id") or None,
                                                    keep_previous=scope == MODELS) if refresh else None
            if not row and refresh and scope == MODELS and (reused := await gateway.store.revoke_reused_grant(hash_key(refresh))):
                # The token before the current one: two hold this sign-in, and one of them isn't the person (OAuth 2.1, 4.3.1).
                # Laptops share theirs under a lock (signin.py). Agents' MCP sign-ins may race each other, so they're only refused.
                gateway.authn.forget(f"oauth:{reused}")
                log.warning("a laptop's sign-in was renewed twice with the same token, so it was ended: %s", reused)
            if not row:
                return _oauth_error("invalid_grant", "this sign-in has ended, or the refresh token was issued to another client; "
                                                     "sign in again")
            gateway.authn.forget(f"oauth:{row['id']}")
            user = await gateway.store.get_user(row["user_id"])
            if user and user.get("disabled_at"):  # ended for good: enabling them again doesn't bring it back
                await gateway.store.revoke_grant(row["id"], row["user_id"])
                return _oauth_error("invalid_grant", "this account is disabled")
            return tokens(access, new_refresh, scope)
        return _oauth_error("unsupported_grant_type", "grant_type must be authorization_code or refresh_token")

    @router.post("/oauth/revoke", include_in_schema=False)
    async def revoke(request: Request):
        form = await request.form()
        tok = str(form.get("token") or "")
        if tok.startswith(tuple(p for pair in PREFIXES.values() for p in pair)):
            gid = await gateway.store.revoke_grant_by_token(hash_key(tok))
            if gid:
                gateway.authn.forget(f"oauth:{gid}")
        return JSONResponse({}, headers={"cache-control": "no-store"})  # 200 whatever it was (RFC 7009)

    # ------------------------------------------------------------------ the person's own sign-ins

    @router.get("/v1/me/agents")
    async def my_agents(request: Request):
        try:
            p = await gateway.authn.authenticate_console(request)
        except AuthError as e:
            raise HTTPException(e.status, e.message)
        now = datetime.now(UTC)
        rows = [g for g in await gateway.store.list_grants(p.user_id) if not g.get("revoked_at") and g["expires_at"] > now]
        return {"agents": [{"id": g["id"], "client": g["client_name"], "scope": scope_of(g["client_id"]), "created_at": g["created_at"].isoformat(),
                            "last_used_at": g["last_used_at"].isoformat() if g.get("last_used_at") else None,
                            "expires_at": g["expires_at"].isoformat()} for g in sorted(rows, key=lambda g: g["created_at"], reverse=True)],
                "days": days()}

    @router.delete("/v1/me/agents/{grant_id}")
    async def sign_out_agent(grant_id: str, request: Request):
        try:
            p = await gateway.authn.authenticate_console(request)
        except AuthError as e:
            raise HTTPException(e.status, e.message)
        if not await gateway.store.revoke_grant(grant_id, p.user_id):
            raise HTTPException(404, "no such agent sign-in")
        gateway.authn.forget(f"oauth:{grant_id}")
        return {"ok": True}

    return router
