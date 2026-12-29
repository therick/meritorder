"""Translation between OpenAI Chat Completions and Anthropic Messages.

Only used when the client and the backend speak different formats. When they
match, requests pass through untouched (see proxy.py), which keeps provider
fields like ``cache_control`` and thinking signatures intact.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import time
import uuid
from typing import Any

from ..capabilities import output_schema, structured_asked
from ..pricing import Usage
from .sse import SSEEvent, event

STOP_A2O = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "tool_calls",
    "pause_turn": "stop",
    "refusal": "content_filter",
    # Claude 5.6: the output never matched the schema. What came is incomplete, and a tool call in it mustn't run.
    "schema_enforcement_failed": "length",
}
STOP_O2A = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "refusal",
}
EFFORTS = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}


def stop_o2a(finish: str | None, tool_calls: bool, refusal: bool = False) -> str:
    """Anthropic's stop_reason for a Chat Completions finish_reason. Some providers (Gemini's OpenAI endpoint, some vLLM
    parsers) end a turn that called tools with "stop"; an Anthropic client reads tool_use as the signal to run them."""
    if refusal:
        return "refusal"
    stop = STOP_O2A.get(finish or "", "end_turn")
    return "tool_use" if tool_calls and stop == "end_turn" else stop


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


def _loads(args: Any) -> dict:
    if isinstance(args, dict):
        return args
    if not args:
        return {}
    try:
        value = json.loads(args)
    except (json.JSONDecodeError, TypeError):
        return {"arguments": args}
    return value if isinstance(value, dict) else {"value": value}


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def text_of(content: Any, sep: str = "") -> str:
    """Plain text from either format's content (string or list of parts). ``sep`` goes between parts: a system prompt
    in blocks is separate sections, and run together they would read as one ("...Claude.You are...")."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for p in content:
        if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"):
            parts.append(p["text"] if isinstance(p.get("text"), str) else "")
        elif isinstance(p, str):
            parts.append(p)
    return sep.join(parts)


# What a coding harness adds to a person's message: Claude Code's system reminders (CLAUDE.md, todo lists, notices) and
# local command output, Codex CLI's environment context and AGENTS.md instructions. They're the same on every task,
# so wording read from them would say nothing about the task.
HARNESS_TEXT = re.compile(r"<(system-reminder|environment_context|user_instructions|INSTRUCTIONS|local-command-stdout|"
                          r"local-command-stderr|local-command-caveat)>.*?</\1>|^# AGENTS\.md instructions for .*$", re.S | re.M)
PERSON_TEXT_MAX = 200_000  # characters of a message read for wrappers: a long paste isn't scanned past this


def person_text(content: Any) -> str:
    """What a person wrote in a message: its text (text_of) without what the harness added (HARNESS_TEXT). Empty when
    the message is only tool results, images or the harness's own text."""
    text = text_of(content)[:PERSON_TEXT_MAX]
    return HARNESS_TEXT.sub("", text) if "<" in text or "# AGENTS" in text else text


# ---------------------------------------------------------------- usage


def usage_from_anthropic(u: dict | None) -> Usage:
    u = u or {}
    by_ttl = u.get("cache_creation")  # {"ephemeral_5m_input_tokens": ..., "ephemeral_1h_input_tokens": ...}, where reported
    hour = by_ttl.get("ephemeral_1h_input_tokens") if isinstance(by_ttl, dict) else None
    return Usage(
        input_tokens=u.get("input_tokens") or 0,
        cache_read_tokens=u.get("cache_read_input_tokens") or 0,
        cache_write_tokens=u.get("cache_creation_input_tokens") or 0,
        cache_write_1h_tokens=int(hour) if isinstance(hour, (int, float)) and not isinstance(hour, bool) else None,
        output_tokens=u.get("output_tokens") or 0,
        web_search_requests=int((u.get("server_tool_use") or {}).get("web_search_requests") or 0),
        reasoning_tokens=int((u.get("output_tokens_details") or {}).get("thinking_tokens") or 0),
    )


def _count(v: Any) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0


def usage_from_openai(u: dict | None) -> Usage:
    """Chat Completions usage as ours. ``completion_tokens`` is the output, except where a provider leaves the
    model's thinking out of it and counts it in ``total_tokens`` only (Vertex's OpenAI-compatible endpoint for Gemini:
    completion 6, reasoning 187, prompt 49, total 242). Thinking is billed as output, so the part of the total that
    prompt and completion don't account for is added: up to ``reasoning_tokens`` where the provider reports them, all
    of it where it doesn't. A gap that equals the cached tokens is a prompt count that left them out, not output.
    Where total = prompt + completion (OpenAI, Azure, OpenRouter, Mistral, DeepSeek) nothing changes."""
    u = u if isinstance(u, dict) else {}
    details = u.get("prompt_tokens_details") if isinstance(u.get("prompt_tokens_details"), dict) else {}
    cached = _count(details.get("cached_tokens"))
    written = _count(details.get("cache_write_tokens"))
    prompt = _count(u.get("prompt_tokens"))
    output = _count(u.get("completion_tokens"))
    out_details = u.get("completion_tokens_details") if isinstance(u.get("completion_tokens_details"), dict) else {}
    reasoning = _count(out_details.get("reasoning_tokens"))
    gap = _count(u.get("total_tokens")) - prompt - output
    if gap > 0 and gap != cached + written:
        output += min(gap, reasoning) if reasoning else gap
    return Usage(
        input_tokens=max(prompt - cached - written, 0),
        cache_read_tokens=cached,
        cache_write_tokens=written,
        output_tokens=output,
        reasoning_tokens=reasoning,
        billed_usd=_billed(u),
    )


def usage_from_chat(u: dict | None) -> Usage:
    """A Chat Completions usage object as the gateway holds it: its tokens (usage_from_openai), and the hosted-tool calls a
    Responses backend's reply was converted with (responses_upstream.chat_usage)."""
    usage = usage_from_openai(u)
    calls = (u or {}).get("hosted_tool_calls")
    if isinstance(calls, dict):
        usage.hosted_calls = {str(k): int(v) for k, v in calls.items() if isinstance(v, int) and not isinstance(v, bool) and v > 0}
    return usage


def latest_openai_usage(current: Usage, u: Any) -> Usage:
    """The usage a Chat Completions stream has reported so far, after one more usage object. Each one that counts the
    prompt is the whole count to date, so the latest replaces what came before: taking the larger of each field
    (Usage.merge) would add a prompt sent first without its cached part to the cached part sent later. One without a
    prompt count only adds to what is known. A cost reported earlier is kept."""
    new = usage_from_chat(u)
    if not new.prompt_tokens:
        current.merge(new)
        return current
    if new.billed_usd is None:
        new.billed_usd = current.billed_usd
    if not new.hosted_calls:
        new.hosted_calls = current.hosted_calls
    return new


def _billed(u: dict) -> float | None:
    """OpenRouter's ``usage.cost``. With your own provider key (BYOK) it is only OpenRouter's fee, and the
    provider's charge to your key is in ``cost_details.upstream_inference_cost``."""
    c = u.get("cost")
    if isinstance(c, bool) or not isinstance(c, (int, float)) or c < 0:
        return None
    if u.get("is_byok"):
        up = (u.get("cost_details") or {}).get("upstream_inference_cost")
        if not isinstance(up, bool) and isinstance(up, (int, float)) and up > 0:
            c += up
    return float(c)


def anthropic_usage(u: Usage) -> dict:
    out = {
        "input_tokens": u.input_tokens,
        "cache_read_input_tokens": u.cache_read_tokens,
        "cache_creation_input_tokens": u.cache_write_tokens,
        "output_tokens": u.output_tokens,
    }
    if u.cache_write_1h_tokens is not None:
        hour = min(u.cache_write_1h_tokens, u.cache_write_tokens)
        out["cache_creation"] = {"ephemeral_5m_input_tokens": u.cache_write_tokens - hour, "ephemeral_1h_input_tokens": hour}
    return out


def openai_usage(u: Usage) -> dict:
    return {
        "prompt_tokens": u.prompt_tokens,
        "completion_tokens": u.output_tokens,
        "total_tokens": u.total_tokens,
        "prompt_tokens_details": {"cached_tokens": u.cache_read_tokens},
        "completion_tokens_details": {"reasoning_tokens": u.reasoning_tokens},
    }


class UsageTracker:
    """Reads usage from upstream stream events without changing them. It also keeps what the model wrote (text,
    reasoning, tool calls), so a stream that ends before its usage arrives can be estimated (proxy.estimate_usage)."""

    def __init__(self, fmt: str):
        self.fmt = fmt
        self.usage = Usage()
        self.written: list[str] = []
        self.output_reported = False  # the provider has said how much it wrote (Claude's message_delta, a usage chunk)
        # The reply was ended by the provider (a stop or finish reason, message_stop, [DONE]). A stream that stops
        # without it was cut off: what came isn't the whole reply.
        self.ended = False
        # Calls the provider ran and bills on top of tokens, as they streamed: a Responses backend's hosted-tool items
        # (code_interpreter_call, web_search_call...) and Claude's web searches. The usage that counts them comes at the
        # end, so a stream cut off before it is charged these (proxy.broken_off_usage).
        self.hosted_items: list[dict] = []
        self.server_searches = 0

    @property
    def streamed(self) -> str:
        return "".join(self.written)

    def feed(self, ev: SSEEvent) -> None:
        d = ev.json()
        if not d:
            self.ended = self.ended or (self.fmt != "anthropic" and ev.data.strip() == "[DONE]")
            return
        if self.fmt == "anthropic":
            t = d.get("type")
            if t == "message_start":
                self.usage.merge(usage_from_anthropic((d.get("message") or {}).get("usage")))
            elif t == "message_stop":
                self.ended = True
            elif t == "message_delta":
                self.ended = self.ended or bool((d.get("delta") or {}).get("stop_reason"))
                self.usage.merge(usage_from_anthropic(d.get("usage")))
                self.output_reported = self.output_reported or bool(d.get("usage"))
            elif t == "content_block_delta":
                delta = d.get("delta") or {}
                self.written += [delta[k] for k in ("text", "thinking", "partial_json") if isinstance(delta.get(k), str)]
            elif t == "content_block_start":
                block = d.get("content_block") or {}
                self.written += [block[k] for k in ("text", "name") if isinstance(block.get(k), str)]
                if block.get("type") == "server_tool_use" and block.get("name") == "web_search":
                    self.server_searches += 1
            return
        if d.get("usage"):
            self.usage = latest_openai_usage(self.usage, d["usage"])
            # Some providers send the prompt's count first, with completion_tokens 0: that doesn't count the output.
            self.output_reported = self.output_reported or bool(isinstance(d["usage"], dict) and d["usage"].get("completion_tokens"))
        for ch in d.get("choices") or []:
            delta = (ch.get("delta") or {}) if isinstance(ch, dict) else {}
            self.ended = self.ended or bool(isinstance(ch, dict) and ch.get("finish_reason"))
            self.written += [delta[k] for k in ("content", "reasoning_content", "reasoning", "refusal") if isinstance(delta.get(k), str)]
            self.hosted_items += [i for i in delta.get("hosted_items") or [] if isinstance(i, dict)]
            for tc in delta.get("tool_calls") or []:
                fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                self.written += [fn[k] for k in ("name", "arguments") if isinstance(fn.get(k), str)]


# ---------------------------------------------------------------- files, documents and what tools return


class TranslationError(ValueError):
    """Content one format carries that the backend's can't: the request is refused (400), never sent without it."""


def _data_url(url: str) -> tuple[str, str] | None:
    if url.startswith("data:") and ";base64," in url:
        media_type, data = url[5:].split(";base64,", 1)
        return media_type, data
    return None


def file_to_document(f: dict) -> dict:
    """A Chat Completions file part's ``file`` as an Anthropic document block. Claude reads PDFs and plain text; a file
    uploaded to OpenAI (``file_id``) only OpenAI can open."""
    data = str(f.get("file_data") or "")
    name = f.get("filename")
    parsed = _data_url(data)
    block: dict[str, Any]
    if parsed and parsed[0] == "application/pdf":
        block = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": parsed[1]}}
    elif parsed and parsed[0].startswith("text/"):
        try:
            text = base64.b64decode(parsed[1], validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as e:
            raise TranslationError(f"file {name or ''} isn't base64 UTF-8 text") from e
        block = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": text}}
    elif data.startswith(("https://", "http://")):
        block = {"type": "document", "source": {"type": "url", "url": data}}
    elif data and not parsed and str(name or "").lower().endswith(".pdf"):
        block = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}}
    elif f.get("file_id") and not data:
        raise TranslationError(f"file_id {f['file_id']} names a file uploaded to OpenAI, which Claude can't open: send the "
                               "file itself as file_data (a data: URL)")
    else:
        kind = parsed[0] if parsed else "this file"
        raise TranslationError(f"Claude reads PDFs and plain text as documents, not {kind}" + (f" ({name})" if name else ""))
    if name:
        block["title"] = str(name)
    return block


# A Responses ``input_image`` given by ``file_id`` rides through the Chat form as an image URL with this scheme
# (responses._content_to_chat): only a backend speaking the Responses API turns it back into a file id.
FILE_ID_URL = "file:"


def _openai_file_error(file_id: Any, where: str) -> TranslationError:
    return TranslationError(f"file_id {file_id} names a file uploaded to OpenAI, which {where} can't open: send the file "
                            "itself (a data: URL, or a URL the provider can fetch)")


def _image_url(p: dict) -> str:
    img = p.get("image_url")
    url = img.get("url") if isinstance(img, dict) else img
    return url if isinstance(url, str) else ""


def check_file_ids(up: dict, fmt: str, api: str = "chat") -> None:
    """Refuses (TranslationError) a request whose files are named by an OpenAI file id on a backend that can't open
    one. An image by file id exists in the Responses API alone. A ``file`` part by id is Chat Completions' own, so a
    Chat backend gets it as the client sent it; Gemini's API and Claude (file_to_document) have no such files."""
    if fmt != "openai" or api == "responses":
        return
    for m in up.get("messages") or []:
        content = m.get("content") if isinstance(m, dict) else None
        for p in content if isinstance(content, list) else []:
            if not isinstance(p, dict):
                continue
            if p.get("type") == "image_url" and _image_url(p).startswith(FILE_ID_URL):
                raise _openai_file_error(_image_url(p)[len(FILE_ID_URL):], "this backend")
            f = p.get("file") if p.get("type") == "file" else None
            if api == "gemini" and isinstance(f, dict) and f.get("file_id") and not f.get("file_data"):
                raise _openai_file_error(f["file_id"], "Gemini")


def _file_id_error(src: dict, what: str) -> TranslationError:
    return TranslationError(f"file_id {src.get('file_id')} names a file in Anthropic's Files API, which only Claude can open: "
                            f"send the {what} itself (base64 or a URL)")


def _document_parts(b: dict) -> list[dict]:
    """An Anthropic document block as Chat Completions parts: a PDF as a file part whose ``file_data`` is a data: URL
    (or the PDF's URL, which OpenRouter fetches), text as text."""
    src = b.get("source") or {}
    kind = src.get("type")
    title = b.get("title")
    if kind == "text":
        return [{"type": "text", "text": src.get("data", "")}]
    if kind == "content":
        content = src.get("content")
        if isinstance(content, str):
            return [{"type": "text", "text": content}]
        return [p for c in content or [] if isinstance(c, dict) for p in media_parts(c)]
    if kind == "base64":
        media_type = src.get("media_type") or "application/pdf"
        name = title or ("document.pdf" if media_type == "application/pdf" else "document")
        return [{"type": "file", "file": {"filename": str(name), "file_data": f"data:{media_type};base64,{src.get('data', '')}"}}]
    if kind == "url" and src.get("url"):
        url = str(src["url"])
        return [{"type": "file", "file": {"filename": str(title or url.rsplit("/", 1)[-1] or "document.pdf"), "file_data": url}}]
    if kind == "file":
        raise _file_id_error(src, "document")
    raise TranslationError(f"a document with source type {kind!r} can't be sent to this model")


def _search_result_text(b: dict) -> str:
    """An Anthropic ``search_result`` block (a retrieved passage, with where it came from) as the text another model
    reads: its title and source, then its text. Citations back to it are Claude's own and don't carry over."""
    content = b.get("content")
    body = content if isinstance(content, str) else "\n".join(
        c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str))
    head = [f"Search result: {b['title']}" if b.get("title") else "Search result", *([f"Source: {b['source']}"] if b.get("source") else [])]
    return "\n".join([*head, body]).strip()


def media_parts(b: dict) -> list[dict]:
    """One Anthropic content block of a user turn or a tool result as Chat Completions parts: text, an image, a document,
    a search result (as text), a tool reference (the name of a tool a tool search found, as text). Any other block
    carries something Chat Completions has no part for: the request is refused by name (TranslationError), never sent
    without it."""
    t = b.get("type")
    if t == "text":
        return [{"type": "text", "text": b.get("text", "")}]
    if t == "search_result":
        return [{"type": "text", "text": _search_result_text(b)}]
    if t == "tool_reference":
        return [{"type": "text", "text": f"Tool found: {b.get('tool_name')}"}] if b.get("tool_name") else []
    if t == "image":
        src = b.get("source") or {}
        if src.get("type") == "file":
            raise _file_id_error(src, "image")
        url = f"data:{src.get('media_type')};base64,{src.get('data')}" if src.get("type") == "base64" else src.get("url", "")
        return [{"type": "image_url", "image_url": {"url": url}}] if url else []
    if t == "document":
        return _document_parts(b)
    raise TranslationError(f"a content block of type {t!r} can't be sent to this model: only Claude reads it. Send its "
                           "content as text, or use a Claude model")


def tool_media(text: str, call_id: str, media: list[dict]) -> tuple[str, dict | None]:
    """A tool result as a Chat Completions tool message's text, and a user message holding its images and files.

    Tool messages take text only, and Claude wants its tool results before anything else in a turn, so the media
    follows the run of tool results as a user message of its own, and the tool message says that it does."""
    if not media:
        return text, None
    n = len(media)
    images = all(p.get("type") == "image_url" for p in media)
    what = "image" if images else "attachment"
    note = f"({n} {what}{'' if n == 1 else 's'} from this result follow{'s' if n == 1 else ''} below.)"
    label = "Images" if images else "Attachments"
    return (f"{text}\n\n{note}" if text else note,
            {"role": "user", "content": [{"type": "text", "text": f"{label} returned by tool call {call_id}:"}, *media]})


# Claude models that refuse a forced tool choice (``any``, or a named tool) with a 400 on every request (Anthropic's
# "Thinking" docs, November 2026). The others accept it, and answer it without thinking first.
FORCED_TOOLS_REFUSED = re.compile(r"claude-(?:(?:fable|mythos)-(?:5-[1-9]|[6-9])|(?:opus|sonnet)-(?:5-[5-9]|[6-9]))")


def server_tools(body: dict) -> list[str]:
    """An Anthropic request's server tools (web search, bash, code execution...). Claude runs them and nothing else
    can, so a request translated for another provider goes without them (``x-meritorder-dropped-tools``)."""
    return [str(t.get("name") or t.get("type")) for t in body.get("tools") or []
            if isinstance(t, dict) and "input_schema" not in t and t.get("type") not in (None, "custom")]


# ---------------------------------------------------------------- OpenAI -> Anthropic


def _openai_parts_to_blocks(content: Any) -> list[dict]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks = []
    for p in content:
        t = p.get("type")
        if t in ("text", "input_text"):
            if p.get("text"):
                block = {"type": "text", "text": p["text"]}
                if p.get("cache_control"):
                    block["cache_control"] = p["cache_control"]
                blocks.append(block)
        elif t == "image_url":
            url = _image_url(p)
            if url.startswith(FILE_ID_URL):
                raise _openai_file_error(url[len(FILE_ID_URL):], "Claude")
            if url.startswith("data:") and ";base64," in url:
                media_type, data = url[5:].split(";base64,", 1)
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}})
            elif url:
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
        elif t == "file":
            blocks.append(file_to_document(p.get("file") or {}))
    return blocks


JSON_OBJECT_INSTRUCTION = ("Answer with one valid JSON object and nothing else: no text before or after it, and no "
                           "code fences.")
JSON_SCHEMA_INSTRUCTION = ("Answer with one valid JSON value that matches this JSON schema, and nothing else: no text before "
                           "or after it, and no code fences. The schema:")

# Claude's structured outputs ("JSON Schema limitations" in its structured-outputs guide): the keywords it takes, the
# string formats, and its limits on optional and union-typed parameters. Annotations that say nothing about the reply
# are dropped; anything else it doesn't list (oneOf, not, if/then/else, minimum, maximum, multipleOf, minLength,
# maxLength, maxItems, patternProperties, prefixItems, ...) is a 400 there.
CLAUDE_KEYWORDS = {"type", "description", "title", "enum", "const", "anyOf", "allOf", "$ref", "$defs", "definitions", "default",
                   "properties", "required", "additionalProperties", "items", "minItems", "format", "pattern"}
CLAUDE_DROPPED = {"$schema", "$id", "$comment"}
CLAUDE_FORMATS = {"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"}
CLAUDE_ANNOTATIONS = {"title", "description", "$defs", "definitions", "default"}
CLAUDE_MAX_OPTIONAL, CLAUDE_MAX_UNIONS = 24, 16
CLAUDE_BAD_PATTERN = re.compile(r"\\[1-9bB]|\(\?[=!<]")  # backreferences, word boundaries, lookaround


def claude_schema(schema: Any) -> dict | None:
    """A Chat client's JSON schema as Claude's structured outputs take it, or None when it can't be without changing
    what it allows. An object with no ``additionalProperties`` is closed (Claude requires it; the replies it allows are
    still valid under the schema as sent); ``$schema``, ``$id`` and ``$comment`` are dropped. A keyword, format or
    pattern Claude doesn't take, an open object, a recursive or external ``$ref``, or more optional or union-typed
    parameters than Claude's limits: None."""
    if not isinstance(schema, dict):
        return None
    counts = {"optional": 0, "unions": 0}
    defs: dict[str, Any] = {}
    for key in ("$defs", "definitions"):
        if isinstance(schema.get(key), dict):
            defs.update({f"#/{key}/{k}": v for k, v in schema[key].items()})

    def refs_in(node: Any) -> list[str]:
        if isinstance(node, dict):
            return ([node["$ref"]] if isinstance(node.get("$ref"), str) else []) + [r for v in node.values() for r in refs_in(v)]
        return [r for v in node for r in refs_in(v)] if isinstance(node, list) else []

    def recursive(ref: str, seen: tuple[str, ...]) -> bool:
        """Whether following ``ref`` comes back to a definition already being followed (Claude takes no recursion)."""
        if ref in seen:
            return True
        return any(recursive(r, (*seen, ref)) for r in refs_in(defs.get(ref)) if r in defs)

    def fit(node: Any) -> Any:
        if not isinstance(node, dict):
            return None
        node = {k: v for k, v in node.items() if k not in CLAUDE_DROPPED}
        if set(node) - CLAUDE_KEYWORDS:
            return None
        out = dict(node)
        kinds = node.get("type")
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if kinds is not None and not isinstance(kinds, list):
            return None
        if "anyOf" in node and set(node) - CLAUDE_ANNOTATIONS - {"anyOf"}:
            return None  # anyOf beside type, properties and the like
        if (isinstance(kinds, list) and len(kinds) > 1) or "anyOf" in node:
            counts["unions"] += 1
        if "enum" in node and not (isinstance(node["enum"], list) and all(v is None or isinstance(v, (str, int, float, bool)) for v in node["enum"])):
            return None
        if "const" in node and not (node["const"] is None or isinstance(node["const"], (str, int, float, bool))):
            return None
        if "format" in node and node["format"] not in CLAUDE_FORMATS:
            return None
        if "pattern" in node and not (isinstance(node["pattern"], str) and not CLAUDE_BAD_PATTERN.search(node["pattern"])):
            return None
        if "minItems" in node and node["minItems"] not in (0, 1):
            return None
        if "$ref" in node and (not isinstance(node["$ref"], str) or node["$ref"] not in defs or recursive(node["$ref"], ())):
            return None  # external, the root ("#": recursive), unknown, or recursive through $defs
        props = node.get("properties")
        if (kinds and "object" in kinds) or props is not None:
            if node.get("additionalProperties", False) is not False:
                return None  # an open object (or one whose extra keys follow a schema): Claude takes only closed ones
            if "additionalProperties" not in node and not props:
                return None  # any object at all: closed, it could only be {}
            out["additionalProperties"] = False
            props = {} if props is None else props
            if not isinstance(props, dict) or not isinstance(node.get("required", []), list):
                return None
            counts["optional"] += len(set(props) - set(node.get("required") or []))
            if props:
                out["properties"] = {}
            for k, v in props.items():
                if (sub := fit(v)) is None:
                    return None
                out["properties"][k] = sub
        elif "additionalProperties" in node:
            return None
        for key in ("$defs", "definitions"):
            if key in node:
                if not isinstance(node[key], dict):
                    return None
                out[key] = {}
                for k, v in node[key].items():
                    if (sub := fit(v)) is None:
                        return None
                    out[key][k] = sub
        if "items" in node:
            if (sub := fit(node["items"])) is None:
                return None
            out["items"] = sub
        for key in ("anyOf", "allOf"):
            if key in node:
                if not isinstance(node[key], list) or not node[key]:
                    return None
                subs = [fit(v) for v in node[key]]
                if any(s is None for s in subs):
                    return None
                out[key] = subs
        if "allOf" in node:
            types = {str(s.get("type")) for s in node["allOf"] if "type" in s}
            nested = any({"$ref", "anyOf", "allOf"} & set(s) for s in node["allOf"])
            if len(types) > 1 or (len(node["allOf"]) > 1 and nested):
                return None  # conflicting types, or two or more where one holds a $ref, anyOf or allOf
        return out

    out = fit(schema)
    if out is None or counts["optional"] > CLAUDE_MAX_OPTIONAL or counts["unions"] > CLAUDE_MAX_UNIONS:
        return None
    return out


def _without_tool_blocks(messages: list[dict]) -> list[dict]:
    """A conversation's tool calls and results as text, for a request that has tool history and no tools (a
    summarizing request made from an agent's conversation): Claude refuses tool_use and tool_result blocks in a
    request that defines no tools. What a result carried besides text (images, documents) stays, after its text."""
    if not any(b.get("type") in ("tool_use", "tool_result") for m in messages for b in m["content"]):
        return messages
    names = {b.get("id"): b.get("name") for m in messages for b in m["content"] if b.get("type") == "tool_use"}
    out: list[dict] = []
    for m in messages:
        blocks: list[dict] = []
        for b in m["content"]:
            if b.get("type") == "tool_use":
                blocks.append({"type": "text", "text": f"[Called tool {b.get('name')} with input {_dumps(b.get('input') or {})}]"})
            elif b.get("type") == "tool_result":
                content = b.get("content")
                text = content if isinstance(content, str) else text_of([c for c in content or [] if c.get("type") == "text"], "\n")
                name = names.get(b.get("tool_use_id"))
                blocks.append({"type": "text", "text": f"[Result of tool {name}]\n{text}" if name else f"[Tool result]\n{text}"})
                blocks += [c for c in (content if isinstance(content, list) else []) if c.get("type") != "text"]
            else:
                blocks.append(b)
        out.append({**m, "content": blocks})
    return out


def check_choices(body: dict, api: str) -> None:
    """Refuses (TranslationError) ``n`` above 1 on a backend API the gateway reads one reply from: Gemini's and the
    Responses API (Claude's is refused in openai_to_anthropic_request). A Chat Completions backend gets ``n`` as sent."""
    asked = body.get("n")
    if api in ("gemini", "responses") and isinstance(asked, int) and not isinstance(asked, bool) and asked > 1:
        raise TranslationError(f"'n': {asked} asks for {asked} replies, and this backend writes one per request: send {asked} "
                               "requests, or leave 'n' out")


def openai_to_anthropic_request(body: dict, default_max_tokens: int, model: str = "") -> dict:
    """``model``: the Claude model it goes to, which decides whether a forced tool choice can be sent as one
    (FORCED_TOOLS_REFUSED); without it, it is."""
    system: list[dict] = []
    messages: list[dict] = []

    def push(role: str, blocks: list[dict]) -> None:
        if not blocks:
            return
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})

    for m in body.get("messages") or []:
        role = m.get("role")
        content = m.get("content")
        if role in ("system", "developer"):
            system.extend(_openai_parts_to_blocks(content))
        elif role == "user":
            push("user", _openai_parts_to_blocks(content))
        elif role == "assistant":
            blocks = []
            text = text_of(content)
            if text:
                blocks.append({"type": "text", "text": text})
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                blocks.append(
                    {"type": "tool_use", "id": tc.get("id") or _id("toolu"), "name": fn.get("name", ""), "input": _loads(fn.get("arguments"))}
                )
            push("assistant", blocks)
        elif role == "tool":
            result: Any = content if isinstance(content, str) else _openai_parts_to_blocks(content)
            push("user", [{"type": "tool_result", "tool_use_id": m.get("tool_call_id", ""), "content": result}])

    asked = body.get("n")
    if isinstance(asked, int) and not isinstance(asked, bool) and asked > 1:
        raise TranslationError(f"'n': {asked} asks for {asked} replies, and Claude writes one per request: send {asked} "
                               "requests, or leave 'n' out")
    schema = output_schema(body)
    if schema is not None:
        # Claude takes a narrower schema than JSON Schema (claude_schema): one it can be given as is, or by closing its
        # objects, is sent as output_config.format; another would be a 400, so it's asked for in words instead.
        fit = claude_schema(schema)
        if fit is None:
            system.append({"type": "text", "text": f"{JSON_SCHEMA_INSTRUCTION}\n{_dumps(schema)}"})
        schema = fit
    elif structured_asked(body) == "json":
        # Claude has no JSON mode without a schema: asked for in words, at the end of the system prompt. A json_schema
        # that gives no schema is JSON mode too.
        system.append({"type": "text", "text": JSON_OBJECT_INSTRUCTION})
    out: dict[str, Any] = {
        "model": body.get("model"),
        "messages": messages,
        "max_tokens": body.get("max_completion_tokens") or body.get("max_tokens") or default_max_tokens,
    }
    if system:
        out["system"] = system
    stop = body.get("stop")
    if stop:
        out["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
    if body.get("stream"):
        out["stream"] = True
    # temperature / top_p are deliberately dropped: current Claude models reject them.

    tools = []
    for t in body.get("tools") or []:
        if t.get("type") != "function":
            continue
        fn = t.get("function") or {}
        tool = {"name": fn.get("name", ""), "input_schema": fn.get("parameters") or {"type": "object", "properties": {}}}
        if fn.get("description"):
            tool["description"] = fn["description"]
        if fn.get("strict"):
            tool["strict"] = True
        tools.append(tool)
    if not tools:
        out["messages"] = _without_tool_blocks(messages)
    if tools:
        out["tools"] = tools
        choice = body.get("tool_choice")
        named = (choice.get("function") or {}).get("name") if isinstance(choice, dict) and choice.get("type") == "function" else None
        tc: dict[str, Any]
        if choice == "none":
            tc = {"type": "none"}
        elif choice == "required":
            tc = {"type": "any"}
        elif named:
            tc = {"type": "tool", "name": named}
        else:
            tc = {"type": "auto"}
        thinking = (out.get("thinking") or {}).get("type") == "enabled"  # manual thinking refuses forced tools too
        if tc["type"] in ("any", "tool") and (thinking or FORCED_TOOLS_REFUSED.search(model or "")):
            # This model takes "auto" only: the choice becomes an instruction at the end of the system prompt, which is
            # what Anthropic suggests for these models (with strict tools, which the request's own tools carry over).
            ask = f"call the {named} tool" if named else "call one of the tools"
            system.append({"type": "text", "text": f"In this reply you must {ask}; answer with the tool call."})
            out["system"] = system
            tc = {"type": "auto"}
        if body.get("parallel_tool_calls") is False and tc["type"] != "none":
            tc["disable_parallel_tool_use"] = True
        if choice is not None or "disable_parallel_tool_use" in tc:
            out["tool_choice"] = tc

    output_config: dict[str, Any] = {}
    effort = body.get("reasoning_effort")
    if effort in EFFORTS:
        output_config["effort"] = EFFORTS[effort]
    if schema is not None:
        output_config["format"] = {"type": "json_schema", "schema": schema}
    if output_config:
        out["output_config"] = output_config
    if body.get("user"):
        out["metadata"] = {"user_id": str(body["user"])}
    return out


def anthropic_to_openai_response(resp: dict, model: str) -> dict:
    texts: list[str] = []
    tool_calls: list[dict] = []
    reasoning: list[str] = []
    for b in resp.get("content") or []:
        t = b.get("type")
        if t == "text":
            texts.append(b.get("text", ""))
        elif t == "tool_use":
            tool_calls.append(
                {"id": b.get("id"), "type": "function", "function": {"name": b.get("name"), "arguments": _dumps(b.get("input") or {})}}
            )
        elif t == "thinking" and b.get("thinking"):
            reasoning.append(b["thinking"])
    message: dict[str, Any] = {"role": "assistant", "content": "".join(texts) if (texts or not tool_calls) else None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    if reasoning:
        message["reasoning_content"] = "\n".join(reasoning)
    return {
        "id": f"chatcmpl-{resp.get('id') or uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": STOP_A2O.get(resp.get("stop_reason") or "", "stop")}],
        "usage": openai_usage(usage_from_anthropic(resp.get("usage"))),
    }


class AnthropicToOpenAIStream:
    """Converts an Anthropic Messages event stream into OpenAI chunks."""

    def __init__(self, model: str, include_usage: bool):
        self.id = f"chatcmpl-{uuid.uuid4().hex}"
        self.created = int(time.time())
        self.model = model
        self.include_usage = include_usage
        self.tool_index: dict[int, int] = {}
        self.usage = Usage()
        self.finish: str | None = None
        self.done = False

    def _chunk(self, delta: dict, finish: str | None = None) -> SSEEvent:
        return event(
            {
                "id": self.id,
                "object": "chat.completion.chunk",
                "created": self.created,
                "model": self.model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
        )

    def feed(self, ev: SSEEvent) -> list[SSEEvent]:
        d = ev.json()
        if not d:
            return []
        t = d.get("type") or ev.event
        if t == "message_start":
            self.usage.merge(usage_from_anthropic((d.get("message") or {}).get("usage")))
            return [self._chunk({"role": "assistant", "content": ""})]
        if t == "content_block_start":
            b = d.get("content_block") or {}
            if b.get("type") == "tool_use":
                oi = len(self.tool_index)
                self.tool_index[d.get("index", 0)] = oi
                return [
                    self._chunk(
                        {"tool_calls": [{"index": oi, "id": b.get("id"), "type": "function", "function": {"name": b.get("name"), "arguments": ""}}]}
                    )
                ]
            if b.get("type") == "text" and b.get("text"):
                return [self._chunk({"content": b["text"]})]
            return []
        if t == "content_block_delta":
            delta = d.get("delta") or {}
            dt = delta.get("type")
            if dt == "text_delta":
                return [self._chunk({"content": delta.get("text", "")})]
            if dt == "input_json_delta":
                oi = self.tool_index.get(d.get("index", 0))
                if oi is None:
                    return []  # a server tool's input (web search's query): Claude runs it, the client never sees it
                return [self._chunk({"tool_calls": [{"index": oi, "function": {"arguments": delta.get("partial_json", "")}}]})]
            if dt == "thinking_delta" and delta.get("thinking"):
                return [self._chunk({"reasoning_content": delta["thinking"]})]
            return []
        if t == "message_delta":
            self.finish = STOP_A2O.get((d.get("delta") or {}).get("stop_reason") or "", "stop")
            self.usage.merge(usage_from_anthropic(d.get("usage")))
            return []
        if t == "message_stop":
            return self.finish_events()
        if t == "error":
            # The stream ends here, as OpenAI's own does after an error: no finish chunk saying it completed (the SDK
            # raises on the error), and [DONE] for clients that wait for it.
            err = d.get("error") or {}
            self.done = True
            return [event({"error": {"message": err.get("message", "upstream error"), "type": err.get("type", "api_error")}}),
                    SSEEvent(data="[DONE]")]
        return []

    def finish_events(self) -> list[SSEEvent]:
        if self.done:
            return []
        self.done = True
        out = [self._chunk({}, self.finish or "stop")]
        if self.include_usage:
            out.append(
                event(
                    {
                        "id": self.id,
                        "object": "chat.completion.chunk",
                        "created": self.created,
                        "model": self.model,
                        "choices": [],
                        "usage": openai_usage(self.usage),
                    }
                )
            )
        out.append(SSEEvent(data="[DONE]"))
        return out


# ---------------------------------------------------------------- Anthropic -> OpenAI


def _marked(parts: list[dict], block: dict, keep: bool) -> list[dict]:
    """``parts`` (one block's), with the block's cache marker on the last of them when markers are kept."""
    if keep and parts and isinstance(block.get("cache_control"), dict):
        parts[-1]["cache_control"] = block["cache_control"]
    return parts


def _joined(parts: list[dict], sep: str) -> Any:
    """Parts as one string when they're all text and carry no cache marker; else the parts as they are."""
    if all(p["type"] == "text" and "cache_control" not in p for p in parts):
        return sep.join(p["text"] for p in parts)
    return parts


def _tool_result(block: dict, keep: bool) -> tuple[Any, dict | None]:
    """An Anthropic tool_result as a tool message's content, and the user message that carries its images and
    documents, if any (tool_media)."""
    content = block.get("content")
    marker = block.get("cache_control") if keep and isinstance(block.get("cache_control"), dict) else None
    texts: list[str] = []
    media: list[dict] = []
    if isinstance(content, str):
        texts.append(content)
    for c in content if isinstance(content, list) else []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "text":
            texts.append(c.get("text", ""))
            if keep and isinstance(c.get("cache_control"), dict):
                marker = c["cache_control"]
        else:
            for p in media_parts(c):  # a search result or a tool reference is text; images and documents follow the results
                if p["type"] == "text":
                    texts.append(p["text"])
                else:
                    media.append(p)
    text = "\n".join(texts)
    text, extra = tool_media(f"Error: {text}" if block.get("is_error") else text, block.get("tool_use_id", ""), media)
    return ([{"type": "text", "text": text, "cache_control": marker}] if marker else text), extra


def anthropic_to_openai_request(body: dict, max_tokens_field: str = "max_tokens", keep_cache_control: bool = False) -> dict:
    """``keep_cache_control``: the backend reads Anthropic cache markers on message parts (Claude through OpenRouter), so
    the client's own markers go on the parts they were on, with the lifetimes the client chose."""
    keep = keep_cache_control
    msgs: list[dict] = []
    system = body.get("system")
    if isinstance(system, str) and system:
        msgs.append({"role": "system", "content": system})
    elif isinstance(system, list) and system:
        parts = [p for b in system if isinstance(b, dict) and b.get("type") == "text"
                 for p in _marked([{"type": "text", "text": b.get("text", "")}], b, keep)]
        if parts:
            msgs.append({"role": "system", "content": _joined(parts, "\n\n")})

    for m in body.get("messages") or []:
        role = m.get("role")
        content = m.get("content")
        if role == "system":
            msgs.append({"role": "system", "content": text_of(content, "\n\n")})
            continue
        if isinstance(content, str):
            msgs.append({"role": role, "content": content})
            continue
        content = content or []
        if role == "user":
            parts = []
            attached: list[dict] = []  # tool results' images and documents, after the run of tool messages
            for b in content:
                if b.get("type") == "tool_result":
                    result, extra = _tool_result(b, keep)
                    msgs.append({"role": "tool", "tool_call_id": b.get("tool_use_id", ""), "content": result})
                    if extra:
                        attached.append(extra)
                else:
                    parts += _marked(media_parts(b), b, keep)
            msgs += attached
            if parts:
                msgs.append({"role": "user", "content": _joined(parts, "\n\n")})
        elif role == "assistant":
            texts = [p for b in content if b.get("type") == "text"
                     for p in _marked([{"type": "text", "text": b.get("text", "")}], b, keep)]
            tool_calls = [
                {"id": b.get("id"), "type": "function", "function": {"name": b.get("name"), "arguments": _dumps(b.get("input") or {})}}
                for b in content
                if b.get("type") == "tool_use"
            ]
            if any(p["text"] for p in texts) or tool_calls:
                msg: dict[str, Any] = {"role": "assistant", "content": _joined(texts, "") or None}
                if tool_calls:
                    msg["tool_calls"] = tool_calls
                msgs.append(msg)

    out: dict[str, Any] = {"model": body.get("model"), "messages": msgs}
    if body.get("max_tokens"):
        out[max_tokens_field] = body["max_tokens"]
    if body.get("stop_sequences"):
        out["stop"] = body["stop_sequences"]
    for k in ("temperature", "top_p"):
        if body.get(k) is not None:
            out[k] = body[k]
    if body.get("stream"):
        out["stream"] = True
        out["stream_options"] = {"include_usage": True}

    tools = []
    for t in body.get("tools") or []:
        if "input_schema" not in t:
            continue  # Anthropic server tools (web search, bash, ...) have no OpenAI equivalent
        fn: dict[str, Any] = {"name": t.get("name", ""), "parameters": t["input_schema"]}
        if t.get("description"):
            fn["description"] = t["description"]
        tools.append({"type": "function", "function": fn})
    if tools:
        out["tools"] = tools
        tc = body.get("tool_choice") or {}
        kind = tc.get("type")
        if kind == "any":
            out["tool_choice"] = "required"
        elif kind == "tool":
            out["tool_choice"] = {"type": "function", "function": {"name": tc.get("name", "")}}
        elif kind == "none":
            out["tool_choice"] = "none"
        if tc.get("disable_parallel_tool_use"):
            out["parallel_tool_calls"] = False

    schema = output_schema(body)  # output_config.format, or the deprecated output_format
    if schema is not None:
        # Claude holds its reply to the schema; OpenAI does only with strict, which takes only the schemas its guide lists
        # (strict_schema). Such a schema is sent strict; another is still sent, without strict, and followed.
        out["response_format"] = {"type": "json_schema", "json_schema": {"name": "output", "schema": schema, "strict": strict_schema(schema)}}
    return out


# OpenAI's strict mode ("Supported schemas" in its structured-outputs guide): the types and the keywords it lists. A
# keyword it doesn't list (allOf, not, if/then/else, dependentRequired, dependentSchemas, prefixItems, patternProperties,
# default, $schema, ...) may be refused, so a schema with one isn't sent strict.
STRICT_TYPES = {"string", "number", "boolean", "integer", "object", "array", "null"}
STRICT_KEYWORDS = {
    "type", "description", "title", "enum", "const", "anyOf", "$ref", "$defs", "definitions",
    "pattern", "format",  # string
    "multipleOf", "maximum", "exclusiveMaximum", "minimum", "exclusiveMinimum",  # number
    "items", "minItems", "maxItems",  # array
    "properties", "required", "additionalProperties",  # object
}
STRICT_FORMATS = {"date-time", "time", "date", "duration", "email", "hostname", "ipv4", "ipv6", "uuid"}
STRICT_MAX_DEPTH, STRICT_MAX_PROPERTIES, STRICT_MAX_ENUM = 10, 5000, 1000


def strict_schema(schema: Any) -> bool:
    """Whether OpenAI's strict mode is documented to take this JSON schema: an object at the root, only the keywords
    and types its guide lists, every object closed (``additionalProperties: false``) with every property required, and
    within its limits on nesting, properties and enum values. Anything else is False: the schema is then sent without
    ``strict`` and followed as far as the model does, rather than refused with a 400."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return False
    counts = {"properties": 0, "enum": 0}

    def ok(node: Any, depth: int) -> bool:
        if not isinstance(node, dict) or set(node) - STRICT_KEYWORDS:
            return False
        kinds = node.get("type")
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if kinds is not None and (not isinstance(kinds, list) or not kinds or not set(kinds) <= STRICT_TYPES):
            return False
        if "$ref" in node and not (isinstance(node["$ref"], str) and node["$ref"].startswith("#")):
            return False
        if "format" in node and node["format"] not in STRICT_FORMATS:
            return False
        if "enum" in node:
            if not isinstance(node["enum"], list):
                return False
            counts["enum"] += len(node["enum"])
        props = node.get("properties")
        if "object" in (kinds or []) or props is not None:
            depth += 1
            if depth > STRICT_MAX_DEPTH or node.get("additionalProperties") is not False:
                return False
            props = {} if props is None else props
            if not isinstance(props, dict) or set(node.get("required") or []) != set(props):
                return False
            counts["properties"] += len(props)
            if not all(ok(v, depth) for v in props.values()):
                return False
        elif "additionalProperties" in node or "required" in node:
            return False
        for key in ("$defs", "definitions"):
            if key in node and not (isinstance(node[key], dict) and all(ok(v, depth) for v in node[key].values())):
                return False
        if "items" in node and not ok(node["items"], depth):
            return False
        any_of = node.get("anyOf")
        return "anyOf" not in node or (isinstance(any_of, list) and bool(any_of) and all(ok(v, depth) for v in any_of))

    return ok(schema, 0) and counts["properties"] <= STRICT_MAX_PROPERTIES and counts["enum"] <= STRICT_MAX_ENUM


def modern_output_format(up: dict) -> dict:
    """An Anthropic request with the deprecated top-level ``output_format`` (which needs a beta header, and not every
    Claude platform takes it) as ``output_config.format``, its place since structured outputs left beta."""
    old = up.get("output_format")
    if not isinstance(old, dict):
        return up
    up = {k: v for k, v in up.items() if k != "output_format"}
    config = up.get("output_config") if isinstance(up.get("output_config"), dict) else {}
    up["output_config"] = {**config, "format": config.get("format") or old}
    return up


def openai_to_anthropic_response(resp: dict, model: str) -> dict:
    choice = (resp.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content: list[dict] = []
    text = text_of(msg.get("content"))
    if text:
        content.append({"type": "text", "text": text})
    refusal = msg.get("refusal") if isinstance(msg.get("refusal"), str) else None
    if refusal:
        content.append({"type": "text", "text": refusal})
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        content.append({"type": "tool_use", "id": tc.get("id") or _id("toolu"), "name": fn.get("name", ""), "input": _loads(fn.get("arguments"))})
    return {
        "id": f"msg_{resp.get('id') or uuid.uuid4().hex}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_o2a(choice.get("finish_reason"), bool(msg.get("tool_calls")), bool(refusal)),
        "stop_sequence": None,
        "usage": anthropic_usage(usage_from_openai(resp.get("usage"))),
    }


class OpenAIToAnthropicStream:
    """Converts OpenAI chat completion chunks into an Anthropic Messages event stream."""

    def __init__(self, model: str):
        self.msg_id = _id("msg")
        self.model = model
        self.started = False
        self.block: int | None = None
        self.block_kind: str | None = None
        self.next_index = 0
        self.tool_blocks: dict[int, int] = {}
        self.tool_ids: dict[int, str | None] = {}  # Chat Completions tool index -> the id of the call now on it
        self.stop: str | None = None  # the Chat Completions finish_reason
        self.refused = False
        self.usage = Usage()
        self.done = False

    def _start(self) -> SSEEvent:
        self.started = True
        return event(
            {
                "type": "message_start",
                "message": {
                    "id": self.msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": self.model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
            "message_start",
        )

    def _close(self) -> list[SSEEvent]:
        if self.block is None:
            return []
        ev = event({"type": "content_block_stop", "index": self.block}, "content_block_stop")
        self.block = None
        self.block_kind = None
        return [ev]

    def _open(self, kind: str, block: dict) -> tuple[list[SSEEvent], int]:
        out = self._close()
        idx = self.next_index
        self.next_index += 1
        self.block, self.block_kind = idx, kind
        out.append(event({"type": "content_block_start", "index": idx, "content_block": block}, "content_block_start"))
        return out, idx

    def feed(self, ev: SSEEvent) -> list[SSEEvent]:
        if ev.data.strip() == "[DONE]":
            return self.finish_events()
        d = ev.json()
        if not d:
            return []
        if self.done:
            return []  # after an error: Anthropic's stream ends with it
        out: list[SSEEvent] = [] if self.started else [self._start()]
        if d.get("error"):
            err = d["error"]
            message = err.get("message") if isinstance(err, dict) else str(err)
            out.append(event({"type": "error", "error": {"type": "api_error", "message": message}}, "error"))
            self.done = True  # nothing follows an error event, so the SDK doesn't take the reply for a whole one
            return out
        if d.get("usage"):
            self.usage = latest_openai_usage(self.usage, d["usage"])
        for ch in d.get("choices") or []:
            delta = ch.get("delta") or {}
            text = delta.get("content")
            if isinstance(delta.get("refusal"), str) and delta["refusal"]:
                text = (text or "") + delta["refusal"]  # Claude says a refusal as text, with stop_reason "refusal"
                self.refused = True
            if text:
                if self.block_kind != "text":
                    opened, _ = self._open("text", {"type": "text", "text": ""})
                    out += opened
                out.append(event({"type": "content_block_delta", "index": self.block, "delta": {"type": "text_delta", "text": text}}, "content_block_delta"))
            for tc in delta.get("tool_calls") or []:
                oi = tc.get("index", 0)
                fn = tc.get("function") or {}
                # Some providers send parallel calls all on index 0, each with its own id: another id is another call.
                if oi not in self.tool_blocks or (tc.get("id") and self.tool_ids.get(oi) and tc["id"] != self.tool_ids[oi]):
                    opened, idx = self._open("tool", {"type": "tool_use", "id": tc.get("id") or _id("toolu"), "name": fn.get("name", ""), "input": {}})
                    out += opened
                    self.tool_blocks[oi] = idx
                    self.tool_ids[oi] = tc.get("id")
                if fn.get("arguments"):
                    out.append(
                        event(
                            {"type": "content_block_delta", "index": self.tool_blocks[oi], "delta": {"type": "input_json_delta", "partial_json": fn["arguments"]}},
                            "content_block_delta",
                        )
                    )
            if ch.get("finish_reason"):
                self.stop = ch["finish_reason"]
        return out

    def finish_events(self) -> list[SSEEvent]:
        if self.done:
            return []
        self.done = True
        out = [] if self.started else [self._start()]
        out += self._close()
        out.append(
            event(
                {"type": "message_delta", "delta": {"stop_reason": stop_o2a(self.stop, bool(self.tool_blocks), self.refused),
                                                    "stop_sequence": None}, "usage": anthropic_usage(self.usage)},
                "message_delta",
            )
        )
        out.append(event({"type": "message_stop"}, "message_stop"))
        return out
