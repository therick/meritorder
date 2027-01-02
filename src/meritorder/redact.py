"""Secret scanning of what goes to a provider: redact or block, per team (decision 79, docs/guides/security.md#secrets).

Request screening (screening.py) records keys it sees. This acts on them (``teams[].screening.secrets``):

* ``redact``: every secret in the request (the system prompt, every message's text, tool results and tool-call
  arguments, the whole history each turn) is replaced with a marker, ``[REDACTED:<kind>:<8 hex>]``, before the request
  is routed or sent. The marker is the same for the same secret on every turn and every gateway (the hex is the start of
  its SHA-256), so the conversation's bytes stay the same turn to turn and the prompt cache keeps hitting; the model can
  still tell two keys apart. Only the secret is replaced: a database URL keeps its scheme, user and host.
* ``block``: a request whose new messages (after the model's last turn) carry a secret is refused with a 400 saying what
  kind it was and where; one already in the history is redacted, as above.
* ``off``: neither (screening may still record them).

What's found: provider-prefixed keys (screening.SECRETS), whole private key blocks, credentials in database and queue
URLs, JWTs, Azure storage keys and SAS signatures, SendGrid keys, and a value assigned to a name like ``password`` or
``api_key`` that looks random (at least 12 characters, 3 bits of entropy each, not a placeholder). Never recorded: the
secret itself; only its kind, how many, and whether it was in a prompt, a tool result or a tool call.

Left alone: thinking blocks (their signature covers their text), images, documents sent as base64, a file id or a URL
(a document sent as text is redacted), encrypted reasoning, ids, names and other fields that aren't text a person or a
tool wrote. Inside a tool call's input every string is the model's or the user's text, whatever its key is called (a
``url`` argument holding a database URL), so all of it is redacted.
"""

from __future__ import annotations

import base64
import hashlib
import math
import re
from collections import Counter
from typing import Any

from .screening import B64, SECRETS, decoded

URL_SAFE = str.maketrans("-_", "+/")
MAX_STRING = 4_000_000  # a string longer than this isn't scanned (an inlined file of that size is data, not a prompt)

PRIVATE_KEY = re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----[\s\S]{0,20000}?(?:-----END (?:[A-Z]+ )*PRIVATE KEY-----|\Z)")  # all of it
# (kind, pattern, group): the group to replace, 0 for the whole match.
PATTERNS: list[tuple[str, re.Pattern, int]] = [
    ("private_key", PRIVATE_KEY, 0),
    *[(kind, rx, 0) for kind, rx in SECRETS if kind != "private_key"],
    ("db_url", re.compile(r"\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|rediss?|amqps?|mssql|sqlserver)://[^\s:/@]{1,128}:([^\s@/]{3,256})@"), 1),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), 0),
    ("azure_storage", re.compile(r"\bAccountKey=([A-Za-z0-9+/]{60,}={0,2})"), 1),
    ("azure_sas", re.compile(r"[?&]sig=([A-Za-z0-9%+/]{30,}(?:%3D|=)*)"), 1),
    ("sendgrid", re.compile(r"\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"), 0),
]
ASSIGNED = re.compile(r"(?i)(?<![a-z0-9])(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key|auth[_-]?token|access[_-]?token|"
                      r"client[_-]?secret|secret[_-]?key|private[_-]?key)(?![a-z0-9])[\"']?\s*[:=]\s*[\"']?([^\s\"',;`]{12,256})")
PLACEHOLDER = re.compile(r"(?i)x{4,}|\*{3,}|<[^>]*>|\$\{|\{\{|example|changeme|your[_-]|placeholder|redacted|dummy|"
                         r"^(?:true|false|null|none)$|^[a-z_]+$|^\.\.\.|os\.environ|getenv|process\.env|\(")
BASIC_AUTH = re.compile(r"(?i)\bbasic\s+([A-Za-z0-9+/_-]{8,4096}={0,2})")
MARKER = re.compile(r"\[REDACTED:[a-z_]+:[0-9a-f]{8}\]")
SKIP_BLOCKS = {"thinking", "redacted_thinking", "image", "input_image", "input_file", "reasoning"}
OPAQUE_SOURCES = {"base64", "file", "url"}  # a document's source that isn't text in the request: data, or a reference
# A tool call's input, by the block's type (Anthropic's tool_use; Chat Completions' and the Responses API's arguments are
# JSON in a string, which is scanned as text) or by the key that holds it (Gemini's functionCall.args).
TOOL_CALL_BLOCKS = {"tool_use", "server_tool_use", "mcp_tool_use", "function_call", "custom_tool_call"}
TOOL_INPUT_KEYS = {"input", "arguments", "args"}
SKIP_KEYS = {"type", "role", "id", "tool_use_id", "tool_call_id", "call_id", "name", "model", "signature", "data", "media_type",
             "encrypted_content", "cache_control", "url", "image_url", "file_id", "status", "index"}


def _real_assignment(text: str) -> bool:
    m = ASSIGNED.search(text)
    return bool(m) and not PLACEHOLDER.search(m.group(1)) and entropy(m.group(1)) >= 3.0


def entropy(s: str) -> float:
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values()) if n else 0.0


def marker(kind: str, secret: str) -> str:
    return f"[REDACTED:{kind}:{hashlib.sha256(secret.encode('utf-8', 'surrogatepass')).hexdigest()[:8]}]"


CACHED = 256  # strings at least this long are remembered by their digest: an agent sends the same history every turn
CACHE_ITEMS = 50_000
_seen: dict[bytes, tuple[str | None, tuple]] = {}  # digest -> (the redacted text, or None when unchanged; what was found)


def redact_text(text: str, found: Counter | None = None) -> str:
    """The text with each secret replaced by its marker; ``found`` counts each kind. A long text already seen comes from a
    cache keyed by its digest (no text is kept for one that had nothing to redact)."""
    if not text or len(text) > MAX_STRING:
        return text
    if len(text) < CACHED:
        return _redact(text, found)
    key = hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).digest()
    hit = _seen.get(key)
    if hit is None:
        here: Counter = Counter()
        out = _redact(text, here)
        if len(_seen) >= CACHE_ITEMS:
            _seen.clear()
        hit = _seen[key] = (None if out is text else out, tuple(here.items()))
    if found is not None:
        found.update(dict(hit[1]))
    return text if hit[0] is None else hit[0]


# What each kind of secret has to contain, found with a plain substring search before its pattern runs: most text
# has none of them, and a substring search is far cheaper than a regular expression.
TRIGGERS = {"private_key": ("-----BEGIN",), "anthropic": ("sk-ant-",), "openai": ("sk-",), "github": ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"),
            "aws": ("AKIA", "ASIA"), "google": ("AIza",), "slack": ("xox",), "gitlab": ("glpat-",), "stripe": ("_live_",), "huggingface": ("hf_",),
            "npm": ("npm_",), "merit_order": ("mo-",), "db_url": ("://",), "jwt": ("eyJ",), "azure_storage": ("AccountKey=",),
            "azure_sas": ("sig=",), "sendgrid": ("SG.",)}
ASSIGNED_TRIGGERS = ("pass", "pwd", "secret", "key", "token")


def _has_secret(text: str) -> bool:
    return any(any(t in text for t in TRIGGERS[kind]) and rx.search(text) for kind, rx, _ in PATTERNS)


def _redact(text: str, found: Counter | None) -> str:
    for kind, rx, group in PATTERNS:
        if not any(t in text for t in TRIGGERS.get(kind, ("",))) or rx.search(text) is None:
            continue

        def swap(m: re.Match, kind=kind, group=group) -> str:
            if MARKER.search(m.group(group)):
                return m.group(0)  # already a marker (the model repeated one): left as it is, so a second pass changes nothing
            if found is not None:
                found[kind] += 1
            if not group:
                return marker(kind, m.group(0))
            s, e = m.span(group)
            return m.group(0)[: s - m.start()] + marker(kind, m.group(group)) + m.group(0)[e - m.start():]

        text = rx.sub(swap, text)
    if len(text) >= 24 and B64.search(text):
        # A secret base64-encoded (a Kubernetes Secret's data): the whole run becomes the marker.

        def encoded(m: re.Match) -> str:
            inner = decoded(m.group(0))
            if inner and _has_secret(inner[0]) or inner and ASSIGNED.search(inner[0]) and _real_assignment(inner[0]):
                if found is not None:
                    found["encoded_secret"] += 1
                return marker("encoded_secret", m.group(0))
            return m.group(0)

        text = B64.sub(encoded, text)
    low = text.lower()
    if "basic" in low:  # a basic-auth header: user:password, base64-encoded

        def basic(m: re.Match) -> str:
            try:
                inner = base64.b64decode(m.group(1).translate(URL_SAFE) + "==").decode()
            except ValueError:
                return m.group(0)
            if not re.fullmatch(r"[^\s:]*:[^\s]+", inner):
                return m.group(0)
            if found is not None:
                found["basic_auth"] += 1
            return m.group(0)[: m.start(1) - m.start()] + marker("basic_auth", m.group(1))

        text = BASIC_AUTH.sub(basic, text)
    if any(t in low for t in ASSIGNED_TRIGGERS) and ASSIGNED.search(text):

        def assigned(m: re.Match) -> str:
            value = m.group(1)
            if MARKER.search(value) or PLACEHOLDER.search(value) or entropy(value) < 3.0:
                return m.group(0)
            if found is not None:
                found["assigned_secret"] += 1
            s, e = m.span(1)
            return m.group(0)[: s - m.start()] + marker("assigned_secret", value) + m.group(0)[e - m.start():]

        text = ASSIGNED.sub(assigned, text)
    return text


def _walk(value: Any, found: Counter, free: bool = False) -> Any:
    """A copy of a JSON value with its text redacted; the same object when nothing in it changed. ``free``: inside a tool
    call's input, where no key or block type is the API's own, so nothing is skipped."""
    if isinstance(value, str):
        return redact_text(value, found)
    if isinstance(value, list):
        out = [_walk(v, found, free) for v in value]
        return value if all(a is b for a, b in zip(out, value)) else out
    if isinstance(value, dict):
        kind = None if free else value.get("type")
        if kind in SKIP_BLOCKS:
            return value
        tool_call = kind in TOOL_CALL_BLOCKS or (not free and "functionCall" in value)
        changed = False
        out = {}
        for k, v in value.items():
            if free or (tool_call and k in TOOL_INPUT_KEYS and isinstance(v, (dict, list))):
                nv = _walk(v, found, True)
            elif kind == "document" and k == "source":
                nv = _document_source(v, found)
            elif k == "functionCall" and isinstance(v, dict) and isinstance(v.get("args"), (dict, list)):
                args = _walk(v["args"], found, True)
                nv = v if args is v["args"] else {**v, "args": args}
            else:
                nv = v if k in SKIP_KEYS else _walk(v, found)
            changed = changed or nv is not v
            out[k] = nv
        return out if changed else value
    return value


def _document_source(source: Any, found: Counter) -> Any:
    """A document's source: base64 data, a file id and a URL are left as they are; text (Anthropic's ``text`` source, whose
    text is in ``data``, and a ``content`` source's blocks) is redacted like any other text."""
    if not isinstance(source, dict) or source.get("type") in OPAQUE_SOURCES:
        return source
    out = _walk(source, found)  # a content source's blocks (``data`` is skipped there, as a base64 image's)
    data = source.get("data")
    if source.get("type") == "text" and isinstance(data, str):
        red = redact_text(data, found)
        if red is not data:
            out = {**out, "data": red}
    return out


def last_turn(msgs: list) -> int:
    """Where a request's new messages start: after the model's last turn (all of them when it has none)."""
    for i in range(len(msgs) - 1, -1, -1):
        if isinstance(msgs[i], dict) and msgs[i].get("role") == "assistant":
            return i + 1
    return 0


def where(m: dict) -> str:
    """prompt, tool_result or tool_call: where in a message a secret was (the first of them, in that order)."""
    if m.get("role") == "tool":
        return "tool_result"
    if m.get("role") == "assistant":
        return "tool_call"
    content = m.get("content")
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return "tool_result"
    return "prompt"


def redact_body(body: dict) -> tuple[dict, Counter, dict[str, Counter]]:
    """The request with its secrets redacted (the same dict when there were none), every kind found and how often, and
    what the new messages (after the model's last turn) held, by where they were."""
    found: Counter = Counter()
    new: dict[str, Counter] = {}
    out = body
    system = body.get("system")
    if system:
        s = _walk(system, found)
        if s is not system:
            out = {**out, "system": s}
    inp = body.get("input")
    if isinstance(inp, (str, list)):  # an embeddings request's text: all of it new
        here: Counter = Counter()
        i2 = _walk(inp, here)
        if here:
            new.setdefault("prompt", Counter()).update(here)
            found.update(here)
            out = {**out, "input": i2}
    msgs = body.get("messages")
    if isinstance(msgs, list):
        start = last_turn(msgs)
        red = []
        for i, m in enumerate(msgs):
            here: Counter = Counter()
            nm = _walk(m, here)
            if here and i >= start and isinstance(m, dict):
                new.setdefault(where(m), Counter()).update(here)
            found.update(here)
            red.append(nm)
        if any(a is not b for a, b in zip(red, msgs)):
            out = {**out, "messages": red}
    return out, found, new
