"""Who did what: the audit trail, and a trace of every refused request (decision 124).

One ASGI middleware (``RequestContext``) sees every request. One that changes something on an admin, sign-in or SCIM path
becomes an audit event, whatever the outcome: a new endpoint is recorded without doing anything. Handlers add what only
they know with ``note()`` (the key's role, what a person's record was before). An event goes three ways:

* a log line on the ``meritorder.audit`` logger, for the organization's own log system, which an admin here can't change;
* the ``audit_events`` table, which refuses updates and deletes: GET /v1/admin/audit, and the console;
* for the few that need eyes on them (``alert_for``), an alert.

A refused model request isn't an audit event: it gets a line on ``meritorder.requests`` and a place in a capped list, with
an id the caller also got (``x-meritorder-request-id``), so "I got a 429 at 10:42" can be answered. Neither holds prompts,
keys or passwords.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

log = logging.getLogger("meritorder.audit")
refused_log = logging.getLogger("meritorder.requests")

SAFE = {"GET", "HEAD", "OPTIONS"}
WATCHED = ("/v1/admin/", "/auth/", "/scim/v2/", "/v1/me/agents/", "/oauth/revoke")
# These change nothing (a check, an estimate, a page asking what it's about to show).
CHANGES_NOTHING = {"/v1/admin/config/validate", "/v1/admin/evals/estimate", "/v1/admin/judged-labels/estimate",
                   "/auth/invite/info", "/auth/oauth/request"}
ACTIONS = {
    ("POST", "/v1/admin/keys"): "key.create",
    ("DELETE", "/v1/admin/keys/{key_id}"): "key.revoke",
    ("POST", "/v1/admin/keys/{key_id}/rotate"): "key.rotate",
    ("PATCH", "/v1/admin/users/{user_id}"): "person.change",
    ("POST", "/v1/admin/invites"): "person.invite",
    ("DELETE", "/v1/admin/invites/{invite_id}"): "person.invite_withdraw",
    ("POST", "/v1/admin/users/{user_id}/reset"): "person.password_link",
    ("POST", "/v1/admin/users/{user_id}/two-factor/reset"): "person.two_factor_reset",
    ("PUT", "/v1/admin/config"): "config.save",
    ("POST", "/v1/admin/config/versions/{vid}/restore"): "config.restore",
    ("POST", "/v1/admin/levels/apply"): "config.level",
    ("POST", "/v1/admin/mcp/tools/{server}/{tool}/approve"): "mcp.approve_tool",
    ("POST", "/v1/admin/router/use"): "router.use",
    ("POST", "/v1/admin/gpu/{backend}/control"): "gpu.control",
    ("POST", "/v1/admin/gpu/stop-all"): "gpu.stop_all",
    ("POST", "/v1/admin/gpu/resume"): "gpu.resume",
    ("POST", "/v1/admin/stops"): "stop.set",
    ("DELETE", "/v1/admin/stops/{kind}/{name}"): "stop.lift",
    ("POST", "/v1/admin/revoke"): "credentials.revoke",
    ("POST", "/auth/login"): "sign_in.console",
    ("GET", "/auth/sso/callback"): "sign_in.console",
    ("POST", "/auth/exchange"): "sign_in.key",
    ("POST", "/auth/oauth/decide"): "sign_in.tool",
    ("DELETE", "/v1/me/agents/{grant_id}"): "sign_out.tool",
    ("POST", "/oauth/revoke"): "sign_out.tool",
    ("POST", "/auth/logout"): "sign_out.console",
    ("POST", "/auth/password"): "account.password",
    ("POST", "/auth/two-factor/enable"): "account.two_factor_on",
    ("POST", "/auth/two-factor/disable"): "account.two_factor_off",
    ("POST", "/auth/invite/accept"): "account.link_used",
}
# Matched on the path, not the route: a request refused before routing (no key at all) still has a name.
_NAMED = [(m, re.compile(re.sub(r"\{\w+\}", "([^/]+)", path.replace("{name}", "(.+)")) + "$"), name) for (m, path), name in ACTIONS.items()]
SIGN_INS = {"sign_in.console", "sign_in.key"}
FAILED_SIGN_INS = 10  # from one address, or for one account, within FAILED_WINDOW: an alert
FAILED_WINDOW = 600
REFUSED_KEPT = 2000
REFUSED_PER_SECOND = 20  # logged and kept by each process; the rest are only counted, so a flood can't fill either
SECTIONS_THAT_MATTER = ("auth", "backends", "mcp", "safeguards")  # of the config: who gets in, where keys and prompts go


@dataclass(eq=False)
class Context:
    """One HTTP request, as the trail sees it."""

    method: str
    path: str
    ip: str | None
    agent: str | None
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    principal: Any = None
    actor: str | None = None  # who, where it isn't a principal: SCIM, or the account a failed sign-in was for
    via: str | None = None
    action: str | None = None
    target: str | None = None
    outcome: str | None = None
    detail: dict = field(default_factory=dict)
    console: bool = False  # the console's own APIs, which the kill switches leave alone
    cut: bool = False  # an admin stopped whoever this is for (stops.cut)

    __hash__ = object.__hash__


_current: ContextVar[Context | None] = ContextVar("meritorder_request", default=None)


def current() -> Context | None:
    return _current.get()


def request_id() -> str | None:
    """The id of the HTTP request being answered, for log lines (logs.py)."""
    c = _current.get()
    return c.id if c else None


def acting(principal) -> None:
    """Who is calling, once their key or session is known (auth.py)."""
    if (c := _current.get()) is not None:
        c.principal = principal


def note(target: str | None = None, *, actor: str | None = None, via: str | None = None, outcome: str | None = None,
         action: str | None = None, **detail) -> None:
    """What a handler knows about the change it makes. Never a secret: keys by id, no passwords, tokens or codes."""
    if (c := _current.get()) is None:
        return
    c.target, c.actor, c.via = target or c.target, actor or c.actor, via or c.via
    c.outcome, c.action = outcome or c.outcome, action or c.action
    c.detail.update({k: v for k, v in detail.items() if v is not None})


def add(key: str, item: Any) -> None:
    """One more of something a request does several of (the people a group change moves)."""
    if (c := _current.get()) is not None and len(c.detail.setdefault(key, [])) < 100:
        c.detail[key].append(item)


# A setting that may hold a secret itself, not the name of its variable or file (value_env, key_file).
_SECRET = re.compile(r"\.(value|key|api_key|[a-z_]*(secret|password|token))$|headers\.[^.]+$", re.I)
_URL_PASSWORD = re.compile(r"://([^/@\s]+@|\S*\?)")  # or a query string, which is where some servers take a token


def changes(before: Any, after: Any, limit: int = 60) -> list[dict]:
    """What differs between two configs: a dotted path, and the values when they're short and plain."""
    out: list[dict] = []

    def plain(v: Any, path: str) -> Any:
        if isinstance(v, str) and (_SECRET.search(path) or _URL_PASSWORD.search(v)):
            return "(hidden)"  # the file may hold one in full; the console refuses that, and events can't be deleted
        return v if v is None or isinstance(v, (bool, int, float)) else (v[:80] if isinstance(v, str) else "…")

    def walk(a: Any, b: Any, path: str) -> None:
        if a == b:
            return
        if (a or b) and isinstance(a or {}, dict) and isinstance(b or {}, dict):  # a section added or removed is listed too
            a, b = a or {}, b or {}
            for k in sorted(set(a) | set(b), key=str):
                walk(a.get(k), b.get(k), f"{path}.{k}" if path else str(k))
        else:
            out.append({"path": path, "from": plain(a, path), "to": plain(b, path)})

    walk(before or {}, after or {}, "")
    return out[:limit] + ([{"path": f"and {len(out) - limit} more", "from": None, "to": None}] if len(out) > limit else [])


def event_of(c: Context, status: int) -> dict:
    p = c.principal
    name, found = next(((n, m) for method, pattern, n in _NAMED if method == c.method and (m := pattern.match(c.path))), (None, None))
    return {
        "ts": datetime.now(UTC), "request_id": c.id,
        "action": c.action or name or f"{c.method} {c.path}",
        "outcome": c.outcome or ("ok" if status < 400 else "denied" if status in (401, 403, 429) else "failed"), "status": status,
        "actor": c.actor or (p.user_id if p else None), "actor_role": p.role if p and not c.actor else None,
        "via": c.via or ((p.session or ("key" if p.key_id else "token")) if p else None),
        "key_id": p.key_id if p else None,
        "target": c.target or ("/".join(found.groups()) if found else None) or None,
        "ip": c.ip, "user_agent": c.agent, "detail": c.detail,
    }


def alert_for(e: dict) -> str | None:
    """What an admin should hear about at once, or None. Everything else is there to be looked up."""
    d, who, target = e["detail"], e["actor"] or "someone", e["target"]
    if e["outcome"] != "ok":
        return None
    if e["action"] == "key.create" and d.get("role") == "admin":
        return f"{who} made an admin key for {target}" + ("" if d.get("expires_at") else " that never expires")
    if e["action"] in ("person.change", "person.invite", "scim.user", "scim.group") and d.get("made_admin"):
        return f"{who} made {', '.join(d['made_admin'])} an admin"
    if e["action"] in ("config.save", "config.restore"):
        hit = sorted({c["path"].split(".")[0] for c in d.get("changes") or []} & set(SECTIONS_THAT_MATTER))
        if hit:
            return f"{who} changed {', '.join(hit)} in the configuration (version {d.get('version')})"
    if e["action"] == "stop.set":
        what = "everything" if target == "all" else f"{d.get('kind', '').replace('_', ' ')} {target}"
        return f"{who} stopped {what}" + (f" for {d['minutes']} minutes" if d.get("minutes") else "") + (f": {d['reason']}" if d.get("reason") else "")
    if e["action"] == "stop.lift":
        return f"{who} lifted the stop on {'everything' if target == 'all' else target}"
    if e["action"] == "credentials.revoke":
        return f"{who} ended the keys and sign-ins of {target}"
    if e["action"] == "person.two_factor_reset":
        return f"{who} turned off two-factor sign-in for {target}"
    if e["action"] == "sign_in.console" and d.get("static_key"):
        return f"a setup key from the configuration signed in to the console (as {who}); remove it once people have accounts"
    return None


async def record(gateway, event: dict) -> None:
    """Log it, keep it, and alert if it needs eyes. The log line comes first: it's there even when Postgres isn't."""
    log.info("%s", event["action"], extra={"fields": event})
    try:
        await gateway.store.add_audit_event(event)
    except Exception:
        log.exception("an audit event couldn't be saved; the line before this is its only copy")
    try:
        text = alert_for(event) or await _failed_sign_ins(gateway, event)
        if text:
            from .alerts import notify  # here, not above: auth.py imports this module, and alerts reaches auth

            await notify(text + f". From {event['ip'] or 'this server'}.", state=gateway.state, title=f"Security: {text}"[:120],
                         level="critical", page="reports/audit")
    except Exception:
        log.exception("an alert about an audit event failed")


async def _failed_sign_ins(gateway, e: dict) -> str | None:
    if e["action"] not in SIGN_INS or e["outcome"] == "ok" or e["detail"].get("code_wanted"):
        return None
    hit = [f"{how} {name}" for how, name in (("from", e["ip"]), ("for", e["actor"]))
           if name and await gateway.state.rate_hit(f"audit-failed:{how}:{name}", FAILED_WINDOW) == FAILED_SIGN_INS]
    return f"{FAILED_SIGN_INS} failed sign-ins {' and '.join(hit)} in {FAILED_WINDOW // 60} minutes" if hit else None


class RequestContext:
    """ASGI middleware, outermost: gives each request an id, and records it when it's one the trail watches."""

    def __init__(self, app, gateway):
        self.app, self.gateway = app, gateway
        self.second, self.count = 0, 0

    def kept(self, c: Context, status: int) -> bool:
        """Whether to record it. Events are kept for good, so callers nobody knows get only so many a second refused ones."""
        if c.principal is not None or status < 400:
            return True
        now = int(time.time())
        self.second, self.count = now, (self.count + 1 if now == self.second else 1)
        return self.count <= REFUSED_PER_SECOND

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        method, path = scope.get("method", "GET"), scope.get("path", "")
        c = Context(method=method, path=path, ip=(scope.get("client") or [None])[0],
                    agent=headers.get(b"user-agent", b"").decode("latin-1")[:200] or None)
        token = _current.set(c)
        status = 500

        async def watching(msg):
            nonlocal status
            if msg["type"] == "http.response.start":
                status = msg["status"]
                if not any(k.lower() == b"x-meritorder-request-id" for k, _ in msg.get("headers") or []):
                    msg = {**msg, "headers": [*(msg.get("headers") or []), (b"x-meritorder-request-id", c.id.encode())]}
            await send(msg)

        watched = (path not in CHANGES_NOTHING and scope["type"] == "http"
                   and ((method not in SAFE and path.startswith(WATCHED)) or path == "/auth/sso/callback"))
        c.console = not path.startswith(("/v1/", "/mcp/", "/v2/")) or path.startswith(("/v1/admin/", "/v1/reports/", "/v1/console/", "/v1/me/"))
        if scope["type"] == "http":
            self.gateway.running[c] = asyncio.current_task()
        try:
            await self.app(scope, receive, watching if scope["type"] == "http" else send)
        finally:
            self.gateway.running.pop(c, None)
            try:
                if self.gateway.announcements.outbox:
                    try:
                        await asyncio.shield(self.gateway.announcements.send(self.gateway.state))
                    except Exception as e:  # noqa: BLE001 (stops.follow sends it again)
                        log.warning("couldn't tell the other gateways about a changed credential yet: %s", type(e).__name__)
                if (watched and status not in (404, 405) or c.action) and self.kept(c, status):
                    event = event_of(c, status)
                    await asyncio.shield(record(self.gateway, event))
            finally:
                _current.reset(token)


class Refusals:
    """Requests answered with an error before any provider was called (proxy.reject)."""

    def __init__(self, state):
        self.state, self.second, self.count, self.tasks = state, 0, 0, set()

    def add(self, status: int, kind: str, message: str, limit: str | None = None) -> str:
        c = _current.get()
        rid = c.id if c else str(uuid.uuid4())
        now = int(time.time())
        self.second, self.count = now, (self.count + 1 if now == self.second else 1)
        if self.count > REFUSED_PER_SECOND:
            return rid
        p = c.principal if c else None
        row = {"ts": datetime.now(UTC).isoformat(timespec="milliseconds"), "request_id": rid, "status": status, "kind": kind,
               "reason": message[:500], "limit": limit, "user_id": p.user_id if p else None, "team": p.team if p else None,
               "key_id": p.key_id if p else None, "path": c.path if c else None, "ip": c.ip if c else None,
               "user_agent": c.agent if c else None}
        refused_log.info("refused %d: %s", status, message[:500], extra={"fields": row})
        task = asyncio.ensure_future(self._keep(row))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return rid

    async def _keep(self, row: dict) -> None:
        try:
            await self.state.push_refusal(row, REFUSED_KEPT)
        except Exception as e:  # noqa: BLE001 (the log line has it)
            refused_log.warning("a refused request couldn't be kept for the console: %s", type(e).__name__)


def _out(e: dict) -> dict:
    return {**e, "ts": e["ts"].isoformat(timespec="milliseconds") if isinstance(e["ts"], datetime) else e["ts"]}


def build_router(gateway) -> APIRouter:
    router = APIRouter(prefix="/v1/admin", tags=["audit"])

    async def caller(request: Request, lead: bool = False):
        from .auth import AuthError

        try:
            p = await gateway.authn.authenticate_console(request)
        except AuthError as e:
            raise HTTPException(e.status, e.message)
        if p.role != "admin" and not (lead and p.role == "team_lead"):
            raise HTTPException(403, "not allowed for your role")
        return p

    @router.get("/audit")
    async def events(request: Request, actor: str | None = None, action: str | None = None, target: str | None = None,
                     outcome: str | None = None, start: datetime | None = None, end: datetime | None = None,
                     before: int | None = Query(None, description="`next` from the page before"), limit: int = Query(100, ge=1, le=500)):
        """The audit trail, newest first. ``action`` may be a prefix ("key." or "sign_in")."""
        await caller(request)
        rows = await gateway.store.audit_events(actor=actor, action=action, target=target, outcome=outcome, start=start, end=end,
                                                before=before, limit=limit + 1)
        return {"events": [_out(r) for r in rows[:limit]], "next": rows[limit - 1]["id"] if len(rows) > limit else None}

    @router.get("/audit/export")
    async def export(request: Request, after: int = Query(0, ge=0, description="the last id you have")):
        """Every event after an id, oldest first, a JSON object a line: for a log system that collects on a schedule."""
        await caller(request)

        async def lines():
            last = after
            while rows := await gateway.store.audit_events(after=last, limit=500):
                for r in rows:
                    yield json.dumps(_out(r), default=str) + "\n"
                last = rows[-1]["id"]

        return StreamingResponse(lines(), media_type="application/x-ndjson")

    @router.get("/refusals")
    async def refusals(request: Request, id: str | None = None, user: str | None = None, limit: int = Query(200, ge=1, le=REFUSED_KEPT)):
        """The latest refused requests, newest first: which limit, policy or sign-in problem stopped each. A team lead sees
        their team's."""
        p = await caller(request, lead=True)
        rows = [r for r in await gateway.state.recent_refusals(REFUSED_KEPT)
                if (p.role == "admin" or r.get("team") == p.team) and (not id or r["request_id"] == id) and (not user or r.get("user_id") == user)]
        return {"refusals": rows[:limit]}

    return router
