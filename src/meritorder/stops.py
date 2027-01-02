"""Kill switches: stop a person, a team, a model, a provider, a tool server, or everything, within seconds (decision 125).

A stop is an entry in the setting ``stops`` in Postgres, mirrored to Redis. Every gateway reads the mirror every two seconds
(``follow``) and checks requests against the copy in its memory, so a stop costs a request nothing and holds while Redis is
away. It applies to what uses models and tools. The console and the admin API keep working: that's where it's lifted.

Stopping a person, a team or everything also cuts their answers under way. ``revoke`` ends credentials instead: keys, console
sessions and laptops' sign-ins, of a person, a team or everyone. And what one gateway learns about a credential that changed
(``Announcements``) the others hear in the same two seconds, where each used to find out from its own cache within a minute.

* GET    /v1/admin/stops                 what's stopped, by whom and why (admin)
* POST   /v1/admin/stops                 stop something (admin)
* DELETE /v1/admin/stops/{kind}/{name}   let it run again (admin); everything is ``all/all``
* POST   /v1/admin/revoke                end a person's, a team's or everyone's credentials (admin)
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, model_validator

from . import trail
from .auth import AuthError, hash_key, session_token

log = logging.getLogger("meritorder")

Kind = Literal["all", "user", "team", "model", "backend", "tool_server"]
MIRROR = "stops"
FOLLOW_SECONDS = 2
REREAD_ROUNDS = 15  # every this many, each gateway reads Postgres too: whoever saved a stop may be gone before Redis is back


class Stop(BaseModel):
    kind: Kind
    name: str = Field(default="all", max_length=300)
    reason: str | None = Field(default=None, max_length=300)  # callers see it
    minutes: int | None = Field(default=None, ge=1, le=60 * 24 * 90)  # lifts itself after this long

    @model_validator(mode="after")
    def _named(self) -> "Stop":
        if (self.kind == "all") != (self.name == "all"):
            raise ValueError("say what to stop: a name for everything but kind 'all'")
        return self


class Revoke(BaseModel):
    user: str | None = Field(default=None, max_length=300)
    team: str | None = Field(default=None, max_length=300)
    everyone: bool = False

    @model_validator(mode="after")
    def _one(self) -> "Revoke":
        if sum((bool(self.user), bool(self.team), self.everyone)) != 1:
            raise ValueError("say whose credentials to end: user, team or everyone")
        return self


class Stops:
    """What's stopped, as this process knows it."""

    def __init__(self):
        self.doc: dict[str, dict] = {}  # "kind:name" -> who, when, why, until
        self.behind = True  # Redis may not have what Postgres has: at the start, and after a save here until it's sent
        self.saved = False  # this process saved one that Redis may not have

    def active(self) -> dict[str, dict]:
        now = time.time()
        return {k: v for k, v in self.doc.items() if not v.get("until") or v["until"] > now}

    def why(self, kind: str, name: str = "all") -> str | None:
        """What to tell the caller, or None if it isn't stopped."""
        s = self.doc.get(f"{kind}:{name}")
        if s is None or (s.get("until") and s["until"] <= time.time()):
            return None
        what = {"all": "this gateway is stopped", "user": "your access is stopped", "team": f"team '{name}' is stopped",
                "model": f"model '{name}' is stopped", "backend": "stopped", "tool_server": f"tool server '{name}' is stopped"}[kind]
        return f"{what} by an admin" + (f": {s['reason']}" if s.get("reason") else "")

    def refusal(self, p) -> str | None:
        """Why this caller may not use models or tools now."""
        return (self.why("all") or self.why("user", p.user_id) or self.why("team", p.team)) if self.doc else None

    def check(self, p) -> None:
        if why := self.refusal(p):
            raise AuthError(403, why)  # not a 429 or 503: clients send those again, over and over


def apply(gateway) -> None:
    """Put the stops where routing looks: on the backends, and on each team's list of models. Again after a new config."""
    stops = gateway.stops
    for b in gateway.backends.values():
        b.stopped = stops.why("backend", b.name)
    models = {k.split(":", 1)[1]: stops.why(*k.split(":", 1)) for k in stops.active() if k.startswith("model:")}
    for t in gateway.cfg.teams:
        t._stopped_models = models
    gateway.cfg._stopped_models = models


async def send(gateway) -> dict:
    """Postgres's stops, put in Redis. Read again afterwards: another gateway may have saved one in between, and the older
    copy must not stay there."""
    doc = await gateway.store.get_setting(MIRROR) or {}
    while True:
        take(gateway, doc)  # before Redis has it: this process knows it now, whether or not Redis answers
        await gateway.state.set_json(MIRROR, doc)
        now = await gateway.store.get_setting(MIRROR) or {}
        if now == doc:
            return doc
        doc = now


async def load(gateway) -> None:
    """The stops as Redis has them; from Postgres where Redis doesn't (a new or emptied one) or may be behind, and then
    Redis has them again. One made here while Redis was away holds here, and is sent when it's back."""
    stops = gateway.stops
    try:
        doc = None
        if stops.behind:
            try:
                doc = await send(gateway)
                stops.behind = stops.saved = False
            except Exception:  # noqa: BLE001
                if stops.saved:
                    raise  # Redis's copy is older than what this process holds
        if doc is None:
            doc = await gateway.state.get_json(MIRROR)
        if doc is None:
            doc = await send(gateway)
        take(gateway, doc)
    finally:
        apply(gateway)  # every time: one may have run out


def take(gateway, doc: dict) -> None:
    if doc != gateway.stops.doc:
        gateway.stops.doc = doc
        cut(gateway)


def cut(gateway) -> int:
    """End the answers under way for whoever is stopped now."""
    n = 0
    for c, task in list(gateway.running.items()):
        if c.principal is not None and not c.console and not c.cut and gateway.stops.refusal(c.principal):
            c.cut = True
            task.cancel()
            n += 1
    if n:
        log.warning("stopped by an admin: cut %d requests under way", n)
    return n


class Announcements:
    """Credentials that changed, told to every gateway: ("user", id), ("key", id), ("session", hash) or ("all", "")."""

    def __init__(self):
        self.outbox: list[tuple[str, str]] = []
        self.last: str | None = None

    async def send(self, state) -> None:
        while self.outbox:
            out, self.outbox = self.outbox, []
            try:
                await state.announce(out)
            except Exception:
                self.outbox = out + self.outbox  # the next round tries again
                raise

    async def hear(self, gateway) -> None:
        self.last, heard = await gateway.state.announced(self.last)
        for kind, name in heard:
            gateway.authn.hear(kind, name)


async def follow(gateway) -> None:
    for n in itertools.count(1):
        if n % REREAD_ROUNDS == 0:
            gateway.stops.behind = True
        for step in (lambda: load(gateway), lambda: gateway.announcements.send(gateway.state), lambda: gateway.announcements.hear(gateway)):
            try:
                await step()
            except Exception as e:  # noqa: BLE001 (Redis away: what this process knows still holds)
                log.warning("couldn't follow the kill switches and credential changes: %s: %s", type(e).__name__, e)
        await asyncio.sleep(FOLLOW_SECONDS)


def build_router(gateway) -> APIRouter:
    router = APIRouter(prefix="/v1/admin", tags=["controls"])
    lock = asyncio.Lock()

    async def admin(request: Request):
        try:
            p = await gateway.authn.authenticate_console(request)
        except AuthError as e:
            raise HTTPException(e.status, e.message)
        if p.role != "admin":
            raise HTTPException(403, "only an admin can do this")
        return p

    def view() -> dict:
        return {"stops": [{"kind": k.split(":", 1)[0], "name": k.split(":", 1)[1], **v} for k, v in
                          sorted(gateway.stops.active().items(), key=lambda kv: -kv[1]["at"])]}

    async def save(change) -> None:
        async with lock:
            doc = {k: v for k, v in (await gateway.store.get_setting(MIRROR) or {}).items() if not v.get("until") or v["until"] > time.time()}
            change(doc)
            await gateway.store.set_setting(MIRROR, doc)
            gateway.stops.behind = gateway.stops.saved = True
            take(gateway, doc)  # here at once, whatever Redis does
            try:
                await load(gateway)
            except Exception as e:  # noqa: BLE001 (follow sends it when Redis is back; until then no gateway serves requests)
                log.warning("the kill switches are saved, and go to the other gateways when Redis is back: %s: %s", type(e).__name__, e)

    async def people(name: str) -> list[str]:
        """The ids behind an id or an email address, as the People page shows them: none for a typo. An address can have two
        records (one from the directory, one from signing in), and both are theirs."""
        if await gateway.store.get_user(name) is not None:
            return [name]
        if static := gateway.authn.static_identities(name):  # the id as the config file spells it
            return sorted({i.user_id for i in static})
        return [u["id"] for u in await gateway.store.list_users() if (u.get("email") or "").lower() == name.strip().lower()] if "@" in name else []

    async def a_team(name: str) -> bool:
        """One in the configuration, or one people are on without it being there (a sign-in mapping can name any)."""
        return (any(t.name == name for t in gateway.cfg.teams) or any(k.team == name for k in gateway.cfg.auth.static_keys)
                or bool(await gateway.store.list_users(team=name)))

    def known(kind: str, name: str) -> bool:
        return {"model": lambda: gateway.cfg.model(name) is not None,
                "backend": lambda: gateway.cfg.backend(name) is not None,
                "tool_server": lambda: any(s.name == name for s in gateway.cfg.mcp.servers)}.get(kind, lambda: True)()

    @router.get("/stops")
    async def stops(request: Request):
        await admin(request)
        return view()

    @router.post("/stops")
    async def stop(request: Request, body: Stop):
        p = await admin(request)
        if not (await a_team(body.name) if body.kind == "team" else known(body.kind, body.name)):  # a typo must not look like a stop
            raise HTTPException(404, f"there's no {body.kind.replace('_', ' ')} called '{body.name}'")
        names = [body.name]
        if body.kind == "user" and not (names := await people(body.name)):
            raise HTTPException(404, f"there's no person called '{body.name}'; use their id or email address from the People page")
        if body.kind == "model":
            names = [gateway.cfg.model(body.name).name]
        entry = {"by": p.user_id, "at": time.time(), "reason": body.reason, "until": time.time() + body.minutes * 60 if body.minutes else None}
        trail.note(", ".join(names), kind=body.kind, reason=body.reason, minutes=body.minutes)
        await save(lambda doc: doc.update({f"{body.kind}:{name}": entry for name in names}))
        return view()

    @router.delete("/stops/{kind}/{name:path}")
    async def resume(request: Request, kind: Kind, name: str):
        await admin(request)
        names = [name] if f"{kind}:{name}" in gateway.stops.doc else await people(name) if kind == "user" else []
        names = [n for n in names if f"{kind}:{n}" in gateway.stops.doc]  # the same address that stopped them lifts it
        if not names:
            raise HTTPException(404, "that isn't stopped")
        trail.note(", ".join(names), kind=kind)
        await save(lambda doc: [doc.pop(f"{kind}:{n}", None) for n in names])
        return view()

    @router.post("/revoke")
    async def revoke(request: Request, body: Revoke):
        """End every key, console session and laptop sign-in of a person, a team or everyone, but the caller's own. They can
        sign in again: to keep someone out, disable or stop them. Keys in the config file aren't ended."""
        p = await admin(request)
        token = session_token(request)
        who = await people(body.user) if body.user else [None]
        if not who or body.team and not await a_team(body.team):  # "ended 0 keys" would read as done
            raise HTTPException(404, f"there's no {'person' if body.user else 'team'} called '{body.user or body.team}'")
        ended = {"keys": 0, "sessions": 0, "sign_ins": 0}
        for user in who:
            for k, n in (await gateway.store.revoke_credentials(user_id=user, team=body.team, keep_key=p.key_id,
                                                                keep_session=hash_key(token) if token else None)).items():
                ended[k] += n
        gateway.authn.forget_everything()
        static = [i.user_id for u in {k.user for k in gateway.cfg.auth.static_keys} for i in gateway.authn.static_identities(u)
                  if body.everyone or i.user_id in who or i.team == body.team]
        trail.note(", ".join(u for u in who if u) or body.team or "everyone", **ended)
        return {**ended, "not_ended": sorted(set(static)),
                "note": "Keys in the config file (not_ended) keep working until they're removed there." if static else None}

    return router
