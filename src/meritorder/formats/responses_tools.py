"""The Responses API's tools beyond plain functions, on backends that only take function tools (decision 57).

Followed: OpenAI's Responses API reference (custom tools, namespaces, tool search, local shell, hosted tools; read 15
November 2026) and Codex CLI's source (``codex-rs``, ``main`` of 15 November 2026: ``tools/src/tool_spec.rs``,
``protocol/src/models.rs``, ``core/src/tools/spec_plan.rs``). What Codex sends to a custom provider such as the gateway:

- function tools (``exec_command``, ``write_stdin``, ``view_image``, ``request_user_input``, MCP tools), some in
  ``namespace`` tools (``collaboration``, MCP servers); the model's calls name the namespace;
- ``custom`` (freeform) tools with a ``format`` (a Lark grammar, or plain text): ``apply_patch``, and Code Mode's ``exec``.
  Codex sends ``apply_patch`` only for models its catalog knows (the GPT models), never for ``auto``;
- ``tool_search`` (``execution: "client"``: Codex runs the search and answers with the tools it found);
- ``web_search``, ``external_web_access: false`` by default (OpenAI's cached index only). ``image_generation`` only with
  OpenAI's own sign-in, so never to the gateway;
- for a model in "Responses lite" mode (GPT-5.6 and GPT-6 in Codex's catalog), the tools as ``additional_tools`` items
  at the start of ``input`` instead of in ``tools``, and more of them later in the conversation.

``local_shell`` (the older built-in shell tool) is no longer sent, but its call items can still be in a conversation's
history, so it's translated too.

Every tool the model can call becomes a function tool, and its calls go back as the item the client asked for: a custom
tool takes one string argument, ``input``, with the format in its description; a namespaced tool is named
``namespace__name``. Hosted tools (web search, image generation, file search, ...) run at OpenAI: a backend that speaks
the Responses API gets them as they were, Claude gets live web search as its own server tool, and every other backend
goes without them, said in ``x-meritorder-dropped-tools``. What the reply converters need to map calls back travels in
the Chat Completions body under ``TOOLS_KEY``, which no backend is sent.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .translate import tool_media

TOOLS_KEY = "_meritorder_responses_tools"  # in a Chat Completions body made from a Responses request; never sent upstream
INTERNAL_PREFIX = "_meritorder_"  # every key the gateway puts in a request body for itself (TOOLS_KEY, PROVIDER_CHAIN)
DEFAULT_NAMESPACE = "functions"  # Codex's namespace for top-level tools: its calls are named as they are
INPUT = "input"  # a custom tool's one argument
LOCAL_SHELL = "local_shell"
TOOL_SEARCH = "tool_search"
ANTHROPIC_WEB_SEARCH = "web_search_20250305"  # the basic version: every Claude model has it, and Vertex AI has only it
WEB_SEARCH_TYPES = ("web_search", "web_search_preview", "web_search_2025_08_26", "web_search_preview_2025_03_11")

_INPUT_SCHEMA = {"type": "object", "properties": {INPUT: {"type": "string", "description": "The tool's input, as raw text."}},
                 "required": [INPUT], "additionalProperties": False}
_LOCAL_SHELL_SCHEMA = {
    "type": "object",
    "properties": {
        "command": {"type": "array", "items": {"type": "string"}, "description": "The program and its arguments, e.g. [\"bash\", \"-lc\", \"ls\"]."},
        "timeout_ms": {"type": "integer", "description": "How long the command may run, in milliseconds."},
        "working_directory": {"type": "string", "description": "The directory to run it in."},
        "env": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Environment variables to set."},
        "user": {"type": "string", "description": "The user to run it as."},
    },
    "required": ["command"],
    "additionalProperties": False,
}
_LOCAL_SHELL_DESCRIPTION = "Runs a command on the user's machine and returns its output."


def without_internal(body: Any) -> Any:
    """A client's request body without the keys only the gateway may set (``_meritorder_*``): a client that sent one would
    otherwise be taken at its word (a provider-side ``previous_response_id``, a tool registry). Every entry point that
    reads a client's body calls this before anything else reads it."""
    if isinstance(body, dict) and any(isinstance(k, str) and k.startswith(INTERNAL_PREFIX) for k in body):
        return {k: v for k, v in body.items() if not (isinstance(k, str) and k.startswith(INTERNAL_PREFIX))}
    return body


def dumps(value: Any) -> str:
    """JSON the same way every time, so a conversation's history converts to the same bytes on every turn."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def chat_name(namespace: str | None, name: str) -> str:
    """The function name a tool goes by on a backend without namespaces: its own in Codex's default namespace, else
    ``namespace__name`` (or the two joined, for a namespace that ends in ``_`` like ``mcp__github__``), with characters
    no provider takes replaced and the result kept to 64 characters (OpenAI's limit)."""
    if not namespace or namespace == DEFAULT_NAMESPACE:
        return name
    if namespace.endswith(("_", "-")):
        full = namespace + name
    else:
        full = f"{namespace}__{name}"
    clean = re.sub(r"[^A-Za-z0-9_-]", "_", full) or "tool"
    if len(clean) > 64:
        clean = clean[:55] + "_" + hashlib.sha256(full.encode()).hexdigest()[:8]
    return clean


def custom_description(spec: dict) -> str:
    """A custom tool's description with what the model needs to call it as a function: the raw text in ``input``,
    and the grammar the text must match."""
    own = (spec.get("description") or "").strip()
    how = ("Call this tool with one argument, `input`: the tool's raw input as a single string. The text in it is the "
           "tool's own format, not JSON.")
    fmt = spec.get("format") if isinstance(spec.get("format"), dict) else {}
    if fmt.get("type") == "grammar" and fmt.get("definition"):
        syntax = f" ({fmt['syntax']})" if fmt.get("syntax") else ""
        how += f" It must match this grammar{syntax}:\n\n{fmt['definition'].strip()}"
    return f"{own}\n\n{how}" if own else how


def _prefixed(description: str | None, ns_description: str | None) -> str | None:
    if not ns_description:
        return description
    return f"{ns_description.strip()}\n\n{description}" if description else ns_description.strip()


class ToolSet:
    """The tools of one Responses request, gathered from ``tools``, ``additional_tools`` items and tool search results,
    as Chat Completions function tools plus what maps their calls back."""

    def __init__(self) -> None:
        self.chat: dict[str, dict] = {}  # chat name -> Chat Completions tool; insertion order is the request's
        self.entries: dict[str, dict] = {}  # chat name -> {"kind", "name", "namespace"} for a tool that isn't a plain function
        self.native: list[dict] = []  # the Responses tools as sent, for a backend that speaks the Responses API
        self.hosted: list[dict] = []  # tools that run at OpenAI (web search, ...)

    def add(self, spec: Any, native: bool = True) -> None:
        if not isinstance(spec, dict):
            return
        if native:
            key = (spec.get("type"), spec.get("name"))
            for i, old in enumerate(self.native):
                if (old.get("type"), old.get("name")) == key:
                    self.native[i] = spec  # a later definition replaces an earlier one (Codex's incremental tools)
                    break
            else:
                self.native.append(spec)
        t = spec.get("type") or "function"
        if t == "namespace":
            for inner in spec.get("tools") or []:
                self._callable(inner, spec.get("name"), spec.get("description"))
        elif t in ("function", "custom", LOCAL_SHELL) or (t == TOOL_SEARCH and spec.get("execution") == "client"):
            self._callable(spec, None, None)
        else:
            key = (t, spec.get("name"))
            self.hosted = [h for h in self.hosted if (h.get("type"), h.get("name")) != key] + [spec]

    def _callable(self, spec: Any, namespace: str | None, ns_description: str | None) -> None:
        if not isinstance(spec, dict):
            return
        t = spec.get("type") or "function"
        if t == LOCAL_SHELL:
            name, fn = LOCAL_SHELL, {"name": LOCAL_SHELL, "description": _LOCAL_SHELL_DESCRIPTION, "parameters": _LOCAL_SHELL_SCHEMA}
        elif t == TOOL_SEARCH:
            name = TOOL_SEARCH
            fn = {"name": name, "description": spec.get("description"),
                  "parameters": spec.get("parameters") or {"type": "object", "properties": {}}}
        elif t == "custom":
            name = spec.get("name") or ""
            fn = {"name": chat_name(namespace, name), "description": _prefixed(custom_description(spec), ns_description),
                  "parameters": _INPUT_SCHEMA}
        elif t == "function":
            name = spec.get("name") or ""
            fn = {"name": chat_name(namespace, name), "description": _prefixed(spec.get("description"), ns_description),
                  "parameters": spec.get("parameters"), "strict": spec.get("strict")}
        else:
            return
        fn = {k: v for k, v in fn.items() if v is not None}
        cn = fn["name"]
        self.chat[cn] = {"type": "function", "function": fn}
        kind = "function" if t == "function" else t
        if kind != "function" or (namespace and namespace != DEFAULT_NAMESPACE):
            self.entries[cn] = {"kind": kind, "name": name, "namespace": namespace}
        else:
            self.entries.pop(cn, None)

    def tools(self) -> list[dict]:
        return list(self.chat.values())

    def registry(self) -> dict | None:
        """What travels under TOOLS_KEY: None when every tool is a plain function and none is hosted (nothing to map)."""
        if not self.entries and not self.hosted:
            return None
        return {"entries": self.entries, "native": self.native, "hosted": self.hosted}


def entry_for(registry: dict | None, name: str) -> dict | None:
    return ((registry or {}).get("entries") or {}).get(name)


# ---------------------------------------------------------------- history items, as Chat Completions tool calls


def history_call(item: dict) -> dict | None:
    """A call item from a conversation's history as a Chat Completions tool call; None for one that isn't a call."""
    t = item.get("type")
    call_id = item.get("call_id") or item.get("id") or ""
    if t == "function_call":
        name, args = chat_name(item.get("namespace"), item.get("name") or ""), item.get("arguments") or "{}"
    elif t == "custom_tool_call":
        name, args = chat_name(item.get("namespace"), item.get("name") or ""), dumps({INPUT: item.get("input") or ""})
    elif t == "local_shell_call":
        action = item.get("action") or {}
        name, args = LOCAL_SHELL, dumps({k: v for k, v in action.items() if k != "type"})
    elif t == "tool_search_call":
        a = item.get("arguments")
        name, args = TOOL_SEARCH, a if isinstance(a, str) else dumps(a if a is not None else {})
    else:
        return None
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}


def tool_output(output: Any, call_id: str) -> tuple[Any, dict | None]:
    """A tool's output as a Chat Completions tool message's content, and a user message holding its images, if any.

    Chat Completions tool messages take text only, and Claude wants its tool results before anything else in a turn,
    so images (Codex's ``view_image``) follow the run of tool results as a user message of their own."""
    if isinstance(output, str):
        return output, None
    if not isinstance(output, list):
        return json.dumps(output), None
    texts, media = [], []
    for p in output:
        if not isinstance(p, dict):
            continue
        t = p.get("type")
        if t in ("input_text", "output_text", "text"):
            texts.append(p.get("text") or "")
        elif t == "input_image":
            url = p.get("image_url") or (p.get("file_id") and f"file:{p['file_id']}")
            if url:
                part: dict = {"type": "image_url", "image_url": {"url": url}}
                if p.get("detail") in ("low", "high", "auto"):
                    part["image_url"]["detail"] = p["detail"]
                media.append(part)
        elif t == "input_file" and (file := input_file_part(p)):
            media.append(file)
    return tool_media("\n".join(texts), call_id, media)


def input_file_part(p: dict) -> dict | None:
    """A Responses ``input_file`` as a Chat Completions file part. Chat Completions has no file URL, so ``file_url`` goes
    as ``file_data`` (OpenRouter fetches it; Claude backends get it as a URL document)."""
    f: dict[str, Any] = {k: p[k] for k in ("filename", "file_data", "file_id") if p.get(k)}
    if p.get("file_url") and "file_data" not in f:
        f["file_data"] = p["file_url"]
    return {"type": "file", "file": f} if f.get("file_data") or f.get("file_id") else None


# ---------------------------------------------------------------- replies: a Chat Completions tool call as the client's item


def custom_input(arguments: str) -> str:
    """A custom tool's raw input from the function arguments the model wrote. A model that wrote the raw text itself
    (no JSON) gets it as it is."""
    try:
        value = json.loads(arguments)
    except (json.JSONDecodeError, TypeError):
        return arguments or ""
    if isinstance(value, dict):
        if isinstance(value.get(INPUT), str):
            return value[INPUT]
        strings = [v for v in value.values() if isinstance(v, str)]
        if len(value) == 1 and strings:
            return strings[0]
    return value if isinstance(value, str) else arguments


def _loads(arguments: str) -> Any:
    try:
        return json.loads(arguments) if arguments else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def local_shell_action(arguments: str) -> dict:
    args = _loads(arguments)
    args = args if isinstance(args, dict) else {}
    command = args.get("command")
    if isinstance(command, str):
        command = [command]
    return {"type": "exec", "command": command if isinstance(command, list) else [],
            **{k: args.get(k) for k in ("timeout_ms", "working_directory", "env", "user")}}


def output_item(entry: dict | None, item_id: str, call_id: str, name: str, arguments: str, status: str = "completed") -> dict:
    """The Responses output item for one call the model made through a function tool."""
    kind = (entry or {}).get("kind") or "function"
    ns = (entry or {}).get("namespace")
    if kind == "custom":
        item = {"type": "custom_tool_call", "id": item_id, "call_id": call_id, "name": entry["name"], "input": custom_input(arguments),
                "status": status}
    elif kind == LOCAL_SHELL:
        item = {"type": "local_shell_call", "id": item_id, "call_id": call_id, "action": local_shell_action(arguments), "status": status}
    elif kind == TOOL_SEARCH:
        item = {"type": "tool_search_call", "id": item_id, "call_id": call_id, "execution": "client", "arguments": _loads(arguments),
                "status": status}
    else:
        item = {"type": "function_call", "id": item_id, "call_id": call_id, "name": (entry or {}).get("name") or name,
                "arguments": arguments or "{}", "status": status}
    if ns and ns != DEFAULT_NAMESPACE and kind in ("custom", "function"):
        item["namespace"] = ns
    return item


ITEM_PREFIX = {"custom": "ctc", LOCAL_SHELL: "lsh", TOOL_SEARCH: "tsc", "function": "fc"}


class InputStream:
    """Decodes ``{"input": "..."}`` as it streams in, so a custom tool's input streams as text. Arguments of any
    other shape aren't streamed: the whole input comes with the call's last event instead."""

    _HEAD = re.compile(r'\s*\{\s*"input"\s*:\s*"')

    def __init__(self) -> None:
        self.raw = ""
        self.pos: int | None = None  # where the string's undecoded rest starts in raw, once the head is read
        self.state = "head"  # head -> text -> end, or off
        self.sent = ""

    def feed(self, chunk: str) -> str:
        self.raw += chunk
        if self.state == "head":
            m = self._HEAD.match(self.raw)
            if m:
                self.state, self.pos = "text", m.end()
            elif not _could_start(self.raw):
                self.state = "off"
        if self.state != "text":
            return ""
        out, i, raw = [], self.pos or 0, self.raw
        while i < len(raw):
            c = raw[i]
            if c == '"':
                self.state = "end"
                i += 1
                break
            if c != "\\":
                out.append(c)
                i += 1
                continue
            if i + 1 >= len(raw):
                break  # the escape continues in the next chunk
            if raw[i + 1] != "u":
                out.append(json.loads(f'"{raw[i:i + 2]}"'))
                i += 2
                continue
            if i + 6 > len(raw):
                break
            code = int(raw[i + 2:i + 6], 16)
            if 0xD800 <= code < 0xDC00:  # a surrogate pair: decode both halves at once
                if i + 12 > len(raw):
                    break
                out.append(json.loads(f'"{raw[i:i + 12]}"'))
                i += 12
            else:
                out.append(chr(code))
                i += 6
        self.pos = i
        text = "".join(out)
        self.sent += text
        return text


def _could_start(raw: str) -> bool:
    """Whether raw could still become the head ``{"input": "``."""
    s = re.sub(r"\s+", "", raw)
    return '{"input":"'.startswith(s) or s.startswith('{"input":"')


# ---------------------------------------------------------------- hosted tools, per backend


def _bedrock(base_url: str) -> bool:
    return "bedrock" in (base_url or "")


def anthropic_web_search(spec: dict) -> dict:
    """OpenAI's web search as Claude's: the domains it may use and the user's location carry over."""
    tool: dict[str, Any] = {"type": ANTHROPIC_WEB_SEARCH, "name": "web_search"}
    domains = (spec.get("filters") or {}).get("allowed_domains")
    if domains:
        tool["allowed_domains"] = list(domains)
    loc = spec.get("user_location") or {}
    where = {k: loc[k] for k in ("city", "region", "country", "timezone") if loc.get(k)}
    if where:
        tool["user_location"] = {"type": "approximate", **where}
    return tool


# Hosted tools OpenAI runs at no charge of their own (their tokens are in the reply's usage): a remote MCP server's tools,
# and its own tool search. Every other hosted tool is taken to be charged per call: a new one isn't sent until a route
# says what it costs (docs/09-decisions.md, "What a provider bills on top of tokens").
FREE_HOSTED = {"mcp", "tool_search"}
UNPRICED = "OpenAI charges for it on top of tokens, and this route has no price for it (price.hosted_tool_per_1k)"
# The most hosted-tool calls one reply may make where they're charged (sent as the Responses API's ``max_tool_calls``), so
# the per-request cost limit has a worst case to count.
HOSTED_CALLS_CAP = 50
HOSTED_CALLS_KEY = "hosted_tool_calls"  # in a converted reply's usage: {tool: calls}
# In a converted reply's message (or a chunk's delta): the hosted-tool call items as the provider wrote them, so a
# Responses client gets the web_search_call (and so on) it was charged for (formats/responses.py puts them back).
HOSTED_ITEMS_KEY = "hosted_items"
CLIENT_MAX_CALLS = "client_max_tool_calls"  # in TOOLS_KEY: the request's own max_tool_calls
CONTEXT_CONTAINERS = "context_containers"  # in TOOLS_KEY: the containers earlier code_interpreter_call items ran in
_CLIENT_CALLS = ("function_call", "custom_tool_call", "local_shell_call", "tool_search_call", "mcp_call", "mcp_approval_request")


def hosted_kind(tool_type: str) -> str:
    """A hosted tool's name in ``price.hosted_tool_per_1k``: its type, with OpenAI's dated and preview variants as one
    (web_search_preview_2025_03_11 is web_search; computer_use_preview and computer are computer_use)."""
    t = str(tool_type or "")
    if t.startswith("web_search"):
        return "web_search"
    if t.startswith("computer"):
        return "computer_use"
    return t


# OpenAI bills a code interpreter by the container, per 20-minute session, at a price set by its memory (``memory_limit``:
# 1g, the default, 4g, 16g or 64g), not by the call. Its price in ``price.hosted_tool_per_1k`` is per 1,000 containers:
# ``code_interpreter`` for 1 GB, ``code_interpreter_4g`` and so on for the others. A container the request names by id
# (made earlier, its size not in the request) is sent only where the largest is priced, counts as the largest for the
# per-request limit, and is charged at the size the provider gives for it (containers.py). So is every container a reply
# ran in: auto mode may reuse one an earlier call in the conversation used, of any size (reply_container_price).
CONTAINER_TOOL = "code_interpreter"
LARGEST_CONTAINER = "64g"


def container_kind(container) -> str:
    """The price name of a code interpreter's container: ``code_interpreter`` for OpenAI's default 1 GB, or
    ``code_interpreter_<memory_limit>``; an existing container named by id, whose size the request doesn't say, as the
    largest (what it's charged comes from the provider: container_price)."""
    if isinstance(container, dict):
        size = container.get("memory_limit") or "1g"
    else:
        size = LARGEST_CONTAINER
    size = str(size).lower()
    return CONTAINER_TOOL if size == "1g" else f"{CONTAINER_TOOL}_{size}"


def spec_kind(spec: dict) -> str:
    """A hosted tool's name in ``price.hosted_tool_per_1k`` from its definition in the request: its kind (hosted_kind),
    and for a code interpreter its container's size (container_kind)."""
    kind = hosted_kind(spec.get("type") or "")
    return container_kind(spec.get("container")) if kind == CONTAINER_TOOL else kind


def charged_hosted(registry: dict | None, priced: dict | None) -> dict[str, float]:
    """The hosted tools of a request that a Responses route with these prices is sent and charges for: {tool: dollars per
    1,000 calls (per 1,000 containers for a code interpreter)}."""
    kinds = {spec_kind(spec) for spec in (registry or {}).get("hosted") or []}
    return {k: float((priced or {})[k]) for k in kinds if k not in FREE_HOSTED and k in (priced or {})}


def container_price(registry: dict | None, priced: dict | None, sizes: dict | None = None) -> float | None:
    """What one of this request's code-interpreter containers costs on a route with these prices, per 1,000: the reply
    counts its containers under ``code_interpreter`` whatever their size, and the request says the size. A container
    named by id takes the size the provider gave for it (``sizes``: {id: "4g"}, from containers.ContainerSizes), and
    where that isn't known, the dearest size the route prices. With more than one code interpreter, the dearest of
    those sent. None: the request sends none there."""
    priced = priced or {}
    dearest = max((float(v) for k, v in priced.items() if k.startswith(CONTAINER_TOOL)), default=None)
    sent = []
    for spec in (registry or {}).get("hosted") or []:
        if hosted_kind(spec.get("type") or "") != CONTAINER_TOOL or spec_kind(spec) not in priced:
            continue
        box = spec.get("container")
        if isinstance(box, str):
            size = (sizes or {}).get(box)
            kind = container_kind({"memory_limit": size}) if size else None
            sent.append(float(priced[kind]) if kind in priced else dearest)
        else:
            sent.append(float(priced[spec_kind(spec)]))
    return max(sent, default=None)


def unsized_containers(registry: dict | None, priced: dict | None, sizes: dict | None) -> bool:
    """Whether a container this request names by id, and sends, is charged at a size the gateway couldn't find out."""
    for spec in (registry or {}).get("hosted") or []:
        box = spec.get("container")
        if (hosted_kind(spec.get("type") or "") == CONTAINER_TOOL and isinstance(box, str) and spec_kind(spec) in (priced or {})
                and (not (size := (sizes or {}).get(box)) or container_kind({"memory_limit": size}) not in (priced or {}))):
            return True
    return False


def in_context(registry: dict | None) -> set[str]:
    """The containers a reply may run in without making one: those the request's code interpreters name by id, and
    (auto mode's reuse) those earlier code_interpreter_call items in the conversation ran in."""
    named = {spec["container"] for spec in (registry or {}).get("hosted") or []
             if hosted_kind(spec.get("type") or "") == CONTAINER_TOOL and isinstance(spec.get("container"), str)}
    return named | set((registry or {}).get(CONTEXT_CONTAINERS) or [])


def context_price(registry: dict | None, priced: dict | None, known) -> float | None:
    """What the dearest container earlier code_interpreter_call items in the conversation ran in costs, per 1,000: an
    auto mode code interpreter may run the reply in it (OpenAI: auto "reuses an active container that was used by a
    previous code_interpreter_call item in the model's context"). Each at its size where ``known(id)`` gives one, else
    at the dearest size the route prices. None: the conversation has no such container."""
    priced = priced or {}
    ids = (registry or {}).get(CONTEXT_CONTAINERS) or []
    dearest = max((float(v) for k, v in priced.items() if k.startswith(CONTAINER_TOOL)), default=None)
    if not ids or dearest is None:
        return None
    out = []
    for cid in ids:
        size = known(cid)
        kind = container_kind({"memory_limit": size}) if size else None
        out.append(float(priced[kind]) if kind in priced else dearest)
    return max(out)


def reply_container_price(registry: dict | None, priced: dict | None, sizes: dict | None, ran_in: list[str],
                          count: int) -> tuple[float | None, bool]:
    """What the reply's ``count`` containers (its ``code_interpreter`` calls) cost on average, per 1,000, each at its own
    size, and whether any was charged at a size the gateway couldn't find out. ``ran_in``: the containers the reply's
    code_interpreter_call items name; ``sizes``: {id: "4g"} as the provider gave them. A container whose size isn't
    known is charged as the dearest the route prices when it may be one made before (the request names it, or an
    earlier call in the conversation ran in it: in_context); otherwise the reply made it, at the size the request asked
    for (container_price). Calls that name no container are charged that too."""
    declared = container_price(registry, priced, sizes)
    if declared is None or count <= 0:
        return declared, False
    priced = priced or {}
    dearest = max(float(v) for k, v in priced.items() if k.startswith(CONTAINER_TOOL))
    before = in_context(registry)
    ran = list(dict.fromkeys(ran_in))[:count]
    total, guessed, as_asked = 0.0, False, count - len(ran)
    for cid in ran:
        size = (sizes or {}).get(cid)
        kind = container_kind({"memory_limit": size}) if size else None
        if kind in priced:
            total += float(priced[kind])
        elif size or cid in before:  # a size the route doesn't price, or a container made before whose size isn't known
            total, guessed = total + dearest, True
        else:
            as_asked += 1
    total += as_asked * declared
    return total / count, guessed or bool(as_asked and unsized_containers(registry, priced, sizes))


def hosted_worst_case(registry: dict | None, priced: dict | None, cap: int, reused: float | None = None) -> float:
    """The most a Responses reply's hosted calls can cost on a route with these prices, in dollars, with at most ``cap``
    calls in all: each code interpreter sent runs in one container for the reply, and every other call is at the dearest
    per-call price (or a container's, when that's dearer). An auto mode code interpreter runs in a container of the size
    it asks for, or in one it reuses (``reused``: context_price) when that's dearer."""
    charged = charged_hosted(registry, priced)
    if not charged:
        return 0.0
    per_call = max((v for k, v in charged.items() if not k.startswith(CONTAINER_TOOL)), default=0.0)
    containers = sorted((max(float((priced or {})[spec_kind(spec)]), 0.0 if isinstance(spec.get("container"), str) else reused or 0.0)
                         for spec in (registry or {}).get("hosted") or []
                         if hosted_kind(spec.get("type") or "") == CONTAINER_TOOL and spec_kind(spec) in charged), reverse=True)
    containers = containers[:cap]
    return (sum(max(c, per_call) for c in containers) + (cap - len(containers)) * per_call) / 1000


def hosted_calls(output: list | None) -> dict[str, int]:
    """The hosted-tool calls in a Responses reply's output items, by tool: OpenAI bills each on top of tokens. A code
    interpreter is billed by the container, so its calls in one container count once, under ``code_interpreter``
    whatever the container's size (each is priced at its own: reply_container_price)."""
    counts: dict[str, int] = {}
    containers: set[str] = set()
    for item in output or []:
        t = item.get("type") if isinstance(item, dict) else None
        if not isinstance(t, str) or not t.endswith("_call") or t in _CLIENT_CALLS:
            continue
        kind = hosted_kind(t[:-len("_call")])
        if kind == "code_interpreter" and item.get("container_id"):
            if item["container_id"] in containers:
                continue
            containers.add(item["container_id"])
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def hosted_item(item) -> bool:
    """An output item that is a hosted tool's call (web_search_call, code_interpreter_call, mcp_call...): made and
    finished at the provider, with nothing in Chat Completions to carry it."""
    t = item.get("type") if isinstance(item, dict) else None
    return isinstance(t, str) and t.endswith("_call") and t not in ("function_call", "custom_tool_call", "local_shell_call", "tool_search_call")


def calls_cap(registry: dict | None, charged: bool) -> int | None:
    """The ``max_tool_calls`` a Responses backend is sent: the request's own, and where hosted tools are charged per
    call never more than HOSTED_CALLS_CAP (the worst case the cost limit counts)."""
    asked = (registry or {}).get(CLIENT_MAX_CALLS)
    asked = asked if isinstance(asked, int) and not isinstance(asked, bool) and asked >= 1 else None
    if charged:
        return min(asked, HOSTED_CALLS_CAP) if asked else HOSTED_CALLS_CAP
    return asked


def place_hosted(registry: dict | None, fmt: str, api: str = "chat", base_url: str = "",
                 names: set[str] | None = None, priced: dict | None = None) -> tuple[list[dict], list[tuple[str, str]]]:
    """Hosted tools on one backend: the Anthropic server tools that stand in for them, and each one left out, with why.

    A backend speaking the Responses API takes as they are the ones its route has a price for (``priced``:
    ``price.hosted_tool_per_1k``) and the ones that cost nothing per call (FREE_HOSTED); OpenAI bills the others per
    call, so one with no price is left out rather than run unpriced. Claude (not on Bedrock, which has no web search)
    gets live web search as its own; OpenAI's cached-only search (Codex's default) has no equivalent there, and live
    search would read pages the user chose not to. ``names``: the request's function tools, which a server tool's name
    mustn't clash with."""
    hosted = (registry or {}).get("hosted") or []
    if not hosted:
        return [], []
    if fmt == "openai" and api == "responses":
        return [], [(spec.get("name") or spec.get("type") or "?", UNPRICED) for spec in hosted
                    if spec_kind(spec) not in FREE_HOSTED and spec_kind(spec) not in (priced or {})]
    added: list[dict] = []
    dropped: list[tuple[str, str]] = []
    for spec in hosted:
        t = spec.get("type") or "?"
        label = spec.get("name") or t
        if t in WEB_SEARCH_TYPES and fmt == "anthropic" and not _bedrock(base_url):
            if spec.get("external_web_access") is False:
                dropped.append((label, "cached-only web search runs at OpenAI alone"))
            elif "web_search" in (names or set()) or added:
                dropped.append((label, "a function tool is already named web_search"))
            else:
                added.append(anthropic_web_search(spec))
            continue
        dropped.append((label, "runs at OpenAI, and this backend has no equivalent"))
    return added, dropped


def fit_upstream(up: dict, body: dict, fmt: str, api: str = "chat", base_url: str = "", priced: dict | None = None) -> list[tuple[str, str]]:
    """Finishes a backend's request made from a Responses turn: TOOLS_KEY comes out (only a backend speaking the
    Responses API reads it, to send the tools as they came, less the hosted ones its route has no price for, and with a
    cap on the calls of the ones it charges for), Claude gets web search as its own server tool, and what the backend
    goes without is returned, with why. ``priced``: the route's ``price.hosted_tool_per_1k``."""
    registry = body.get(TOOLS_KEY)
    if not registry:
        return []
    responses = fmt == "openai" and api == "responses"
    if not responses:
        up.pop(TOOLS_KEY, None)
    names = {(t.get("function") or {}).get("name") for t in body.get("tools") or []}
    added, dropped = place_hosted(registry, fmt, api, base_url, names, priced)
    if added:
        up["tools"] = [*(up.get("tools") or []), *added]
    if responses and registry.get("hosted"):
        gone = {(spec.get("type"), spec.get("name")) for spec in registry["hosted"]
                if spec_kind(spec) not in FREE_HOSTED and spec_kind(spec) not in (priced or {})}
        sent = {**registry, "native": [t for t in registry.get("native") or [] if (t.get("type"), t.get("name")) not in gone]}
        cap = calls_cap(registry, bool(charged_hosted(registry, priced)))
        if cap:
            sent["max_tool_calls"] = cap
        up[TOOLS_KEY] = sent
    return dropped


def dropped_tools(body: dict, fmt: str, api: str = "chat", base_url: str = "", priced: dict | None = None) -> list[tuple[str, str]]:
    """The hosted tools a turn goes without on this backend, and why (``x-meritorder-dropped-tools``)."""
    registry = body.get(TOOLS_KEY)
    if not registry:
        return []
    names = {(t.get("function") or {}).get("name") for t in body.get("tools") or []}
    return place_hosted(registry, fmt, api, base_url, names, priced)[1]
