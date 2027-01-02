"""Client authentication: virtual API keys, plus OIDC tokens (Entra, Google, others) exchanged for keys.

Harnesses send a Merit Order key as ``Authorization: Bearer <key>`` or
``x-api-key: <key>`` (so Claude Code and OpenAI SDKs work unchanged). Services
can send an OIDC access/ID token directly as the bearer token.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import trail
from .config import GOOGLE_ISSUERS, Config, OIDCConfig, local_or_https
from .outages import unreachable, within
from .store import hash_key

log = logging.getLogger("meritorder.auth")

ROLE_RANK = {"user": 0, "team_lead": 1, "finance": 2, "admin": 3}
SESSION_COOKIE = "mo_session"  # over plain HTTP (a laptop)
SECURE_SESSION_COOKIE = "__Host-mo_session"  # over HTTPS: the prefix keeps another subdomain from setting one for this host
LOAD_TEST_TAG = "load_test"  # on the worker's keys for load tests only (loadtest.py); refused on keys an admin makes
CSRF_HEADER = "x-meritorder-console"  # the console sends it on every call; a cross-site form or link can't
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# On a key a team lead made for someone else: the lead's id. Such a key works only while its person is on the team it was
# made for (the lead has seen its secret, and must not follow the person to another team). Set by the gateway only, and
# never one of the request's ledger tags.
LEAD_KEY_TAG = "issued_by_lead"
LOGIN_KEYS = ("oidc login", "password login")  # the names of keys `meritorder login` gets
BOOTSTRAP_USER = "admin"  # who MERITORDER_BOOTSTRAP_ADMIN_KEY signs in as


def lower_role(a: str, b: str) -> str:
    """The lower of two roles by ROLE_RANK. A person's record may lower what a key acts as, never raise it: a key a lead
    minted as `user` stays a user key even if its person turns out to be an admin."""
    return a if ROLE_RANK.get(a, 0) <= ROLE_RANK.get(b, 0) else b


class AuthError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class Principal:
    user_id: str
    team: str
    role: str = "user"
    key_id: str | None = None
    tags: dict = field(default_factory=dict)
    budget_usd_month: float | None = None  # the person's own monthly limit; None means their team's per-person default
    # The gateway's own requests (judged labels' replays and judging, judged.py): "replay" or "judge". Never from a key.
    internal: str | None = None
    attributes: dict = field(default_factory=dict)  # from the directory: department, cost_center (scim.py)
    session: str | None = None  # how the console session was opened ("password", "sso", "key"), for a request with its cookie

    def monthly_limit(self, team_default: float | None) -> float | None:
        return self.budget_usd_month if self.budget_usd_month is not None else team_default

    def at_least(self, role: str) -> bool:
        return ROLE_RANK.get(self.role, 0) >= ROLE_RANK[role]


def public_urls() -> list[str]:
    """MERITORDER_PUBLIC_URL: the addresses people reach this gateway at, comma-separated, the main one first."""
    return [u.strip().rstrip("/") for u in os.environ.get("MERITORDER_PUBLIC_URL", "").split(",") if u.strip()]


def check_public_urls() -> None:
    for u in public_urls():
        parts = urlsplit(u)
        if parts.scheme not in ("http", "https") or not parts.netloc or parts.path or parts.query:
            raise ValueError(f"MERITORDER_PUBLIC_URL must be addresses like https://llm.example.com, comma-separated; got {u!r}")


def public_base(headers, scheme: str = "http") -> str:
    """The address this request was sent to, as the browser sees it. With MERITORDER_PUBLIC_URL, always one of those: the
    request's headers only choose among them, so nobody can have the gateway write links or redirects to another host.
    Without it, as a proxy's X-Forwarded headers say, whoever sent them."""
    host = (headers.get("x-forwarded-host") or headers.get("host") or "").split(",")[0].strip()
    if known := public_urls():
        return next((u for u in known if urlsplit(u).netloc.lower() == host.lower()), known[0])
    proto = headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() or scheme
    return f"{proto}://{host}"


def check_same_origin(headers: dict[str, str]) -> None:
    """For a request sent with the session cookie that changes something: the console's header, and an Origin (when the
    browser sends one) naming this gateway. SameSite=Strict on the cookie already keeps it off cross-site requests."""
    if not headers.get(CSRF_HEADER):
        raise AuthError(403, f"a change made with the console's session needs the {CSRF_HEADER} header")
    origin = headers.get("origin")
    if origin and origin != "null":
        if urlsplit(origin).netloc.lower() != urlsplit(public_base(headers)).netloc.lower():
            raise AuthError(403, "this request came from another site")
    elif origin == "null":
        raise AuthError(403, "this request came from another site")


def secure_request(request) -> bool:
    """Whether the browser reached the gateway over HTTPS (directly or through a proxy that says so)."""
    return public_base(request.headers, request.url.scheme).startswith("https://") or (request.url.scheme == "https" and not public_urls())


def session_cookie_name(request) -> str:
    return SECURE_SESSION_COOKIE if secure_request(request) else SESSION_COOKIE


def session_token(request) -> str | None:
    """The console session's token from this request's cookie: over HTTPS only the __Host- one, which no other host can
    set, so a sibling subdomain can't sign a browser in to an account of its choosing."""
    return request.cookies.get(session_cookie_name(request))


def bearer_token(headers: dict[str, str]) -> str | None:
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return headers.get("x-api-key") or None


JWKS_REFETCH_SECONDS = 30.0  # the provider's signing keys are fetched at most this often, whatever tokens arrive
JWKS_MAX_AGE_SECONDS = 3600.0  # and again once they're this old, so a key the provider withdrew stops being accepted


class OIDCVerifier:
    def __init__(self, cfg: OIDCConfig):
        self.cfg = cfg
        self._discovery: dict | None = None
        self._jwks = None
        self._keys: dict = {}  # kid -> signing key, as last fetched
        self._keys_at: float | None = None  # when they were last fetched, or tried (time.monotonic)
        self._keys_ok_at: float | None = None  # when a fetch last worked
        self._keys_lock = asyncio.Lock()

    async def discovery(self) -> dict:
        if self._discovery is None:
            url = self.cfg.issuer.rstrip("/") + "/.well-known/openid-configuration"
            async with httpx.AsyncClient(timeout=10) as c:
                resp = await c.get(url)
                resp.raise_for_status()
                self._discovery = resp.json()
        return self._discovery

    async def verify(self, token: str, audience: str | None = None) -> dict:
        """The token's claims, if it's genuine, current and for this gateway: ``audience`` (default: the configured
        audience or client_id), the issuer, and an account allowed in."""
        import jwt

        disc = await self.discovery()
        if self._jwks is None:
            if not local_or_https(disc["jwks_uri"]):
                raise AuthError(503, "the identity provider's signing keys aren't served over https; sign-in is refused")
            self._jwks = jwt.PyJWKClient(disc["jwks_uri"], cache_keys=True)
        issuer = disc.get("issuer", self.cfg.issuer)
        google = issuer.rstrip("/") in GOOGLE_ISSUERS  # what the tokens are, however the configured issuer is spelled
        try:
            key = await self._signing_key(token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256", "RS384", "RS512", "ES256", "ES384"],
                audience=audience or self.cfg.audience or self.cfg.client_id,
                issuer=list(GOOGLE_ISSUERS) if google else issuer,
                options={"require": ["exp", "iss", "aud"]},  # a token without an expiry must not be valid forever
            )
        except jwt.PyJWTError as e:
            raise AuthError(401, f"invalid identity token: {e}")
        self._check_account(claims, google)
        return claims

    async def _signing_key(self, token: str):
        """The provider's key this token says it's signed with. The keys are fetched when a token names one that isn't
        known, but at most every JWKS_REFETCH_SECONDS: anyone can send a token with a made-up key id before signing in,
        and each must not become a call to the identity provider. Between fetches such a token is refused from memory."""
        import jwt

        kid = jwt.get_unverified_header(token).get("kid")

        def due() -> bool:
            now = time.monotonic()
            if self._keys_at is not None and now - self._keys_at < JWKS_REFETCH_SECONDS:
                return False
            return kid not in self._keys or self._keys_ok_at is None or now - self._keys_ok_at >= JWKS_MAX_AGE_SECONDS

        if due():
            async with self._keys_lock:
                if due():  # nobody fetched while this one waited
                    self._keys_at = time.monotonic()
                    try:
                        keys = await asyncio.to_thread(self._jwks.get_signing_keys, True)
                    except jwt.PyJWTError:
                        if kid not in self._keys:
                            raise
                        keys = None  # the provider can't be reached: the keys already known stand
                    if keys is not None:
                        self._keys = {k.key_id: k for k in keys}
                        self._keys_ok_at = self._keys_at
        key = self._keys.get(kid)
        if key is None:
            raise jwt.InvalidKeyError("it isn't signed with one of the identity provider's keys")
        return key

    def _check_account(self, claims: dict, google: bool = False) -> None:
        """A genuine token can still be for someone who mustn't get in: an address the provider says isn't verified, or
        (Google) an account outside the organization's Workspace domains. Google's issuer is shared by every Google
        account, so the `hd` claim is what keeps strangers out; the domain in an email address proves nothing."""
        if "email_verified" in claims and not _verified(claims):
            raise AuthError(403, "this account's email address isn't verified; verify it with your identity provider and sign in again")
        if google and not self.cfg.hosted_domains:  # the config check missed it (an issuer spelled another way): refuse everyone
            raise AuthError(403, "Google sign-in needs auth.oidc.hosted_domains (your Google Workspace domains): without it any "
                                 "Google account could sign in")
        if self.cfg.hosted_domains:
            hd = str(claims.get("hd") or "").lower()
            if hd not in self.cfg.hosted_domains:
                where = f"is in {hd}" if hd else "isn't in a Google Workspace"
                raise AuthError(403, f"sign-in is limited to accounts in {', '.join(self.cfg.hosted_domains)}; this one {where}")

    def check_group(self, claims: dict, groups: list[str] | None = None) -> None:
        """``required_groups``: refuse someone who is in none of them (``groups`` as for ``principal``)."""
        need = {g.strip().lower() for g in self.cfg.required_groups}
        if not need:
            return
        if groups is None and self.cfg.groups_claim not in claims and self.cfg.groups_claim in (claims.get("_claim_names") or {}):
            raise AuthError(403, "your sign-in lists too many groups for the gateway to see whether you may use it; ask your Merit Order "
                                 "admin to send only the groups assigned to the application (Entra: Token configuration)")
        have = (claims.get(self.cfg.groups_claim) or []) if groups is None else groups
        if not need & {str(g).lower() for g in have}:
            raise AuthError(403, "you aren't in a group that may use this gateway; ask your Merit Order admin for access")

    def principal(self, claims: dict, groups: list[str] | None = None) -> tuple[Principal, str | None, str | None]:
        """Team and role (``assign``) from the token's groups, or from ``groups`` when the gateway read them itself
        (Google Groups), and for a verified address, the email mappings."""
        if groups is None and self.cfg.groups_claim not in claims and self.cfg.groups_claim in (claims.get("_claim_names") or {}):
            # Entra's group overage: someone in more than 200 groups gets a pointer to Microsoft Graph instead of the list.
            # The gateway doesn't call Graph, so only the email mappings and the defaults apply (docs/06).
            log.warning("%s's token lists no groups (Entra group overage: more than 200 groups); group mappings don't apply. "
                        "Filter the token's groups to those assigned to the app, or map this person by email", user_id_of(claims))
        found = assign(self.cfg, verified_address(claims), (claims.get(self.cfg.groups_claim) or []) if groups is None else groups)
        email = claims.get(self.cfg.email_claim) or claims.get("email")
        return Principal(user_id=user_id_of(claims), team=found.team, role=found.role), email, claims.get("name")


def user_id_of(claims: dict) -> str:
    return str(claims.get("oid") or claims.get("sub"))


def verified_address(claims: dict) -> str | None:
    """The token's email address, lowercased, if the token says it's verified (Google's do; Entra's never say)."""
    return str(claims["email"]).lower() if claims.get("email") and _verified(claims) else None


def _verified(claims: dict) -> bool:
    return claims.get("email_verified") in (True, "true")  # older Google tokens sent the string


def _by_email(mapping: dict[str, str]) -> dict[str, str]:
    """Keys lowercased; a bare domain ("example.com") means the same as "@example.com"."""
    return {(k if "@" in k else "@" + k).lower(): v for k, v in mapping.items()}


@dataclass
class Assignment:
    """A team and role from the sign-in mappings, and which mapping gave each, as ``{"by": "address" | "group" |
    "domain" | "default", "key": ...}``. ``role_from`` is None when no mapping gave a role (everyone is a user)."""

    team: str
    role: str
    team_from: dict
    role_from: dict | None = None


def assign(cfg: OIDCConfig, address: str | None, groups) -> Assignment:
    """Team: the mapping for the exact address, else the first group in ``team_from_groups`` the person is in, else the
    address's domain, else ``default_team``. Role: the highest any of those mappings gives. Groups match ignoring case
    (Entra's are IDs, Google's are addresses). Address and domain mappings apply only to a verified ``address``."""
    member = {str(g).lower() for g in groups}
    domain = "@" + address.rpartition("@")[2] if address else None
    teams, roles = _by_email(cfg.team_from_emails), _by_email(cfg.role_from_emails)
    by_group = next(((g.lower(), t) for g, t in cfg.team_from_groups.items() if g.lower() in member), None)
    if address and address in teams:
        team, team_from = teams[address], {"by": "address", "key": address}
    elif by_group:
        team, team_from = by_group[1], {"by": "group", "key": by_group[0]}
    elif domain and domain in teams:
        team, team_from = teams[domain], {"by": "domain", "key": domain}
    else:
        team, team_from = cfg.default_team, {"by": "default", "key": None}
    role, role_from = "user", None
    candidates = [*(("group", g.lower(), r) for g, r in cfg.role_from_groups.items() if g.lower() in member),
                  ("address", address, roles.get(address or "")), ("domain", domain, roles.get(domain or ""))]
    for by, key, r in candidates:
        if r and ROLE_RANK[r] > ROLE_RANK[role]:
            role, role_from = r, {"by": by, "key": key}
    return Assignment(team=team, role=role, team_from=team_from, role_from=role_from)


LOOKUP_SECONDS = 5.0  # how long a key's lookup may take before Postgres counts as not answering
RETRY_LOOKUP_SECONDS = 5.0  # and how long known keys are then let in without asking it again


CHANGED = object()  # in place of a record that changed


@dataclass
class Known:
    """Keys, tokens and sign-ins as Postgres last said they were, for while it can't be reached (``auth.outage_grace_minutes``,
    decision 128). What is found revoked, ended or disabled leaves at once (``forget``, ``forget_user``)."""

    seen: dict[str, tuple[Principal, float, float]] = field(default_factory=dict)  # hash -> (principal, checked at, ends at)
    down_until: float = 0.0
    # static-key person -> (their record, read again after). CHANGED: it changed since, and hasn't been read again.
    limits: dict[str, tuple[Any, float]] = field(default_factory=dict)

    def add(self, h: str, principal: Principal, ends: float | None = None) -> None:
        if len(self.seen) >= 50_000:  # old ones go first: a dict keeps the order things were added in
            for old in list(self.seen)[:10_000]:
                del self.seen[old]
        self.seen.pop(h, None)
        self.seen[h] = (principal, time.time(), ends or float("inf"))

    def get(self, h: str, minutes: int) -> Principal | None:
        found = self.seen.get(h)
        return found[0] if found and time.time() < min(found[1] + minutes * 60, found[2]) else None

    def drop(self, gone) -> None:
        for h in [h for h, (principal, _, _) in self.seen.items() if gone(principal)]:
            del self.seen[h]


class Authenticator:
    def __init__(self, cfg: Config, store, state=None, known: Known | None = None):
        self.cfg = cfg
        self.known = known if known is not None else Known()  # kept across configuration changes
        self.store = store
        self.static: dict[str, Principal] = {}
        for sk in cfg.auth.static_keys:
            key = sk.resolved()
            if key and len(key) < 24:
                log.warning("static key for %s is %d characters; use at least 24 random ones (openssl rand -hex 24)", sk.user, len(key))
            if key:
                self.static[hash_key(key)] = Principal(user_id=sk.user, team=sk.team, role=sk.role, key_id=f"static:{sk.user}",
                                                       budget_usd_month=sk.budget_usd_month)
        bootstrap = os.environ.get("MERITORDER_BOOTSTRAP_ADMIN_KEY")
        if bootstrap:
            self.static[hash_key(bootstrap)] = Principal(user_id=BOOTSTRAP_USER, team="default", role="admin", key_id="static:bootstrap")
        self.oidc = OIDCVerifier(cfg.auth.oidc) if cfg.auth.oidc else None
        self.groups = None  # Google Groups (google_groups.py), when sign-in is Google's and reading groups is on
        if cfg.auth.oidc and cfg.auth.oidc.reads_google_groups:
            from .google_groups import GoogleGroups
            from .state import MemoryState

            self.groups = GoogleGroups(cfg.auth.oidc, store, state if state is not None else MemoryState(), forget=self.forget_user)
        self.stops = None  # kill switches and word of changed credentials (stops.py), set by the gateway
        self.announcements = None
        self._cache: dict[str, tuple[Principal, float]] = {}
        self._sessions: dict[str, tuple[Principal, float]] = {}  # console sessions, by the cookie's hash
        # Agents' MCP sign-ins (oauth.py), by the access token's hash: apart from keys', so a token never passes as a key.
        self._grants: dict[str, tuple[Principal, float]] = {}
        self._limits = self.known.limits

    def static_identities(self, user_id: str) -> list[Principal]:
        """Who the config file (auth.static_keys) and the bootstrap key say this id is: people who exist without a record.
        The bootstrap admin counts whether or not its key is set now, so nobody else can be given the name."""
        found = [Principal(user_id=sk.user, team=sk.team, role=sk.role) for sk in self.cfg.auth.static_keys
                 if sk.user.lower() == user_id.lower()]
        if user_id.lower() == BOOTSTRAP_USER:
            found.append(Principal(user_id=BOOTSTRAP_USER, team="default", role="admin"))
        return found

    async def authenticate(self, headers: dict[str, str], load_test: bool = False, console: bool = False) -> Principal:
        """``load_test``: the caller is the chat path (proxy.Gateway.handle), the only one a load test's key may use: its
        requests go to a fake provider there, and everywhere else they would reach a real one (loadtest.py).
        ``console``: for the console's APIs, which the kill switches (stops.py) leave alone."""
        principal = await self._authenticate(headers)
        if principal.tags.get(LOAD_TEST_TAG) and not load_test:
            raise AuthError(403, "a load test's key works only for /v1/messages and /v1/chat/completions")
        trail.acting(principal)
        return principal if console else self._for_use(principal)

    def _for_use(self, p: Principal) -> Principal:
        """Someone about to use models or tools: not if an admin stopped them, and with the tags their team and the
        directory put on everything they do. Those win over their key's, so nobody moves their spend elsewhere with a tag."""
        if self.stops is not None:
            self.stops.check(p)
        fixed = {**self.cfg.team(p.team).tags, **p.attributes}
        return replace(p, tags={**p.tags, **fixed}) if fixed else p

    async def _or_known(self, h: str, look_up) -> Principal | None:
        """What ``look_up`` finds in the store; while Postgres can't be reached, the principal as it was last found, for
        ``auth.outage_grace_minutes`` after that. A refusal is final: the key isn't let in from here again."""
        minutes = self.cfg.auth.outage_grace_minutes
        if time.time() < self.known.down_until and (principal := self.known.get(h, minutes)):
            return principal
        if self.known.down_until:  # was away: this request asks whether it's back, and the others go on meanwhile
            self.known.down_until = time.time() + LOOKUP_SECONDS
        try:
            found = await within(LOOKUP_SECONDS, look_up())
            self.known.down_until = 0.0
            return found
        except AuthError as e:
            self.known.down_until = 0.0
            was = self.known.seen.pop(h, None)
            if was and "account is disabled" in e.message:
                self.forget_user(was[0].user_id)
            raise
        except Exception as e:
            if unreachable(e) is None:
                raise
            self.known.down_until = time.time() + RETRY_LOOKUP_SECONDS
            principal = self.known.get(h, minutes)
            log.error("Postgres can't be reached to check a key (%s: %s): %s", type(e).__name__, e,
                      f"{principal.user_id}'s was checked lately and is let in" if principal else "the request is refused")
            if principal is None:
                raise AuthError(503, "the gateway can't check your key right now; try again in a few seconds") from e
            return principal

    async def _authenticate(self, headers: dict[str, str]) -> Principal:
        token = bearer_token(headers)
        if not token:
            raise AuthError(401, "missing API key: send 'Authorization: Bearer <key>' or 'x-api-key: <key>'")
        h = hash_key(token)
        cached = self._cache.get(h)
        if h not in self.static and not (cached and cached[1] > time.time()) and self.oidc and token.count(".") == 2 \
                and not token.startswith("mo-"):
            claims = await self.oidc.verify(token)
            groups = await self.groups.known_groups(user_id_of(claims)) if self.groups else None  # cached: no call on this path
            principal, _, _ = self.oidc.principal(claims, groups)
            self.oidc.check_group(claims, groups)
            ends = float(claims.get("exp", time.time() + 60))

            async def with_record() -> Principal:
                found = principal
                if await self.store.get_user(principal.user_id) is None:
                    # Their first use, with a token rather than a sign-in: the same checks, and a record, so they can be
                    # seen on the People page, given a limit and disabled.
                    found, _ = await self.sign_in(claims)
                found = await self._apply_user_record(found)
                self._cache[h] = (found, min(time.time() + 60, ends))
                self.known.add(h, found, ends)
                return found

            return await self._or_known(h, with_record)
        if token.startswith("mo-app-"):
            principal = await self.by_access_token(token)  # a person's own tools, signed in in the browser (decision 123)
            if principal:
                return principal
        try:
            return await self.by_key_hash(h)
        except AuthError as e:
            # A key can start with "mo-mcp" too (keys are random after "mo-"), so this is said only when no key matched.
            if token.startswith("mo-mcp") and e.message == "invalid API key":
                raise AuthError(401, "an agent's MCP sign-in works only for MCP servers (/mcp/...); send a Merit Order key here") from None
            raise

    async def authenticate_mcp(self, headers: dict[str, str]) -> Principal:
        """The MCP gateway: a Merit Order key as everywhere, or an agent's OAuth access token (oauth.py)."""
        token = bearer_token(headers)
        if token and token.startswith("mo-mcp-"):
            principal = await self.by_access_token(token)
            if principal:
                trail.acting(principal)
                return self._for_use(principal)
            try:
                principal = await self.by_key_hash(hash_key(token))  # a key that happens to start the same way
                if principal.tags.get(LOAD_TEST_TAG):
                    raise AuthError(403, "a load test's key works only for /v1/messages and /v1/chat/completions")
            except AuthError:
                raise AuthError(401, "this agent's sign-in isn't valid any more; sign in again (claude mcp login <server>, or /mcp "
                                     "in Claude Code; codex mcp login <server>)") from None
            trail.acting(principal)
            return self._for_use(principal)
        return await self.authenticate(headers)

    async def by_access_token(self, token: str) -> Principal | None:
        """An agent's sign-in (oauth.py): it acts as its person's record says now, at most with the role they had when they
        approved it, like a key. None if no sign-in has this token (it may be a key)."""
        h = hash_key(token)
        cached = self._grants.get(h)
        if cached and cached[1] > time.time():
            return cached[0]
        return await self._or_known(h, lambda: self._grant_from_store(h, laptop=token.startswith("mo-app-")))

    async def _grant_from_store(self, h: str, laptop: bool) -> Principal | None:
        row = await self.store.find_grant(h)
        if not row:
            return None
        now = datetime.now(UTC)
        if (row.get("revoked_at") or row["expires_at"] <= now) and laptop:
            raise AuthError(401, "this sign-in has ended; run 'meritorder login' again")
        if row.get("revoked_at") or row["expires_at"] <= now:
            raise AuthError(401, "this agent's sign-in has ended; sign in again (claude mcp login <server>, or /mcp in Claude Code; codex mcp login <server>)")
        if row["access_expires_at"] <= now:
            raise AuthError(401, "the access token has expired; the agent refreshes it")
        principal = Principal(user_id=row["user_id"], team=row["team"], role=row["role"], key_id=f"oauth:{row['id']}")
        principal = await self._apply_user_record(principal, key_role=row["role"])
        self._grants[h] = (principal, min(time.time() + 60, row["access_expires_at"].timestamp()))
        self.known.add(h, principal, row["access_expires_at"].timestamp())
        return principal

    async def by_key_hash(self, h: str) -> Principal:
        """The principal for a Merit Order key (static or issued), by its hash: also how a console session opened with a
        key is checked, so revoking the key ends the session."""
        if h in self.static:
            return await self._static_with_limit(self.static[h])
        cached = self._cache.get(h)
        if cached and cached[1] > time.time():
            return cached[0]
        return await self._or_known(h, lambda: self._key_from_store(h))

    async def _key_from_store(self, h: str) -> Principal:
        row = await self.store.find_key(h)
        if not row:
            raise AuthError(401, "invalid API key")
        now = datetime.now(UTC)
        if row.get("revoked_at"):
            if (await self.store.get_user(row["user_id"]) or {}).get("disabled_at"):  # disabling them ended it: say that
                raise AuthError(401, "this account is disabled; contact your Merit Order admin")
            raise AuthError(401, "API key has been revoked")
        if row.get("expires_at") and row["expires_at"] < now:
            raise AuthError(401, "API key has expired; run 'meritorder login' for a new one")
        tags = dict(row.get("tags") or {})
        by_lead = tags.pop(LEAD_KEY_TAG, None)
        principal = Principal(user_id=row["user_id"], team=row["team"], role=row["role"], key_id=row["id"], tags=tags)
        principal = await self._apply_user_record(principal, key_role=row["role"], only_team=row["team"] if by_lead else None)
        if tags.get(LOAD_TEST_TAG):
            principal = replace(principal, team=row["team"])  # the team the admin chose to test, whatever their own is
        self._cache[h] = (principal, time.time() + 60)
        self.known.add(h, principal, row["expires_at"].timestamp() if row.get("expires_at") else None)
        return principal

    async def authenticate_console(self, request) -> Principal:
        """The console's APIs (reports, console, admin, controls) and /auth: a key in the headers as everywhere, or the
        browser's session cookie. A cookie is sent by the browser on its own, so a request that changes something must
        also carry the console's own header and, if it says where it came from, come from this gateway (no cross-site
        request can do either: the gateway allows no other origin)."""
        headers = {k.lower(): v for k, v in request.headers.items()}
        if bearer_token(headers):
            return await self.authenticate(headers, console=True)
        token = session_token(request)
        if not token:
            raise AuthError(401, "sign in to the console, or send 'Authorization: Bearer <key>'")
        if request.method not in SAFE_METHODS:
            check_same_origin(headers)
        principal = await self.session_principal(token)
        trail.acting(principal)
        return principal

    async def session_principal(self, token: str) -> Principal:
        """A console session: its person's record as it is now (a minute's cache at most, like keys), or, for one opened
        with a key, that key as it is now."""
        h = hash_key(token)
        cached = self._sessions.get(h)
        if cached and cached[1] > time.time():
            return cached[0]
        row = await self.store.find_session(h)
        now = datetime.now(UTC)
        if not row or row.get("revoked_at") or row["expires_at"] <= now:
            raise AuthError(401, "your console session has ended; sign in again")
        if row.get("key_hash"):
            principal = await self.by_key_hash(row["key_hash"])
        else:
            user = await self.store.get_user(row["user_id"])
            if not user:
                raise AuthError(401, "your console session has ended; sign in again")
            if user.get("disabled_at"):
                raise AuthError(401, "this account is disabled; contact your Merit Order admin")
            # A session opened with a password a team lead's link set acts at most as that password's cap (decision 69).
            role = lower_role(user["role"], row["max_role"]) if row.get("max_role") else user["role"]
            principal = Principal(user_id=user["id"], team=user["team"], role=role, budget_usd_month=user.get("budget_usd_month"))
            if row["method"] == "sso":
                await self._seen(user["id"])  # using the console counts as using the gateway: a group removal lands here too
        principal = replace(principal, session=row["method"])  # a copy: the key's own cache entry stays a key's
        self._sessions[h] = (principal, min(time.time() + 60, row["expires_at"].timestamp()))
        return principal

    def forget_session(self, token: str) -> None:
        self._sessions.pop(hash_key(token), None)
        self._tell("session", hash_key(token))

    async def _apply_user_record(self, p: Principal, key_role: str | None = None, only_team: str | None = None) -> Principal:
        """The user's record (from the sign-in mappings at login, or set by an admin) decides team and role, so moving
        or disabling someone takes effect within a minute, whatever their keys say. For a key (``key_role``, the role it
        was issued with) the record may only lower the role: the key acts as the lower of the two. A key a team lead made
        for someone (``only_team``, the team it was made for) is refused once its person isn't on that team, or has no
        record: the lead knows the key, and manages only their own team's people."""
        user = await self.store.get_user(p.user_id)
        if only_team is not None and (not user or user["team"] != only_team):
            raise AuthError(401, f"this key was made by a team lead for team '{only_team}', and its person isn't on that team "
                                 "now; run 'meritorder login' or ask for a new key")
        if not user:
            return p
        if user.get("disabled_at"):
            raise AuthError(401, "this account is disabled; contact your Merit Order admin")
        await self._seen(p.user_id)
        role = user["role"] if key_role is None else lower_role(user["role"], key_role)
        return Principal(user_id=p.user_id, team=user["team"], role=role, key_id=p.key_id, tags=p.tags,
                         budget_usd_month=user.get("budget_usd_month"), attributes=user.get("attributes") or {})

    async def _seen(self, user_id: str) -> None:
        """With Google Groups: this person is using the gateway (a key, a token, or the console signed in with SSO), so
        their groups are read again at the next round."""
        if self.groups:
            try:
                await self.groups.seen(user_id)
            except Exception as e:  # noqa: BLE001 (a state hiccup mustn't refuse the request)
                log.warning("couldn't note %s as active for the Google groups refresh: %s", user_id, e)

    async def _static_with_limit(self, p: Principal) -> Principal:
        """A static key's team, role and limit come from the config file until the person has a record (People page,
        sign-in, SCIM). Then the record applies as it does to any key: disabling them refuses the key, their team is
        the record's, their role the lower of the record's and the file's, and a monthly limit there wins over the
        file's. The record is looked up at most once a minute per person."""
        cached = self._limits.get(p.user_id)
        if cached is None or cached[1] <= time.time():
            try:
                user = await within(LOOKUP_SECONDS, self.store.get_user(p.user_id))
            except Exception as e:  # static keys keep working without the database: as the record last was, else the file
                if cached and cached[0] is CHANGED:  # an admin may just have disabled them
                    raise AuthError(503, "the gateway can't check your account right now; try again in a few seconds") from e
                log.warning("couldn't read %s's record, using %s: %s", p.user_id, "the last one read" if cached and cached[0]
                            else "the config file's team, role and limit", e)
                user = cached[0] if cached else None
            cached = (user, time.time() + 60)
            self._limits[p.user_id] = cached
        user = cached[0]
        if not user:
            return p
        if user.get("disabled_at"):
            raise AuthError(401, "this account is disabled; contact your Merit Order admin")
        limit = user.get("budget_usd_month")
        return Principal(user_id=p.user_id, team=user.get("team") or p.team, role=lower_role(user.get("role") or p.role, p.role),
                         key_id=p.key_id, tags=p.tags, budget_usd_month=p.budget_usd_month if limit is None else limit,
                         attributes=user.get("attributes") or {})

    def _tell(self, kind: str, name: str) -> None:
        if self.announcements is not None:
            self.announcements.outbox.append((kind, name))

    def hear(self, kind: str, name: str) -> None:
        """Another gateway changed a credential: drop it here too, without telling everyone again."""
        mine, self.announcements = self.announcements, None
        try:
            if kind == "user":
                self.forget_user(name)
            elif kind == "key":
                self.forget(name)
            elif kind == "session":
                self._sessions.pop(name, None)
            elif kind == "all":
                self.forget_everything()
        finally:
            self.announcements = mine

    def forget_everything(self) -> None:
        for cache in (self._cache, self._sessions, self._grants, self.known.seen):
            cache.clear()
        for user_id in self._limits:
            self._limits[user_id] = (CHANGED, 0.0)
        self._tell("all", "")

    def forget_user(self, user_id: str) -> None:
        self._tell("user", user_id)
        if any(p.user_id == user_id for p in self.static.values()):
            self._limits[user_id] = (CHANGED, 0.0)
        self.known.drop(lambda p: p.user_id == user_id)
        for cache in (self._cache, self._sessions, self._grants):
            for h, (principal, _) in list(cache.items()):
                if principal.user_id == user_id:
                    cache.pop(h, None)

    def forget(self, key_id: str) -> None:
        """Drop a key from the lookup cache (after revocation) so it stops working at once on this gateway, and within
        seconds on the others (stops.Announcements), with the console sessions opened with it."""
        self._tell("key", key_id)
        self.known.drop(lambda p: p.key_id == key_id)
        for cache in (self._cache, self._sessions, self._grants):
            for h, (principal, _) in list(cache.items()):
                if principal.key_id == key_id:
                    cache.pop(h, None)

    async def sign_in(self, claims: dict) -> tuple[Principal, str | None]:
        """Someone with a verified identity token signs in (the CLI's device login, or the console's SSO): their record
        is created or refreshed from the sign-in mappings, and they act as it says (an admin's pinned team and role win).
        Refused for a disabled account. Returns their principal as the record has it, and their email address."""
        groups = None
        address = verified_address(claims)
        if self.groups and address:  # Google's tokens carry no groups: ask Google (or, if it can't answer, the cache)
            groups = await self.groups.at_sign_in(user_id_of(claims), address)
        principal, email, name = self.oidc.principal(claims, groups)
        trail.note(actor=principal.user_id, via="sso")
        self.oidc.check_group(claims, groups)
        if self.static_identities(principal.user_id):
            # The record would become the static key's too (_static_with_limit): the key would act as this person's role
            # and share their spend. Keys and invites refuse the same clash (admin.py, accounts.py).
            raise AuthError(403, f"your identity provider's id for you ({principal.user_id}) is the name of one of this gateway's "
                                 "static keys; ask your Merit Order admin to rename the key's user in the config file")
        current = await self.store.get_user(principal.user_id)
        if current and current.get("disabled_at"):  # refuse before a key or session exists, not on its first use
            raise AuthError(403, "this account is disabled; contact your Merit Order admin")
        if current is None and email and "@" in str(email):
            # A first sign-in under this id, and the directory's address for the person is a disabled record's: the same
            # person under another id (SCIM's, where its externalId wasn't the object ID, deactivated before they ever
            # signed in). A new record here would let them in again. As elsewhere, a match by address only takes
            # access away (decision 103); the record they already have, if any, isn't touched by this.
            address = str(email).strip().lower()
            for other in await self.store.list_users():
                if other.get("disabled_at") and other["id"] != principal.user_id and str(other.get("email") or "").strip().lower() == address:
                    log.warning("sign-in refused for %s: the record %s with the same email address is disabled", principal.user_id, other["id"])
                    raise AuthError(403, f"an account with your email address ({address}) is disabled here, so a new one isn't made for "
                                         "you; if you should have access, ask your Merit Order admin to enable or remove that account "
                                         f"(People: '{other['id']}')")
        if current is None and self.cfg.auth.oidc.require_provisioned:
            raise AuthError(403, "you haven't been given access to this gateway yet; ask your Merit Order admin")
        await self.store.upsert_user(principal.user_id, principal.team, principal.role, email, name)
        record = await self.store.get_user(principal.user_id) or {}
        self.forget_user(principal.user_id)  # the record may have changed: the next request reads it again
        return replace(principal, team=record.get("team") or principal.team, role=record.get("role") or principal.role), email

    async def end_replaced(self, user_id: str, old: str | None) -> None:
        """The key this computer had from its last `meritorder login`, when it signs in again: nobody needs it any more."""
        row = await self.store.find_key(hash_key(old)) if old else None
        if row and row["user_id"] == user_id and row.get("name") in LOGIN_KEYS and not row.get("revoked_at"):
            await self.store.revoke_key(row["id"])
            self.forget(row["id"])
            trail.note(replaced_key=row["id"])

    async def exchange(self, id_token: str, admin: bool = False, replaces: str | None = None) -> dict:
        """Trade a verified OIDC token for a short-lived Merit Order key. It acts as a user, whatever the person's role,
        unless they ask for their own (``admin``): coding agents hold this key (decision 123)."""
        if not self.oidc:
            raise AuthError(400, "OIDC is not configured on this gateway")
        claims = await self.oidc.verify(id_token)
        principal, email = await self.sign_in(claims)
        # The key is issued as the record says, so it acts as the person does now; a later change to their record can
        # lower it, never raise it.
        team, role = principal.team, principal.role if admin else lower_role(principal.role, "user")
        expires = datetime.now(UTC) + timedelta(days=self.cfg.auth.oidc.key_ttl_days)
        key_id, secret = await self.store.create_key(principal.user_id, team, role, name="oidc login", expires_at=expires)
        await self.end_replaced(principal.user_id, replaces)
        trail.note(key_id, actor=principal.user_id, via="sso", team=team, role=role, expires_at=expires.isoformat())
        return {"api_key": secret, "key_id": key_id, "expires_at": expires.isoformat(), "user": email or principal.user_id, "team": team, "role": role}
