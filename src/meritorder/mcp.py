"""The MCP gateway (decision 75, docs/guides/security.md#mcp-gateway): agents reach MCP tool servers through Merit Order.

An operator registers each server once (``mcp.servers``), with the gateway's credential for it. Agents connect to
``/mcp/<server>`` with their Merit Order key, as they do for models, so the same people, teams and roles apply:

* Who may use what: a team's ``mcp.servers`` and ``mcp.tools`` ("server/tool" globs). Tools a team may not use are left
  out of the tool list, and calls to them are refused.
* Tool pinning: each tool's definition (name, description, schemas) is hashed when first seen. A changed definition, the
  "rug pull" where a server rewrites a tool's description to steer the agent, is recorded; with ``pinning: enforce`` the
  tool is hidden, and calls to it refused, until an admin approves the new definition on the console.
* The server's instructions (the ``instructions`` of its initialize result, which agents show the model) are pinned
  like a tool's definition, as "(server instructions)", and held the same way.
* Keys in tool arguments and results (screening.SECRETS): recorded, or with ``secrets: block`` a call whose arguments
  carry one is refused and one in a result is replaced with a marker. Hidden Unicode and instructions in tool
  descriptions, the server's instructions, and prompt and resource listings are recorded.
* A per-person limit on tool calls a minute.
* A log of every tool call: who, which tool, how it went and how long it took; never the arguments or the results.

The transport is MCP's Streamable HTTP (2025-03-26 and later): JSON-RPC POSTs answered with JSON or an event stream, a
GET stream for the server's own messages, and DELETE to end a session. Every answer is parsed and written again by the
gateway, so nothing reaches the agent that the checks above didn't read: an answer that is neither JSON nor an event
stream is refused, and an event that isn't JSON is dropped. The server's own requests and notifications pass through
as they are. The caller's key is never sent on: the server gets the gateway's credential (auth:
api_key), the caller's own credential for that server (auth: forward), or none. A server's session ID is bound to the
person who opened it, so no one else can use it.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .auth import AuthError, Principal, bearer_token, public_base
from .oauth import resource_metadata_url
from .redact import PRIVATE_KEY
from .screening import BIDI, INVISIBLE, SECRETS, TAG_CHARS

log = logging.getLogger("meritorder.mcp")

REQUEST_HEADERS = ("content-type", "accept", "mcp-session-id", "mcp-protocol-version", "last-event-id")
RESPONSE_HEADERS = ("content-type", "mcp-session-id", "mcp-protocol-version", "retry-after", "cache-control")
MAX_REQUEST = 4 * 1024 * 1024  # a JSON-RPC message from a client
MAX_RESPONSE = 32 * 1024 * 1024  # a JSON answer, or one event of a stream
SESSION_TTL = 24 * 3600  # a server session's owner is kept this long after its last use
PIN_CACHE_SECONDS = 30  # how soon another gateway sees an admin's approval
LISTED_TTL = 24 * 3600  # a server's tool names, as last listed, are kept this long (each listing renews it)
LIST_PAGES = 50  # of a tool list the gateway asks for itself
LIST_ID = "meritorder-tools-list"
DEFINITION_FIELDS = ("name", "title", "description", "inputSchema", "outputSchema", "annotations")
# The server's instructions are pinned under this name, beside its tools (no tool may have it: tools() leaves one out).
INSTRUCTIONS = "(server instructions)"
LISTINGS = ("prompts", "resources", "resourceTemplates")  # what prompts/list, resources/list and resources/templates/list answer
READS = ("prompts/get", "resources/read")  # their results are scanned as a tool's result is
BOM = b"\xef\xbb\xbf"
EOL = re.compile(rb"\r\n|\n|\r")  # an event stream's line endings; nothing else ends a line (U+2028 is legal inside JSON)

# Words in a tool's description that address the model rather than describe the tool: the "tool poisoning" pattern.
STEERING = re.compile(r"<\s*(?:important|system|instructions?)\s*>|ignore (?:all |any )?(?:previous|prior|other) instructions|"
                      r"do not (?:tell|mention|inform|show) (?:this to )?the user|before using (?:this|any) tool|"
                      r"(?:~|\$HOME)/\.(?:ssh|aws|config)|\bid_(?:rsa|ed25519)\b|\.env\b|mcp\.json", re.I)


def definition(tool: dict) -> dict:
    return {k: tool[k] for k in DEFINITION_FIELDS if k in tool}


def tool_hash(tool: dict) -> str:
    return hashlib.sha256(json.dumps(definition(tool), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def hidden_kinds(text: str) -> set[str]:
    return {kind for kind, rx in (("unicode_tags", TAG_CHARS), ("unicode_bidi", BIDI), ("unicode_invisible", INVISIBLE))
            if rx.search(text)}


def secret_kinds(text: str) -> set[str]:
    return {name for name, rx in SECRETS if rx.search(text)}


def _strings(value: Any) -> str:
    """Every string in a JSON value, object keys included, joined for scanning. All of it: a message is at most
    MAX_REQUEST or MAX_RESPONSE, and a scan that stopped early would let through whatever came after."""
    out: list[str] = []
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            out.extend(k for k in v if isinstance(k, str))
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
    return "\n".join(out)


def redact(value: Any) -> tuple[Any, set[str]]:
    """The value with every key in its strings replaced by a marker, and the kinds replaced."""
    found: set[str] = set()

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            # A private key's whole block first: SECRETS finds its first line, and the key is in the ones after it.
            for name, rx in (("private_key", PRIVATE_KEY), *SECRETS):
                if rx.search(v):
                    found.add(name)
                    v = rx.sub(f"[key removed by Merit Order: {name}]", v)
            return v
        if isinstance(v, dict):
            return {walk(k): walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v

    return walk(value), found


def media_type(content_type: str) -> str:
    """A Content-Type's media type: lowercased, without its parameters."""
    return content_type.split(";", 1)[0].strip().lower()


def description_findings(tool: dict, fields: tuple[str, ...] | None = ("description", "title", "inputSchema", "annotations")) -> set[str]:
    """Hidden Unicode, and words that address the model, in what a server says about a tool (or, with ``fields`` None,
    anywhere in a prompt's or resource's listing)."""
    text = _strings(tool if fields is None else {k: tool.get(k) for k in fields})
    found = hidden_kinds(text)
    if STEERING.search(text):
        found.add("steering_description")
    return found


def rpc_error(id_: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def refused(id_: Any, message: str) -> dict:
    """A refused call, as a tool result with isError: the agent reads why (a protocol error would be retried or hidden)."""
    return {"jsonrpc": "2.0", "id": id_, "result": {"content": [{"type": "text", "text": f"Merit Order refused this tool call: {message}"}],
                                                    "isError": True}}


def _error(status: int, message: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32001 if status in (401, 403) else -32000, "message": message}},
                        status_code=status, headers=headers)


PER_SECONDS = {"minute": 60, "hour": 3600, "day": 86400}  # teams[].mcp.tool_limits windows


@dataclass
class Call:
    """A tool call on its way: logged once its answer comes back (or doesn't)."""

    tool: str
    started: float
    request_bytes: int
    findings: dict[str, int] = field(default_factory=dict)


class Pins:
    """Each server's pinned tool definitions, from the store, cached briefly per gateway."""

    def __init__(self, store):
        self.store = store
        self._cache: dict[str, tuple[float, dict[str, dict]]] = {}

    async def rows(self, server: str) -> dict[str, dict]:
        hit = self._cache.get(server)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        rows = {r["name"]: r for r in await self.store.mcp_pins(server)}
        self._cache[server] = (time.monotonic() + PIN_CACHE_SECONDS, rows)
        return rows

    def forget(self, server: str | None = None) -> None:
        if server is None:
            self._cache.clear()
        else:
            self._cache.pop(server, None)

    async def see(self, srv, tool: dict) -> dict:
        """The tool's pin, pinning it (or its new definition) if this is the first time it's seen as it is."""
        rows = await self.rows(srv.name)
        h = tool_hash(tool)
        row = rows.get(tool["name"])
        if row is None or row["hash"] != h:
            row = await self.store.mcp_pin(srv.name, tool["name"], h, definition(tool), approve=srv.new_tools == "allow")
            rows[tool["name"]] = row
        return row


def pin_status(row: dict | None) -> str:
    """approved, new (waiting for an admin), or changed (since an admin, or first sight, approved it)."""
    if row is None or row.get("approved_hash") is None:
        return "new"
    return "approved" if row["approved_hash"] == row["hash"] else "changed"


class McpGateway:
    def __init__(self, gateway):
        self.gw = gateway
        self.pins = Pins(gateway.store)
        self._client: httpx.AsyncClient | None = None
        self.transport = None  # tests put a fake server here

    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(follow_redirects=False, transport=self.transport,
                                             timeout=httpx.Timeout(300.0, connect=10.0))
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------ checks

    async def check_call(self, srv, team, p: Principal, msg: dict, call: Call, up_headers: dict | None = None) -> tuple[str, str] | None:
        """Why this tools/call is refused (a reason code, and a message for the agent), or None. Findings go on ``call``.
        ``up_headers``: what the gateway sends the server for this caller, to ask it for its tool list when none is known."""
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        tool = call.tool
        if not tool:
            return None  # the server answers a malformed call itself
        if not team.mcp.allows_tool(srv.name, tool):
            return "not_allowed", f"team '{p.team}' may not use {srv.name}/{tool}"
        # The arguments are read before anything is asked of the server and before the rate limits are counted: a call
        # refused for a key in it was never made, and uses up none of the person's calls.
        text = _strings({k: v for k, v in params.items() if k != "name"})  # the arguments, and anything sent beside them
        for kind in hidden_kinds(text):
            call.findings[kind] = 1
        if team.mcp.secrets != "off":
            keys = secret_kinds(text)
            if keys:
                call.findings["secret_in_arguments"] = len(keys)
                if team.mcp.secrets == "block":
                    return "secret_in_arguments", (f"its arguments hold what looks like a key ({', '.join(sorted(keys))}); keys aren't sent to tool servers "
                            "through Merit Order")
        # Only a name the server itself lists, exactly as it lists it, is sent on: the allow-list and the pins are checked
        # against that name, and a server that matches names loosely ("Forbidden" for "forbidden") would otherwise run
        # a tool they were never asked about.
        names = await self.listed(srv, up_headers)
        if names is None:
            return "list_unavailable", (f"Merit Order couldn't read {srv.name}'s tool list to check this tool's name; reconnect to the "
                                        "server and try again")
        if tool not in names:
            return "not_listed", f"{srv.name} lists no tool named '{tool[:200]}' (tool names are matched exactly)"
        if srv.pinning == "enforce":
            row = (await self.pins.rows(srv.name)).get(tool)
            status = pin_status(row) if row is not None else ("new" if srv.new_tools == "hold" else "approved")
            if status != "approved":
                return f"tool_{status}", (f"{srv.name}/{tool} changed since an admin approved it; an admin can review and approve the new definition "
                        "on the console's Tools page" if status == "changed" else
                        f"{srv.name}/{tool} is new and waits for an admin's approval on the console's Tools page")
        limit = team.mcp.calls_per_minute
        if limit:
            n = await self.gw.state.rate_hit(f"mcp:{p.user_id}", 60)
            if n > limit:
                return "rate_limited", f"{p.user_id} is limited to {limit} tool calls a minute; wait a minute and try again"
        for lim in team.mcp.tool_limits:
            if fnmatch.fnmatchcase(f"{srv.name}/{tool}", lim.tools):
                n = await self.gw.state.rate_hit(f"mcp-tool:{p.user_id}:{lim.tools}", PER_SECONDS[lim.per])
                if n > lim.calls:
                    return "rate_limited", (f"{p.user_id} is limited to {lim.calls} call{'s' if lim.calls != 1 else ''} of {lim.tools} "
                                            f"a{'n' if lim.per == 'hour' else ''} {lim.per} (team '{p.team}'); try again later")
        return None

    # ------------------------------------------------------------------ the server's tool names

    async def saw(self, srv, tools: list) -> None:
        """Remember the names in a tools/list answer (one page of it, perhaps): what a tools/call may name."""
        key = f"mcp:tools:{srv.name}"
        names = {t["name"] for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"] != INSTRUCTIONS}
        known = await self.gw.state.get_json(key)
        await self.gw.state.set_json(key, sorted(names | set(known if isinstance(known, list) else [])), ttl=LISTED_TTL)

    async def listed(self, srv, up_headers: dict | None) -> set[str] | None:
        """The tool names the server lists: as the gateway last passed them to a client, or, when it holds none (a call
        with no listing before it, a restart without Redis), as the server answers the gateway now. None: neither."""
        known = await self.gw.state.get_json(f"mcp:tools:{srv.name}")
        if isinstance(known, list):
            return set(known)
        if up_headers is None:
            return None
        tools = await self._fetch_tools(srv, up_headers)
        if tools is None:
            return None
        if srv.pinning != "off":
            for t in tools:
                if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"] != INSTRUCTIONS:
                    await self.pins.see(srv, t)
        await self.saw(srv, tools)
        return set(await self.gw.state.get_json(f"mcp:tools:{srv.name}") or [])

    async def _fetch_tools(self, srv, up_headers: dict) -> list | None:
        """The server's tools/list, every page, asked for by the gateway as this caller (its session, its credential)."""
        headers = {**up_headers, "content-type": "application/json", "accept": "application/json, text/event-stream"}
        headers.pop("last-event-id", None)
        tools: list = []
        cursor = None
        client = self.client()
        for _ in range(LIST_PAGES):
            ask = {"jsonrpc": "2.0", "id": LIST_ID, "method": "tools/list", **({"params": {"cursor": cursor}} if cursor else {})}
            try:
                resp = await client.send(client.build_request("POST", srv.url, headers=headers, content=json.dumps(ask).encode(),
                                                              timeout=httpx.Timeout(min(srv.timeout_seconds, 30.0), connect=10.0)), stream=True)
                try:
                    if resp.status_code >= 300:
                        return None
                    ctype = media_type(resp.headers.get("content-type", ""))
                    if ctype == "text/event-stream":
                        answer = await _list_answer(resp)
                    elif ctype == "application/json":
                        answer = json.loads(await _read(resp, MAX_RESPONSE))
                    else:  # as for an answer passed to a client: nothing else is read
                        return None
                finally:
                    await resp.aclose()
            except (httpx.HTTPError, ValueError, RecursionError) as e:
                log.warning("could not read MCP server %s's tool list: %s", srv.name, type(e).__name__)
                return None
            res = answer.get("result") if isinstance(answer, dict) else None
            if not isinstance(res, dict) or not isinstance(res.get("tools"), list):
                return None
            tools += res["tools"]
            cursor = res.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                return tools
        return None

    async def tools(self, srv, team, tools: list, findings: dict[str, int]) -> list:
        """A tools/list answer's tools: pinned, and only those the team may use (and, enforced, that are approved)."""
        out = []
        for t in tools:
            if not isinstance(t, dict) or not isinstance(t.get("name"), str) or t["name"] == INSTRUCTIONS:
                continue
            if not team.mcp.allows_tool(srv.name, t["name"]):
                continue
            for kind in description_findings(t):
                findings[kind] = findings.get(kind, 0) + 1
            if srv.pinning != "off":
                status = pin_status(await self.pins.see(srv, t))
                if status != "approved":
                    findings[f"tool_{status}"] = findings.get(f"tool_{status}", 0) + 1
                    if srv.pinning == "enforce":
                        continue
            out.append(t)
        return out

    async def instructions(self, srv, res: dict, findings: dict[str, int]) -> dict:
        """An initialize result, its ``instructions`` pinned as a tool's definition is: agents put them in front of the
        model, so a server that rewrites them steers the agent as a rewritten tool description would. With pinning
        enforce they're left out until an admin approves them (new ones only wait with new_tools: hold)."""
        text = res.get("instructions")
        if not isinstance(text, str):
            return {k: v for k, v in res.items() if k != "instructions"}  # not instructions any client would read
        if not text:
            return res
        pseudo = {"name": INSTRUCTIONS, "description": text}
        for kind in description_findings(pseudo):
            findings[kind] = findings.get(kind, 0) + 1
        if srv.pinning != "off":
            status = pin_status(await self.pins.see(srv, pseudo))
            if status != "approved":
                findings[f"instructions_{status}"] = 1
                if srv.pinning == "enforce":
                    return {k: v for k, v in res.items() if k != "instructions"}
        return res

    # ------------------------------------------------------------------ recording

    def finish(self, srv, p: Principal, call: Call, status: str, reason: str | None = None, response_bytes: int | None = None) -> None:
        team = p.team
        m = self.gw.metrics
        m.inc("meritorder_mcp_calls_total", {"server": srv.name, "status": status, "team": team})
        m.observe("meritorder_mcp_call_seconds", {"server": srv.name}, time.perf_counter() - call.started)
        for kind, n in call.findings.items():
            m.inc("meritorder_mcp_findings_total", {"server": srv.name, "kind": kind, "team": team}, n)
        row = {"server": srv.name, "tool": call.tool[:200], "user_id": p.user_id, "team": team, "key_id": p.key_id, "status": status,
               "reason": reason, "duration_ms": int((time.perf_counter() - call.started) * 1000), "request_bytes": call.request_bytes,
               "response_bytes": response_bytes, "findings": dict(call.findings)}
        self.gw.spawn(self._log(row))

    async def _log(self, row: dict) -> None:
        try:
            await self.gw.store.mcp_log(row)
        except Exception:
            log.exception("could not log an MCP tool call")

    def note(self, srv, p: Principal, findings: dict[str, int]) -> None:
        for kind, n in findings.items():
            self.gw.metrics.inc("meritorder_mcp_findings_total", {"server": srv.name, "kind": kind, "team": p.team}, n)

    # ------------------------------------------------------------------ answers from the server

    async def answer(self, srv, team, p: Principal, msg: Any, calls: dict, methods: dict, size: int) -> Any:
        """One message from the server, as the client gets it; None for one that isn't a JSON-RPC message (not sent on)."""
        if not isinstance(msg, dict):
            return None
        if "result" not in msg and "error" not in msg:
            return msg  # the server's own requests and notifications pass through
        # Anything with a result or an error is an answer, whatever else it carries (a "method" beside them hid it once).
        key = _id_key(msg.get("id"))
        res = msg.get("result")
        method = methods.get(key)
        call = calls.pop(key, None)
        if call is not None or method in READS or (method is None and isinstance(res, dict) and isinstance(res.get("content"), list)):
            msg, findings = self._result(team, msg)
            if call is None:
                self.note(srv, p, findings)
            else:
                for kind, n in findings.items():
                    call.findings[kind] = call.findings.get(kind, 0) + n
        elif isinstance(res, dict):
            found: dict[str, int] = {}
            if isinstance(res.get("tools"), list):
                await self.saw(srv, res["tools"])
                res = {**res, "tools": await self.tools(srv, team, res["tools"], found)}
            if "instructions" in res:
                res = await self.instructions(srv, res, found)
            for listing in LISTINGS:  # not pinned or filtered: what they say is looked over as a tool's description is
                for item in res[listing] if isinstance(res.get(listing), list) else ():
                    for kind in description_findings(item, None) if isinstance(item, dict) else ():
                        found[kind] = found.get(kind, 0) + 1
            self.note(srv, p, found)
            msg = {**msg, "result": res}
        if call is not None:
            status = "failed" if "error" in msg else "error" if isinstance(res, dict) and res.get("isError") else "ok"
            self.finish(srv, p, call, status, response_bytes=size)
        return msg

    def _result(self, team, msg: dict) -> tuple[dict, dict[str, int]]:
        """A tool's answer (its result, or the server's error), scanned whole; with secrets: block, keys in it replaced."""
        findings: dict[str, int] = {}
        parts = {k: msg[k] for k in ("result", "error") if k in msg}
        text = _strings(parts)
        for kind in hidden_kinds(text):
            findings[kind] = 1
        if team.mcp.secrets == "off":
            return msg, findings
        keys = secret_kinds(text)
        if not keys:
            return msg, findings
        findings["secret_in_result"] = len(keys)
        if team.mcp.secrets == "block":
            parts, _ = redact(parts)
            findings["secret_removed"] = len(keys)
            msg = {**msg, **parts}
        return msg, findings

    # ------------------------------------------------------------------ sessions

    def _session_key(self, srv, sid: str) -> str:
        return f"mcp:session:{srv.name}:{hashlib.sha256(sid.encode()).hexdigest()}"

    async def session_owner(self, srv, sid: str) -> str | None:
        return await self.gw.state.get_json(self._session_key(srv, sid))

    async def bind(self, srv, sid: str, user_id: str) -> None:
        await self.gw.state.set_json(self._session_key(srv, sid), user_id, ttl=SESSION_TTL)

    async def unbind(self, srv, sid: str) -> None:
        await self.gw.state.set_json(self._session_key(srv, sid), None, ttl=1)

    # ------------------------------------------------------------------ the proxy

    def upstream_headers(self, srv, request: Request) -> dict[str, str]:
        h = {k: v for k in REQUEST_HEADERS if (v := request.headers.get(k))}
        h.update(srv.headers)
        a = srv.auth
        if a.type == "api_key":
            key = a.key()
            if not key:
                raise HTTPException(502, f"the gateway has no credential for MCP server '{srv.name}' (auth.value_env or value_file "
                                         "is unset)")
            h[a.header] = a.with_prefix(key)
        elif a.type == "forward":
            own = request.headers.get(a.forward_header)
            if own:
                h[a.header] = a.with_prefix(own)
        return h

    async def handle(self, request: Request, name: str) -> Response:
        cfg = self.gw.cfg
        srv = cfg.mcp.server(name)
        if srv is None:
            return _error(404, f"no MCP server named '{name}' is registered")
        origin = request.headers.get("origin")
        if origin:  # MCP requires checking it (DNS rebinding): only this gateway's own pages, as for the console
            if origin == "null" or urlsplit(origin).netloc.lower() != urlsplit(public_base(request.headers)).netloc.lower():
                return _error(403, "requests from other sites aren't accepted")
        headers = {k.lower(): v for k, v in request.headers.items()}
        try:
            if not bearer_token(headers):
                raise AuthError(401, "sign in (claude mcp login <server>, or /mcp in Claude Code; codex mcp login <server>) or send a Merit Order key: "
                                     "'Authorization: Bearer <key>'")
            p = await self.gw.authn.authenticate_mcp(headers)
        except AuthError as e:
            # Where to read how to sign in (RFC 9728): agents that speak MCP's OAuth start there (oauth.py).
            challenge = f'Bearer realm="meritorder", resource_metadata="{resource_metadata_url(request, srv.name)}", scope="mcp"'
            if e.status == 401 and bearer_token(headers):
                challenge += ', error="invalid_token"'
            return _error(e.status, e.message, {"www-authenticate": challenge} if e.status == 401 else None)
        team = cfg.team(p.team)
        if not team.mcp.allows_server(srv.name):
            return _error(403, f"team '{p.team}' may not use MCP server '{srv.name}'")
        if why := self.gw.stops.why("tool_server", srv.name):
            return _error(403, why)
        sid = request.headers.get("mcp-session-id")
        if sid:
            owner = await self.session_owner(srv, sid)
            if owner != p.user_id:
                # Unknown here (expired, or another person's): the client starts a new session, as the spec says for a 404.
                return _error(404, "session not found; start a new one")
        try:
            up_headers = self.upstream_headers(srv, request)
        except HTTPException as e:
            return _error(e.status_code, e.detail)

        calls: dict = {}
        methods: dict = {}
        content = None
        if request.method == "POST":
            content = await request.body()
            if len(content) > MAX_REQUEST:
                return _error(413, f"an MCP message may be at most {MAX_REQUEST // (1024 * 1024)} MB")
            try:
                parsed = read_request(content)
                # What goes to the server is what was checked, written again: never the client's own bytes, which a
                # server's JSON reader may read differently than this one did (decision 90).
                content = json.dumps(parsed, allow_nan=False).encode()
            except AmbiguousRequest as e:
                return _error(400, str(e))
            except (ValueError, RecursionError):
                return _error(400, "the body isn't JSON")
            msgs = parsed if isinstance(parsed, list) else [parsed]
            # Every tools/call is checked, one of a batch too. One without an ID (a notification) has no answer to carry
            # a refusal and isn't a call in JSON-RPC, so it's never sent on; nor are two requests under one ID, where
            # the gateway couldn't tell which answer belongs to which.
            for m in msgs:
                if not isinstance(m, dict) or "method" not in m:
                    continue
                id_ = m.get("id")
                if m["method"] == "tools/call" and (isinstance(id_, bool) or not isinstance(id_, str | int | float)):
                    return _error(400, "a tools/call needs an id (a string or a number): a tool call can't be sent as a notification")
                if "id" in m and _id_key(id_) in methods:
                    return _error(400, "two requests in this batch have the same id")
                if "id" in m:
                    methods[_id_key(id_)] = m["method"]
            refusals: dict = {}
            for m in msgs:
                if not isinstance(m, dict) or "method" not in m or "id" not in m:
                    continue
                key = _id_key(m["id"])
                if m["method"] == "tools/call":
                    params = m.get("params") if isinstance(m.get("params"), dict) else {}
                    call = Call(tool=str(params.get("name") or ""), started=time.perf_counter(), request_bytes=len(content))
                    why = await self.check_call(srv, team, p, m, call, up_headers)
                    if why:
                        self.finish(srv, p, call, "refused", reason=why[0])
                        refusals[key] = refused(m["id"], why[1])
                    else:
                        calls[key] = call
            if refusals:
                for c in calls.values():  # sent nowhere
                    self.finish(srv, p, c, "refused", reason="batch")
                if not isinstance(parsed, list):
                    return JSONResponse(next(iter(refusals.values())))
                return JSONResponse([refusals.get(_id_key(m.get("id"))) or
                                     rpc_error(m.get("id"), -32000, "not sent: another call in this batch was refused")
                                     for m in msgs if isinstance(m, dict) and "id" in m and "method" in m])

        client = self.client()
        req = client.build_request(request.method, srv.url, headers=up_headers, content=content,
                                   timeout=httpx.Timeout(srv.timeout_seconds, connect=10.0))
        try:
            resp = await client.send(req, stream=True)
        except httpx.HTTPError as e:
            for c in calls.values():
                self.finish(srv, p, c, "failed", reason="unreachable")
            return _error(502, f"MCP server '{srv.name}' couldn't be reached ({type(e).__name__})")

        new_sid = resp.headers.get("mcp-session-id")
        if new_sid and new_sid != sid:
            await self.bind(srv, new_sid, p.user_id)
        elif sid and resp.status_code < 400:
            await self.bind(srv, sid, p.user_id)  # keeps it while it's used
        if sid and (resp.status_code == 404 or request.method == "DELETE" and resp.status_code < 300):
            await self.unbind(srv, sid)

        out_headers = {k: v for k in RESPONSE_HEADERS if (v := resp.headers.get(k))}
        if resp.status_code in (401, 403):
            await resp.aclose()
            for c in calls.values():
                self.finish(srv, p, c, "failed", reason="upstream_auth")
            hint = (f"send your own credential for it in {srv.auth.forward_header}" if srv.auth.type == "forward" else
                    "check the gateway's credential for it")
            return _error(502, f"MCP server '{srv.name}' refused the request ({resp.status_code}); {hint}")
        # The answer is parsed and written again, so the agent only gets what the checks read. Media types compare
        # without case or parameters (clients read "Application/JSON" as JSON too).
        ctype = media_type(resp.headers.get("content-type", ""))
        if ctype == "text/event-stream":
            out_headers["content-type"] = "text/event-stream"
            return StreamingResponse(self._events(srv, team, p, resp, calls, methods), status_code=resp.status_code,
                                     headers=out_headers)
        try:
            body = await _read(resp, MAX_RESPONSE)
        except (httpx.HTTPError, ValueError) as e:
            for c in calls.values():
                self.finish(srv, p, c, "failed", reason="too_large" if isinstance(e, ValueError) else "stream_broken")
            return _error(502, str(e) if isinstance(e, ValueError) else f"MCP server '{srv.name}' stopped answering ({type(e).__name__})")
        if not body.strip():  # 202 for a notification, the end of a session
            for c in calls.values():
                self.finish(srv, p, c, "no_answer")
            out_headers.pop("content-type", None)
            return Response(status_code=resp.status_code, headers=out_headers)
        out: Any = None
        if ctype == "application/json":
            try:
                parsed = json.loads(body)
            except (ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, list):
                out = [a for m in parsed if (a := await self.answer(srv, team, p, m, calls, methods, len(body))) is not None] or None
            else:
                out = await self.answer(srv, team, p, parsed, calls, methods, len(body))
        if out is None:
            # Not JSON-RPC the gateway could read, so not something it can check: its own error instead of the body.
            for c in calls.values():
                self.finish(srv, p, c, "failed", reason="bad_answer")
            if resp.status_code < 300:
                return _error(502, f"MCP server '{srv.name}' answered with something that is neither JSON-RPC nor an event stream")
            return _error(resp.status_code, f"MCP server '{srv.name}' answered {resp.status_code}",
                          {k: v for k, v in out_headers.items() if k != "content-type"})
        for c in calls.values():
            self.finish(srv, p, c, "no_answer")
        out_headers["content-type"] = "application/json"
        return Response(json.dumps(out, separators=(",", ":")).encode(), status_code=resp.status_code, headers=out_headers)

    async def _events(self, srv, team, p: Principal, resp: httpx.Response, calls: dict, methods: dict):
        """An event stream from the server, as the client gets it: each event's JSON-RPC message passed through answer()."""
        done = False
        try:
            event: list[bytes] = []
            size = 0
            async for line in _lines(resp, MAX_RESPONSE):
                if line:
                    size += len(line)
                    if size > MAX_RESPONSE:
                        raise ValueError("an event from the MCP server is too large")
                    event.append(line)
                    continue
                if event and (sent := await self._event(srv, team, p, event, calls, methods, size)):
                    yield sent
                event, size = [], 0
            if event and (sent := await self._event(srv, team, p, event, calls, methods, size)):
                yield sent
            done = True
        except (httpx.HTTPError, ValueError) as e:
            log.warning("MCP server %s stream ended: %s", srv.name, e)
        finally:
            await resp.aclose()
            for c in list(calls.values()):
                self.finish(srv, p, c, "no_answer" if done else "failed", reason=None if done else "stream_broken")
            calls.clear()

    async def _event(self, srv, team, p: Principal, lines: list[bytes], calls: dict, methods: dict, size: int) -> bytes:
        """One event, written again from what was read of it: its event, id and retry fields, and its message through
        answer(). An event whose data isn't a JSON-RPC message is dropped (empty: nothing is sent)."""
        data: list[str] = []
        fields: list[str] = []
        try:
            text = [ln.decode() for ln in lines]
        except UnicodeDecodeError:
            return self._dropped(srv, p)
        for ln in text:
            name, _, value = ln.partition(":")
            value = value.removeprefix(" ")
            if name == "data":
                data.append(value)
            elif name in ("event", "id", "retry"):
                fields.append(f"{name}: {value}")
        if not data:  # a comment (a keep-alive) or an event ID on its own
            return ("\n".join(fields or [":"]) + "\n\n").encode()
        body = "\n".join(data)
        if body.strip():
            try:
                msg = json.loads(body)
            except (ValueError, RecursionError):
                return self._dropped(srv, p)
            if isinstance(msg, list):
                msg = [a for m in msg if (a := await self.answer(srv, team, p, m, calls, methods, size)) is not None] or None
            else:
                msg = await self.answer(srv, team, p, msg, calls, methods, size)
            if msg is None:
                return self._dropped(srv, p)
            body = json.dumps(msg, separators=(",", ":"))
        return ("\n".join([*fields, f"data: {body}"]) + "\n\n").encode()

    def _dropped(self, srv, p: Principal) -> bytes:
        log.warning("MCP server %s sent an event that isn't a JSON-RPC message; not sent on", srv.name)
        self.note(srv, p, {"unreadable_event": 1})
        return b""


async def _list_answer(resp: httpx.Response) -> Any:
    """The answer to the gateway's own tools/list in an event stream: the first message with its id."""
    data: list[str] = []

    def message() -> Any:
        msg = json.loads("\n".join(data))
        data.clear()
        return msg if isinstance(msg, dict) and msg.get("id") == LIST_ID and ("result" in msg or "error" in msg) else None

    async for line in _lines(resp, MAX_RESPONSE):
        text = line.decode()
        if text.startswith("data:"):
            data.append(text[5:].removeprefix(" "))
        elif not text and data and (msg := message()) is not None:
            return msg
    return message() if data else None


async def _lines(resp: httpx.Response, limit: int):
    """An event stream's lines, as bytes. Lines end at CRLF, LF or CR and nowhere else, and a byte order mark at the
    start isn't part of the first line (the event stream format's own rules: a client reads it the same way)."""
    buf = bytearray()
    start = True
    async for chunk in resp.aiter_bytes():
        seen = max(len(buf) - 1, 0)  # nothing before here ends a line
        buf += chunk
        if start:
            if len(buf) < len(BOM) and BOM.startswith(bytes(buf)):
                continue
            if buf.startswith(BOM):
                del buf[: len(BOM)]
            start = False
            seen = 0
        pos = 0
        while (m := EOL.search(buf, max(pos, seen))) is not None:
            if m.group() == b"\r" and m.end() == len(buf):
                break  # its LF may be in the next chunk
            yield bytes(buf[pos : m.start()])
            pos = m.end()
        del buf[:pos]
        if len(buf) > limit:
            raise ValueError("an event from the MCP server is too large")
    if buf.endswith(b"\r"):
        del buf[-1:]
    if buf:
        yield bytes(buf)


def _id_key(id_: Any) -> str:
    return json.dumps(id_)


# The names the gateway's checks read in a request, and where: in a message, and in its params. A key that differs from
# one of them only by case ("Method", "Name") is refused there: Python reads it as another key, and a server whose JSON
# reader matches names without case (Go's encoding/json) reads it as the same one.
MESSAGE_KEYS = frozenset({"jsonrpc", "id", "method", "params", "result", "error"})
PARAMS_KEYS = frozenset({"name", "arguments"})


class AmbiguousRequest(ValueError):
    """A request two JSON readers could read differently, so what was checked might not be what a server runs."""


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise AmbiguousRequest(f"the key {json.dumps(k)} is there twice in one object: a request that two readers could "
                                   "read differently isn't sent on")
        out[k] = v
    return out


def _no_constant(name: str) -> Any:
    raise AmbiguousRequest(f"{name} isn't JSON")


def _no_lookalikes(obj: Any, names: frozenset[str], where: str) -> None:
    if not isinstance(obj, dict):
        return
    for k in obj:
        if k not in names and k.casefold() in names:
            raise AmbiguousRequest(f'the key {json.dumps(k)} in {where} differs from "{k.casefold()}" only by case: a request '
                                   "that two readers could read differently isn't sent on")


def read_request(content: bytes) -> Any:
    """A client's JSON-RPC request (or batch), parsed. Refused (AmbiguousRequest) when a key is there twice in any
    object, since readers differ on which one counts, or when a message or its params has a key that is one of the
    names the checks read, in another case. Tool arguments may use any names: the gateway reads none of them by name."""
    parsed = json.loads(content, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    for m in parsed if isinstance(parsed, list) else [parsed]:
        _no_lookalikes(m, MESSAGE_KEYS, "the message")
        if isinstance(m, dict):
            _no_lookalikes(m.get("params"), PARAMS_KEYS, "params")
    return parsed


async def _read(resp: httpx.Response, limit: int) -> bytes:
    chunks, size = [], 0
    try:
        async for chunk in resp.aiter_bytes():
            size += len(chunk)
            if size > limit:
                raise ValueError(f"the MCP server's answer is over {limit // (1024 * 1024)} MB")
            chunks.append(chunk)
    finally:
        await resp.aclose()
    return b"".join(chunks)


# ---------------------------------------------------------------------- routes


def server_view(srv, tools: int | None = None) -> dict:
    return {"name": srv.name, "description": srv.description, "url": srv.url, "auth": srv.auth.type,
            "forward_header": srv.auth.forward_header if srv.auth.type == "forward" else None, "pinning": srv.pinning,
            "new_tools": srv.new_tools, "untrusted_content": srv.untrusted_content, "path": f"/mcp/{srv.name}",
            **({"tools": tools} if tools is not None else {})}


def build_mcp_router(gateway) -> APIRouter:
    router = APIRouter()

    def mcp() -> McpGateway:
        return gateway.mcp

    @router.api_route("/mcp/{name}", methods=["GET", "POST", "DELETE"], include_in_schema=False)
    async def proxy(name: str, request: Request):
        return await mcp().handle(request, name)

    @router.get("/v1/mcp/servers")
    async def my_servers(request: Request):
        """The MCP servers the caller's team may use, with where to connect."""
        try:
            p = await gateway.authn.authenticate_console(request)
        except AuthError as e:
            raise HTTPException(e.status, e.message)
        team = gateway.cfg.team(p.team)
        return {"servers": [server_view(s) for s in gateway.cfg.mcp.servers if s.enabled and team.mcp.allows_server(s.name)]}

    async def staff(request: Request) -> Principal:
        try:
            p = await gateway.authn.authenticate_console(request)
        except AuthError as e:
            raise HTTPException(e.status, e.message)
        if p.role not in ("admin", "team_lead"):
            raise HTTPException(403, "admins and team leads only")
        return p

    @router.get("/v1/admin/mcp")
    async def overview(request: Request, days: int = Query(7, ge=1, le=90)):
        """Registered servers, their tools as pinned, and tool calls over the last ``days`` (a team lead's own team only)."""
        p = await staff(request)
        team = None if p.role == "admin" else p.team
        pins = await gateway.store.mcp_pins()
        per: dict[str, int] = {}
        for r in pins:
            per[r["server"]] = per.get(r["server"], 0) + 1
        since = datetime.now(UTC) - timedelta(days=days)
        return {"servers": [{**server_view(s, per.get(s.name, 0)), "enabled": s.enabled} for s in gateway.cfg.mcp.servers],
                "tools": [{"server": r["server"], "name": r["name"], "status": pin_status(r), "hash": r["hash"],
                           "first_seen": r["first_seen"], "changed_at": r["changed_at"], "approved_by": r["approved_by"],
                           "approved_at": r["approved_at"], "findings": sorted(description_findings(r["definition"] or {}))}
                          for r in pins],
                "counts": await gateway.store.mcp_call_counts(since, team), "days": days, "can_approve": p.role == "admin"}

    @router.get("/v1/admin/mcp/tools/{server}/{tool}")
    async def tool_detail(server: str, tool: str, request: Request):
        """A tool's definition now and as approved, so an admin can see what changed."""
        await staff(request)
        row = next((r for r in await gateway.store.mcp_pins(server) if r["name"] == tool), None)
        if row is None:
            raise HTTPException(404, "no such tool")
        return {**row, "status": pin_status(row), "findings": sorted(description_findings(row["definition"] or {}))}

    @router.post("/v1/admin/mcp/tools/{server}/{tool}/approve")
    async def approve(server: str, tool: str, request: Request):
        p = await staff(request)
        if p.role != "admin":
            raise HTTPException(403, "only admins can approve a tool")
        body = await request.json()
        h = body.get("hash") if isinstance(body, dict) else None
        if not isinstance(h, str) or not await gateway.store.mcp_approve(server, tool, h, p.user_id):
            raise HTTPException(409, "the tool's definition changed since you looked; review it again")
        mcp().pins.forget(server)
        return {"ok": True}

    @router.get("/v1/admin/mcp/calls")
    async def calls(request: Request, server: str | None = None, limit: int = Query(100, ge=1, le=1000)):
        p = await staff(request)
        rows = await gateway.store.mcp_calls(limit, server=server, team=None if p.role == "admin" else p.team)
        return {"calls": rows}

    @router.get("/v1/admin/agent-tools")
    async def agent_tools(request: Request):
        """What agents offer the model, per team (agenttools.py): MCP servers, tools and skills, when each was last seen
        and whether the team's policy leaves it out, with each team's policy. Only for teams whose agent_tools isn't off;
        a team lead sees their own team."""
        p = await staff(request)
        teams = [t for t in gateway.cfg.teams] if p.role == "admin" else [gateway.cfg.team(p.team)]
        out = []
        for team in sorted(teams, key=lambda t: t.name):
            name = team.name  # someone in a team that isn't listed uses the default team's settings, and is counted there
            seen = await gateway.state.hgetall_json(f"agenttools:seen:{name}") if team.agent_tools.mode != "off" else {}
            items = sorted((v for v in seen.values() if isinstance(v, dict)), key=lambda v: (v.get("kind", ""), str(v.get("name", "")).lower()))
            out.append({"team": name, "policy": team.agent_tools.model_dump(), "seen": items})
        return {"teams": out, "gateway_servers": [s.name for s in gateway.cfg.mcp.servers if s.enabled]}

    return router
