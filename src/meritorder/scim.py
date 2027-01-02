"""SCIM 2.0 provisioning (RFC 7643/7644), the subset Microsoft Entra uses.

Entra (or Okta, etc.) pushes people and groups here as they change:
* People are keyed by ``externalId``. It must be their directory object ID, the
  same ID ``meritorder login`` uses, so provisioning and sign-in meet on one
  record. Entra's default mapping sends mailNickname instead: the setup maps
  objectId to externalId (docs/06), and an ``externalId`` that isn't an object
  ID raises an alert.
* Group membership recomputes a person's team and role with the same mapping as
  sign-in (Config → Access); an admin's pin on the People page still wins. A
  group counts by its ``externalId`` (the directory's object ID) only: its
  display name is whatever its owner typed.
* Deactivating or deleting someone in Entra disables them at once: every key
  stops working within a minute. Their spend history is kept; what they stored
  in the Responses API's stored mode is deleted.
* When the ids didn't meet (the mapping wasn't set), the person has a second
  record, made at sign-in, with the same email address. Deactivating them
  disables that record too and revokes its keys, and a group change that
  lowers their role lowers it there too.

Enabled by setting MERITORDER_SCIM_TOKEN; Entra sends it as a bearer token.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from . import trail
from . import alerts
from .auth import ROLE_RANK, assign
from .state import claim

log = logging.getLogger("meritorder.scim")
_GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
ENTERPRISE = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"
KEPT = {"department": "department", "costcenter": "cost_center"}  # its attributes kept here, and the tag each becomes
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
_FILTER = re.compile(r'^\s*(\w+(?:\.\w+)?)\s+eq\s+"([^"]*)"\s*$', re.IGNORECASE)
_MEMBER_PATH = re.compile(r'^members\[value eq "([^"]+)"\]$', re.IGNORECASE)


def scim_error(status: int, detail: str, scim_type: str | None = None) -> JSONResponse:
    body: dict[str, Any] = {"schemas": [ERROR_SCHEMA], "status": str(status), "detail": detail}
    if scim_type:
        body["scimType"] = scim_type
    return JSONResponse(body, status_code=status, media_type="application/scim+json")


def ok(body: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, media_type="application/scim+json")


SCIM = "scim"  # who disabled someone (users.disabled_by), when the directory did
GROUP_URN = "urn:ietf:params:scim:schemas:core:2.0:group:"


def _attribute_names(raw: str) -> set[str]:
    """A SCIM attribute list as plain lowercase names: ``members``, ``Members ``, the full form
    ``urn:ietf:params:scim:schemas:core:2.0:Group:members`` (RFC 7644 §3.10) and a sub-attribute's ``members.value`` all
    read as ``members``."""
    names = set()
    for a in raw.split(","):
        a = a.strip().lower()
        if a.startswith(GROUP_URN):
            a = a[len(GROUP_URN):]
        if a:
            names.add(a.split(".", 1)[0])
    return names


def wants_members(request: Request) -> bool:
    """Whether a group read returns its members (RFC 7644 §3.9): not when ``excludedAttributes`` names ``members`` (or a
    sub-attribute of it), and, when ``attributes`` is given, only if it names them. Entra sends
    ``excludedAttributes=members`` on every group it reads before an update (``GET /Groups/{id}``): a large group's
    member list each time. Only ``members`` is left out this way; the group's other attributes always come back."""
    q = request.query_params
    if "members" in _attribute_names(q.get("excludedAttributes") or ""):
        return False
    asked = q.get("attributes")
    return not asked or "members" in _attribute_names(asked)


def truthy(v: Any) -> bool:
    return v.strip().lower() == "true" if isinstance(v, str) else bool(v)


# The audit trail's name for a change, by (deletes, is about a group).
ACTION = {(False, False): "scim.user", (True, False): "scim.user_removed", (False, True): "scim.group", (True, True): "scim.group_removed"}


def build_router(gateway) -> APIRouter:
    router = APIRouter(prefix="/scim/v2", tags=["scim"])

    def authorized(request: Request) -> JSONResponse | None:
        # Two at once while the secret is changed: the new one here, the old one in _PREVIOUS until Entra has the new one.
        tokens = [t for t in (os.environ.get("MERITORDER_SCIM_TOKEN"), os.environ.get("MERITORDER_SCIM_TOKEN_PREVIOUS")) if t]
        if not os.environ.get("MERITORDER_SCIM_TOKEN"):
            return scim_error(404, "SCIM provisioning isn't enabled (set MERITORDER_SCIM_TOKEN)")
        sent = request.headers.get("authorization", "")
        if not any([hmac.compare_digest(sent.encode(), f"Bearer {t}".encode()) for t in tokens]):
            return scim_error(401, "invalid SCIM token")
        trail.note(actor="SCIM", via="scim", action=ACTION[request.method == "DELETE", "/Groups" in request.url.path]
                   if request.method not in ("GET", "HEAD") else None)
        return None

    def base_url(request: Request) -> str:
        return str(request.base_url).rstrip("/") + "/scim/v2"

    # ------------------------------------------------------------------ mapping

    async def recompute(user_id: str) -> None:
        """Team and role from group membership, using the sign-in mapping (pins still win)."""
        user = await gateway.store.get_user(user_id)
        if user is None:
            return
        oidc = gateway.cfg.auth.oidc
        groups = [g for g in await gateway.store.scim_groups() if user_id in (g.get("members") or [])]
        # Only the directory's own id for the group (externalId: Entra's object ID, what the mappings are keyed by and
        # what a token's groups claim carries). Never the display name, which a group's owner chooses, nor the id this
        # gateway gave the group.
        names = {g["external_id"] for g in groups if g.get("external_id")}
        team, role = "default", "user"
        if oidc:  # the sign-in mapping (auth.assign); Entra's addresses aren't verified, so only groups count
            found = assign(oidc, None, names)
            team, role = found.team, found.role
        await gateway.store.upsert_user(user_id, team, role, source="idp")
        gateway.authn.forget_user(user_id)
        now = await gateway.store.get_user(user_id) or user  # an admin's pin may have kept them where they were
        if (now["team"], now["role"]) != (user["team"], user["role"]):
            trail.add("people", {"id": user_id, "team": now["team"], "role": now["role"], "was": f"{user['team']}, {user['role']}"})
            if now["role"] == "admin" and user["role"] != "admin":
                trail.add("made_admin", user_id)
        # The record sign-in made for the same person, when the ids didn't meet: a role these groups no longer give is
        # taken away there too. Only ever lowered: the match is by email address, and an address must never raise
        # anyone (their next sign-in sets team and role from their own token's groups). An admin's pin still wins.
        for other in await same_email(user):
            if other.get("managed", "idp") == "idp" and ROLE_RANK.get(other["role"], 0) > ROLE_RANK.get(role, 0):
                await gateway.store.update_user(other["id"], role=role, managed="idp")
                gateway.authn.forget_user(other["id"])
                log.warning("SCIM: %s's groups now give the role %s; lowered %s (same email address, another id) to match",
                            user_id, role, other["id"])

    async def same_email(user: dict | None) -> list[dict]:
        """Other records with this record's email address: the same person under the id sign-in gave them, when
        provisioning and sign-in don't share an id. The address is the directory's (SCIM's), so it's trusted on this
        side; whoever else carries it can only lose by the match (disabled, or a lower role), never gain."""
        email = str((user or {}).get("email") or "").strip().lower()
        if "@" not in email:
            return []
        return [u for u in await gateway.store.list_users()
                if u["id"] != user["id"] and str(u.get("email") or "").strip().lower() == email]

    async def end_access(user_id: str) -> None:
        await gateway.store.revoke_user_sessions(user_id)  # console sessions and agents' sign-ins
        gateway.authn.forget_user(user_id)
        await gateway.stored.forget_user(user_id)  # what they stored in the Responses API's stored mode goes too

    async def disable(user_id: str) -> bool:
        """Deactivated or deleted in the directory: the record is disabled, and so is any other record with the same
        email address (the one sign-in made, when the ids didn't meet), whose keys are revoked: SCIM's ``active`` can
        bring back only the record it knows, so those stay off until an admin enables them or the person signs in to
        a fixed mapping."""
        user = await gateway.store.update_user(user_id, disabled=True, disabled_by=SCIM)
        if not user:
            return False
        trail.note(user_id, disabled=True)
        await end_access(user_id)
        for other in await same_email(user):
            await gateway.store.update_user(other["id"], disabled=True, disabled_by=SCIM)
            for k in await gateway.store.list_keys(user_id=other["id"]):
                if not k.get("revoked_at"):
                    await gateway.store.revoke_key(k["id"])
            await end_access(other["id"])
            log.warning("SCIM: %s was deactivated; also disabled %s (same email address, another id) and revoked its keys",
                        user_id, other["id"])
        return True

    async def check_external_id(body: dict, user_id: str) -> None:
        """With Entra, sign-in's id is the object ID (the token's ``oid``, a GUID). Anything else here (Entra's default
        mapping sends mailNickname) means provisioning and sign-in make two records for one person."""
        oidc = gateway.cfg.auth.oidc
        if not oidc or oidc.provider != "entra" or _GUID.match(str(body.get("externalId") or "")):
            return
        log.warning("SCIM: %s was provisioned with externalId %r, which isn't an Entra object ID; sign-in will make a second "
                    "record for them. Map objectId to externalId in the provisioning attribute mappings", user_id, body.get("externalId"))
        try:
            if await claim(gateway.state, "alert:scim-external-id", 86400):
                await alerts.notify(
                    f"Entra provisioning (SCIM) sent a person ({user_id}) whose externalId isn't their object ID. Sign-in uses the "
                    "object ID, so each person gets two records: one from provisioning and one from sign-in. Deactivating "
                    "someone still disables both when they share an email address, but group changes reach the sign-in "
                    "record only to lower a role. In Entra: Provisioning → Attribute mapping → Provision Microsoft Entra ID "
                    "Users → map objectId to externalId (docs/guides/access-and-budgets.md, SCIM provisioning).",
                    state=gateway.state, title="SCIM: externalId isn't the Entra object ID", page="people")
        except Exception as e:  # noqa: BLE001 (the alert is extra: provisioning goes on)
            log.warning("couldn't raise the SCIM externalId alert: %s", e)

    async def user_resource(u: dict, request: Request) -> dict:
        email = u.get("email")
        return {
            "schemas": [USER_SCHEMA], "id": u["id"], "externalId": u["id"], "userName": email or u["id"],
            "displayName": u.get("display_name"), "active": not u.get("disabled_at"),
            "emails": [{"value": email, "type": "work", "primary": True}] if email else [],
            "meta": {"resourceType": "User", "location": f"{base_url(request)}/Users/{u['id']}"},
        }

    def group_resource(g: dict, request: Request, members: bool = True) -> dict:
        out = {"schemas": [GROUP_SCHEMA], "id": g["id"], "externalId": g.get("external_id"), "displayName": g["display_name"],
               "meta": {"resourceType": "Group", "location": f"{base_url(request)}/Groups/{g['id']}"}}
        if members:
            out["members"] = [{"value": m} for m in g.get("members") or []]
        return out

    def listing(resources: list, request: Request) -> JSONResponse:
        try:
            start = max(int(request.query_params.get("startIndex", 1)), 1)
            # RFC 7644 §3.4.2.4: a negative count means 0; we advertise maxResults 200.
            count = min(max(int(request.query_params.get("count", 100)), 0), 200)
        except ValueError:
            return scim_error(400, "startIndex and count must be integers", "invalidValue")
        page = resources[start - 1: start - 1 + count]
        return ok({"schemas": [LIST_SCHEMA], "totalResults": len(resources), "startIndex": start, "itemsPerPage": len(page), "Resources": page})

    async def apply_user_attrs(user_id: str, attrs: dict) -> None:
        email = attrs.get("userName")
        emails = attrs.get("emails") or []
        if isinstance(emails, list) and emails:
            primary = next((e for e in emails if e.get("primary")), emails[0])
            email = primary.get("value") or email
        user = await gateway.store.get_user(user_id)
        await gateway.store.upsert_user(user_id, user["team"] if user else "default", user["role"] if user else "user",
                                        email=email, display_name=attrs.get("displayName"), source="ensure")
        trail.note(user_id, email=email)
        org = {KEPT[k.lower()]: str(v or "").strip()[:200] for k, v in (attrs.get(ENTERPRISE) or {}).items() if k.lower() in KEPT}
        if org:  # on everything they do from now on (auth._for_use)
            had = (user or {}).get("attributes") or {}
            now = {k: v for k, v in {**had, **org}.items() if v}
            if now != had:
                await gateway.store.set_attributes(user_id, now)
                gateway.authn.forget_user(user_id)
                trail.note(attributes=now)
        if "active" in attrs:
            if truthy(attrs["active"]) and user and user.get("disabled_at") and user.get("disabled_by") not in (None, SCIM):
                # An admin here shut them out: the directory, which sends "active" with every change, doesn't undo that.
                trail.note(kept_disabled=True)
                log.warning("SCIM says %s is active; they stay disabled, as %s set on the People page", user_id, user["disabled_by"])
            elif truthy(attrs["active"]):
                await gateway.store.update_user(user_id, disabled=False)
                gateway.authn.forget_user(user_id)
            else:
                await disable(user_id)

    # ------------------------------------------------------------------ discovery

    @router.get("/ServiceProviderConfig")
    async def service_provider_config(request: Request):
        if (err := authorized(request)) is not None:
            return err
        return ok({"schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"],
                   "patch": {"supported": True}, "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
                   "filter": {"supported": True, "maxResults": 200}, "changePassword": {"supported": False},
                   "sort": {"supported": False}, "etag": {"supported": False},
                   "authenticationSchemes": [{"type": "oauthbearertoken", "name": "Bearer token", "description": "MERITORDER_SCIM_TOKEN"}]})

    @router.get("/ResourceTypes")
    async def resource_types(request: Request):
        if (err := authorized(request)) is not None:
            return err
        return ok({"schemas": [LIST_SCHEMA], "totalResults": 2, "Resources": [
            {"id": "User", "name": "User", "endpoint": "/Users", "schema": USER_SCHEMA},
            {"id": "Group", "name": "Group", "endpoint": "/Groups", "schema": GROUP_SCHEMA}]})

    # ------------------------------------------------------------------ users

    @router.get("/Users")
    async def list_users(request: Request):
        if (err := authorized(request)) is not None:
            return err
        flt = request.query_params.get("filter")
        if flt:
            m = _FILTER.match(flt)
            if not m:
                return scim_error(400, f"unsupported filter: {flt}", "invalidFilter")
            attr, value = m.group(1).lower(), m.group(2)
            if attr in ("username", "emails.value"):
                u = await gateway.store.find_user_by_email(value) or await gateway.store.get_user(value)
            elif attr in ("externalid", "id"):
                u = await gateway.store.get_user(value)
            else:
                return scim_error(400, f"can't filter on {attr}", "invalidFilter")
            return listing([await user_resource(u, request)] if u else [], request)
        return listing([await user_resource(u, request) for u in await gateway.store.list_users()], request)

    @router.post("/Users")
    async def create_user(request: Request):
        if (err := authorized(request)) is not None:
            return err
        body = await request.json()
        user_id = body.get("externalId") or body.get("userName")
        if not user_id:
            return scim_error(400, "externalId or userName is required", "invalidValue")
        if await gateway.store.get_user(user_id):
            return scim_error(409, f"user {user_id} already exists", "uniqueness")
        if gateway.authn.static_identities(user_id):
            # The record would become the static key's as well: the key would act as this person's role (auth.py).
            return scim_error(409, f"{user_id} is the name of one of this gateway's static keys; send the directory's object "
                                   "ID as externalId, or rename the key's user in the config file", "uniqueness")
        await check_external_id(body, user_id)
        await apply_user_attrs(user_id, body)
        await recompute(user_id)
        return ok(await user_resource(await gateway.store.get_user(user_id), request), 201)

    @router.get("/Users/{user_id}")
    async def get_user(request: Request, user_id: str):
        if (err := authorized(request)) is not None:
            return err
        u = await gateway.store.get_user(user_id)
        return ok(await user_resource(u, request)) if u else scim_error(404, "no such user")

    @router.put("/Users/{user_id}")
    async def replace_user(request: Request, user_id: str):
        if (err := authorized(request)) is not None:
            return err
        if not await gateway.store.get_user(user_id):
            return scim_error(404, "no such user")
        await apply_user_attrs(user_id, await request.json())
        return ok(await user_resource(await gateway.store.get_user(user_id), request))

    @router.patch("/Users/{user_id}")
    async def patch_user(request: Request, user_id: str):
        if (err := authorized(request)) is not None:
            return err
        if not await gateway.store.get_user(user_id):
            return scim_error(404, "no such user")
        attrs: dict[str, Any] = {}
        for op in (await request.json()).get("Operations") or []:
            path, value = op.get("path"), op.get("value")
            if str(op.get("op", "")).lower() == "remove" and str(path or "").lower().startswith(ENTERPRISE.lower() + ":"):
                value = None  # no longer in a department
            elif str(op.get("op", "")).lower() not in ("replace", "add"):
                continue
            if path:
                key = {"active": "active", "displayname": "displayName", "username": "userName"}.get(path.lower())
                if key:
                    attrs[key] = value
                elif path.lower().startswith("emails"):
                    attrs["emails"] = [{"value": value, "primary": True}] if isinstance(value, str) else value
                elif path.lower().startswith(ENTERPRISE.lower()):
                    name = path[len(ENTERPRISE):].lstrip(":")
                    attrs.setdefault(ENTERPRISE, {}).update({name: value} if name else value if isinstance(value, dict) else {})
            elif isinstance(value, dict):
                for k, v in value.items():  # Entra also writes an extension's attribute as one long name
                    if k.lower().startswith(ENTERPRISE.lower() + ":"):
                        attrs.setdefault(ENTERPRISE, {})[k[len(ENTERPRISE) + 1:]] = v
                    else:
                        attrs[k] = v
        await apply_user_attrs(user_id, attrs)
        return ok(await user_resource(await gateway.store.get_user(user_id), request))

    @router.delete("/Users/{user_id}")
    async def delete_user(request: Request, user_id: str):
        if (err := authorized(request)) is not None:
            return err
        if not await disable(user_id):
            return scim_error(404, "no such user")
        return Response(status_code=204)

    # ------------------------------------------------------------------ groups

    @router.get("/Groups")
    async def list_groups(request: Request):
        if (err := authorized(request)) is not None:
            return err
        members = wants_members(request)
        groups = await gateway.store.scim_groups()
        flt = request.query_params.get("filter")
        if flt:
            m = _FILTER.match(flt)
            if not m:
                return scim_error(400, f"unsupported filter: {flt}", "invalidFilter")
            attr, value = m.group(1).lower(), m.group(2)
            field = {"displayname": "display_name", "externalid": "external_id", "id": "id"}.get(attr)
            if not field:
                return scim_error(400, f"can't filter on {attr}", "invalidFilter")
            groups = [g for g in groups if (g.get(field) or "") == value]
        return listing([group_resource(g, request, members) for g in groups], request)

    @router.post("/Groups")
    async def create_group(request: Request):
        if (err := authorized(request)) is not None:
            return err
        body = await request.json()
        if not body.get("displayName"):
            return scim_error(400, "displayName is required", "invalidValue")
        group = {"id": uuid.uuid4().hex, "display_name": body["displayName"], "external_id": body.get("externalId"),
                 "members": [m["value"] for m in body.get("members") or [] if m.get("value")]}
        await gateway.store.save_scim_group(group)
        trail.note(group["display_name"], external_id=group["external_id"], members=len(group["members"]))
        for uid in group["members"]:
            await recompute(uid)
        return ok(group_resource(group, request), 201)

    @router.get("/Groups/{gid}")
    async def get_group(request: Request, gid: str):
        if (err := authorized(request)) is not None:
            return err
        g = await gateway.store.scim_group(gid)
        return ok(group_resource(g, request, wants_members(request))) if g else scim_error(404, "no such group")

    async def _set_members(g: dict, members: list[str], request: Request, external_id: str | None) -> JSONResponse:
        """``external_id``: what the group's was before this request. If it changed, the group maps to another team or
        role now, so everyone in it is recomputed, not only who joined or left."""
        before = set(g.get("members") or [])
        g["members"] = list(dict.fromkeys(members))
        await gateway.store.save_scim_group(g)
        trail.note(g["display_name"], external_id=g.get("external_id"), members=len(g["members"]),
                   added=sorted(set(g["members"]) - before)[:50] or None, removed=sorted(before - set(g["members"]))[:50] or None)
        changed = before ^ set(g["members"]) if g.get("external_id") == external_id else before | set(g["members"])
        for uid in sorted(changed):
            await recompute(uid)
        return ok(group_resource(g, request))

    @router.patch("/Groups/{gid}")
    async def patch_group(request: Request, gid: str):
        if (err := authorized(request)) is not None:
            return err
        g = await gateway.store.scim_group(gid)
        if not g:
            return scim_error(404, "no such group")
        members = list(g.get("members") or [])
        external_id = g.get("external_id")
        for op in (await request.json()).get("Operations") or []:
            kind, path, value = str(op.get("op", "")).lower(), op.get("path") or "", op.get("value")
            values = [v.get("value") for v in value] if isinstance(value, list) else []
            m = _MEMBER_PATH.match(path)
            if kind == "add" and path.lower() == "members":
                members += [v for v in values if v and v not in members]
            elif kind == "remove" and m:
                members = [x for x in members if x != m.group(1)]
            elif kind == "remove" and path.lower() == "members":
                members = [x for x in members if x not in values] if values else []
            elif kind == "replace" and path.lower() == "members":
                members = [v for v in values if v]
            elif kind == "replace" and path.lower() == "displayname":
                g["display_name"] = value
            elif kind == "replace" and path.lower() == "externalid":
                g["external_id"] = value
            elif kind == "replace" and not path and isinstance(value, dict):
                g["display_name"] = value.get("displayName", g["display_name"])
                g["external_id"] = value.get("externalId", g.get("external_id"))
        return await _set_members(g, members, request, external_id)

    @router.put("/Groups/{gid}")
    async def replace_group(request: Request, gid: str):
        if (err := authorized(request)) is not None:
            return err
        g = await gateway.store.scim_group(gid)
        if not g:
            return scim_error(404, "no such group")
        body = await request.json()
        external_id = g.get("external_id")
        g["display_name"] = body.get("displayName", g["display_name"])
        g["external_id"] = body.get("externalId", g.get("external_id"))
        return await _set_members(g, [m["value"] for m in body.get("members") or [] if m.get("value")], request, external_id)

    @router.delete("/Groups/{gid}")
    async def delete_group(request: Request, gid: str):
        if (err := authorized(request)) is not None:
            return err
        g = await gateway.store.scim_group(gid)
        if not g:
            return scim_error(404, "no such group")
        await gateway.store.delete_scim_group(gid)
        trail.note(g["display_name"], external_id=g.get("external_id"))
        for uid in g.get("members") or []:
            await recompute(uid)
        return Response(status_code=204)

    return router
