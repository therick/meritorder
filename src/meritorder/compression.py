"""Compression of large tool outputs (docs/guides/caching-and-sessions.md).

Rules:
* Only tool results, only when they're large. Never user or assistant text.
* The rules here are deterministic: the same input always produces the same output, so applying them
  to every tool result in the history on every turn keeps the prompt prefix byte-stable and provider
  caches keep hitting. Nothing is stored.
* Model-based compression (LLMLingua-2, compressor.py) runs on top of the rules. A model isn't
  deterministic across versions, so each result is compressed once and what to drop is kept in the
  shared store by content hash; this module applies it the same way on every turn.
* Changing the settings mid-session changes the history once (one cache miss).
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import BaseModel, Field

from .tokens import text_tokens

# Linear time on hostile input (these run on the event loop): an OSC sequence stops at the next ESC, and
# trailing whitespace is stripped per line rather than with a backtracking regex.
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_BLANKS = re.compile(r"\n{3,}")

# A line that reports a failure, in the output of test runners, compilers, linters and services. Bounded repeats only, so
# it stays linear. Names such as test_error_handling don't match, and neither do counts of nothing ("0 failed").
_FAILURE = re.compile(
    r"\b(?:FAILED|FAIL|FATAL|ERROR|CRITICAL|PANIC)\b"
    r"|\b(?:error|fatal|panic)(?:\[\w{1,20}\]| \w{1,20})?:"  # error: / error[E0308]: / error TS2304:
    r"|(?:Error|Exception)(?: \[\w{1,40}\])?:"  # AssertionError: / Error [ERR_X]:
    r"|\bpanicked at\b|Traceback \(most recent call last\)"
    r"|\d:\d{1,6}\s{1,8}error\b"  # eslint: 12:5  error  message
    r"|^E {2,8}\S|^\s{0,16}(?:not ok \d|[\u2717\u2718\u2715\u2716\u274c\u00d7] )", re.M)
FAILURE_SHARE = 0.25  # of max_chars, at most, for the failures in what a cut leaves out
FAILURE_BEFORE, FAILURE_AFTER = 2, 6  # lines kept around one: the source line above, the message and location below
FAILURE_LINE = 500  # characters kept of one such line
MARKER = 80  # about what a "[... omitted ...]" line takes

# Tools whose output an agent quotes back exactly (to edit a file it read): neither the rules nor a model change
# their results, by a character. Claude Code's Read prints line numbers, which the model's guard keeps anyway; the
# rules would still take a file's trailing spaces and its runs of blank lines, so these are left out of both.
SKIP_TOOLS = ["read", "read_file", "readfile", "view", "view_file", "open_file", "notebookread", "str_replace_based_edit_tool"]


class ModelCompressionConfig(BaseModel):
    """Model-based compression (LLMLingua-2) of tool results, on top of the rules. Needs the compressor service
    (the top-level ``compressor`` section). Only prose is sent: code, paths, identifiers, numbers, error lines,
    tables and JSON stay as they are (compressor.py)."""

    enabled: bool = False
    rate: float = Field(default=0.5, gt=0, lt=1)  # share of the prose's tokens to keep (llmlingua's own default)
    min_chars: int = Field(default=4000, ge=0)  # tool results shorter than this (after the rules) aren't sent to the model
    # A new tool result that isn't compressed by then goes uncompressed, and stays that way on every later turn.
    deadline_ms: int = Field(default=1000, gt=0)
    # Results of these tools are left exactly as they came, by the rules too (glob patterns, any case).
    skip_tools: list[str] = SKIP_TOOLS

    def skips(self, tool: str | None) -> bool:
        name = (tool or "").lower()
        return bool(name) and any(fnmatch.fnmatchcase(name, p.lower()) for p in self.skip_tools)


class CompressionConfig(BaseModel):
    enabled: bool = False  # the deterministic rules below
    min_chars: int = 4000  # leave anything shorter alone
    max_chars: int = 24000  # beyond this, keep the head and tail
    head_fraction: float = 0.6
    model: ModelCompressionConfig = ModelCompressionConfig()
    # The share of sessions sent uncompressed, by every method, to compare with the rest (decision 116, compression_trial.py).
    # 0: no comparison. Drawn at random by session, so it stays the same on every turn and every gateway.
    holdout: float = Field(default=0.0, ge=0, le=0.5)

    @property
    def on(self) -> bool:
        """Whether any method is on: there's something to hold sessions out of."""
        return self.enabled or self.model.enabled


# The arm of a session in the comparison, and the share held out when the request came: ledger tags only the gateway sets.
ARM_TAG, SHARE_TAG = "compression_arm", "compression_holdout"
COMPRESSED, HELD_OUT = "compressed", "held_out"
OFF = CompressionConfig()


def draw_arm(team: str, session: str, share: float) -> str:
    """A session's arm, from a hash of its key: random over sessions, the same on every turn and gateway, nothing stored.
    A larger share only moves sessions from compressed to held out."""
    u = int.from_bytes(hashlib.sha256(f"compression-holdout:{team}:{session}".encode("utf-8", "surrogatepass")).digest()[:8]) / 2**64
    return HELD_OUT if u < share else COMPRESSED


@dataclass
class Result:
    """What compression took out of one request, split into the newest messages and older history, and by method."""

    removed_chars_new: int = 0  # by the rules, from tool results since the last assistant message (billed as fresh input)
    removed_chars_history: int = 0  # by the rules, from earlier tool results (would mostly be cache reads)
    removed_tokens_new: int = 0  # the same, as estimated tokens (meritorder.tokens)
    removed_tokens_history: int = 0
    model_chars_new: int = 0  # by model-based compression, on top of the rules
    model_chars_history: int = 0
    model_tokens_new: int = 0
    model_tokens_history: int = 0

    @property
    def removed_tokens(self) -> int:
        """Every token compression took out, by either method: what the upstream prompt is smaller by."""
        return self.removed_tokens_new + self.removed_tokens_history + self.model_tokens_new + self.model_tokens_history

    @property
    def method(self) -> str | None:
        """How the request was compressed, for the ledger's ``compression`` tag: model when the model removed anything."""
        if self.model_chars_new or self.model_chars_history:
            return "model"
        if self.removed_chars_new or self.removed_chars_history:
            return "rules"
        return None

    def add(self, newest: bool, chars: int, tokens: float, model: bool = False) -> None:
        if model:
            if newest:
                self.model_chars_new += chars
                self.model_tokens_new += round(tokens)
            else:
                self.model_chars_history += chars
                self.model_tokens_history += round(tokens)
        elif newest:
            self.removed_chars_new += chars
            self.removed_tokens_new += round(tokens)
        else:
            self.removed_chars_history += chars
            self.removed_tokens_history += round(tokens)


# The rules are deterministic and an agent resends its history every turn, so each long result's output is kept per
# process (about 0.15 ms saved per 10 KB result and turn), by the text and the settings that shaped it.
REMEMBERED_CHARS = 16_000_000  # how much text (in and out) is kept; the oldest goes first
_remembered: dict[tuple[str, int, int, float], str] = {}
_remembered_chars = 0


def compress_text(text: str, cfg: CompressionConfig) -> str:
    global _remembered_chars
    if len(text) < cfg.min_chars:
        return text
    key = (text, cfg.min_chars, cfg.max_chars, cfg.head_fraction)
    out = _remembered.get(key)
    if out is None:
        out = _remembered[key] = _apply_rules(text, cfg)
        _remembered_chars += len(text) + len(out)
        while _remembered_chars > REMEMBERED_CHARS and _remembered:
            oldest = next(iter(_remembered))
            _remembered_chars -= len(oldest[0]) + len(_remembered.pop(oldest))
    return out


def _apply_rules(text: str, cfg: CompressionConfig) -> str:
    out = _ANSI.sub("", text)
    out = "\n".join(line.rstrip(" \t") for line in out.split("\n"))
    out = _BLANKS.sub("\n\n", out)
    # Collapse runs of identical lines (progress bars, repeated log lines).
    lines = out.split("\n")
    collapsed: list[str] = []
    i = 0
    while i < len(lines):
        j = i
        while j + 1 < len(lines) and lines[j + 1] == lines[i]:
            j += 1
        run = j - i + 1
        collapsed.append(lines[i] if run < 3 else f"{lines[i]}\n[previous line repeated {run - 1} more times]")
        i = j + 1
    out = "\n".join(collapsed)
    return out if len(out) <= cfg.max_chars else _cut(out, cfg)


def _marker(omitted: str) -> str:
    return f"\n[... {omitted.count(chr(10)) + 1} lines, {len(omitted)} characters omitted by Merit Order ...]\n"


def _cut(text: str, cfg: CompressionConfig) -> str:
    """The head and tail of a text over ``max_chars``, and between them the first failures the cut would have lost."""
    head = int(cfg.max_chars * cfg.head_fraction)
    end = len(text) - (cfg.max_chars - head)
    keep: set[int] = set()
    if _FAILURE.search(text, head, end):
        budget = int(cfg.max_chars * FAILURE_SHARE)  # taken from the head and the tail
        near = int((cfg.max_chars - budget) * cfg.head_fraction)
        far = len(text) - (cfg.max_chars - budget - near)
        lines = text[near:far].split("\n")  # the first and last are the rest of a line the head or tail has part of
        keep = _failure_lines(lines, budget)
    if not keep:
        return text[:head] + _marker(text[head:end]) + text[end:]
    out, i = [text[:near]], 0
    while i < len(lines):
        j = i
        while j < len(lines) and (j in keep) == (i in keep):
            j += 1
        out.append("\n".join(map(_clip, lines[i:j])) if i in keep else _marker("\n".join(lines[i:j])))
        i = j
    return "".join(out) + text[far:]


def _clip(line: str) -> str:
    return line if len(line) <= FAILURE_LINE else f"{line[:FAILURE_LINE]} [... {len(line) - FAILURE_LINE} characters omitted by Merit Order ...]"


def _failure_lines(lines: list[str], budget: int) -> set[int]:
    """The lines that report a failure and the few around each, from the first on, while they fit in ``budget``."""
    keep: set[int] = set()
    for i, line in enumerate(lines):
        if _FAILURE.search(line[:FAILURE_LINE]) is None:
            continue
        new = [n for n in range(max(i - FAILURE_BEFORE, 0), min(i + FAILURE_AFTER + 1, len(lines))) if n not in keep]
        budget -= sum(len(_clip(lines[n])) + 1 for n in new)
        if new and new[0] - 1 not in keep:
            budget -= MARKER  # what was left out before it is marked
        if budget < 0:
            break
        keep.update(new)
    return keep


# ------------------------------------------------------------------ walking a request's tool results

TextFn = Callable[[str, bool, str | None], str]  # (text, in the newest messages, tool name) -> new text


def newest_from(messages: list) -> int:
    """Index of the first message after the last assistant message: what's new on this turn (several tool results
    after parallel tool calls, in either format). Everything before it was sent on an earlier turn."""
    for i in range(len(messages) - 1, -1, -1):
        if isinstance(messages[i], dict) and messages[i].get("role") == "assistant":
            return i + 1
    return 0


def tool_names(messages: list, fmt: str) -> dict[str, str]:
    """Tool call id -> the tool's name, from the assistant messages that made the calls."""
    out: dict[str, str] = {}
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        if fmt == "openai":
            for call in m.get("tool_calls") or []:
                if isinstance(call, dict) and call.get("id"):
                    out[str(call["id"])] = str((call.get("function") or {}).get("name") or "")
        elif isinstance(m.get("content"), list):
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id"):
                    out[str(b["id"])] = str(b.get("name") or "")
    return out


def _map_value(value, fn: Callable[[str], str]) -> tuple[object, bool]:
    """Apply ``fn`` to a tool result's content (a string or a list of text blocks)."""
    if isinstance(value, str):
        new = fn(value)
        return new, new != value
    if isinstance(value, list):
        changed = False
        out = []
        for block in value:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                new = fn(block["text"])
                if new != block["text"]:
                    block, changed = {**block, "text": new}, True
            out.append(block)
        return out, changed
    return value, False


def map_tool_results(body: dict, fmt: str, fn: TextFn) -> dict:
    """The body with ``fn`` applied to the text of every tool result, shallow-copied where something changed. User
    and assistant text never reach ``fn``."""
    messages = body.get("messages") or []
    first_new = newest_from(messages)
    names = tool_names(messages, fmt)
    new_messages = []
    any_change = False
    for idx, m in enumerate(messages):
        changed = m
        newest = idx >= first_new
        if fmt == "openai" and isinstance(m, dict) and m.get("role") == "tool":
            tool = names.get(str(m.get("tool_call_id")))
            content, did = _map_value(m.get("content"), lambda t: fn(t, newest, tool))
            if did:
                changed = {**m, "content": content}
        elif fmt == "anthropic" and isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), list):
            blocks = []
            did_any = False
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    tool = names.get(str(b.get("tool_use_id")))
                    content, did = _map_value(b.get("content"), lambda t: fn(t, newest, tool))
                    if did:
                        b, did_any = {**b, "content": content}, True
                blocks.append(b)
            if did_any:
                changed = {**m, "content": blocks}
        any_change = any_change or changed is not m
        new_messages.append(changed)
    return {**body, "messages": new_messages} if any_change else body


class _Rules:
    """The rules for one request, remembering each text's output (a request is walked twice with model compression)."""

    def __init__(self, cfg: CompressionConfig) -> None:
        self.cfg = cfg
        self.seen: dict[str, str] = {}

    def __call__(self, text: str, tool: str | None = None) -> str:
        if not self.cfg.enabled or self.cfg.model.skips(tool):
            return text  # a skipped tool's result (a file the agent read) goes as it is: no rule touches it
        out = self.seen.get(text)
        if out is None:
            out = self.seen[text] = compress_text(text, self.cfg)
        return out


def model_candidates(body: dict, fmt: str, cfg: CompressionConfig) -> tuple[list[tuple[str, bool]], _Rules]:
    """Tool results model-based compression may take (after the rules): (text, new on this turn). A text that also
    appears earlier in the history counts as old, since it was sent before as it is."""
    rules = _Rules(cfg)
    found: dict[str, bool] = {}
    if not cfg.model.enabled:
        return [], rules

    def see(text: str, newest: bool, tool: str | None) -> str:
        out = rules(text, tool)
        if len(out) >= cfg.model.min_chars and not cfg.model.skips(tool):
            found[out] = found.get(out, True) and newest
        return text

    map_tool_results(body, fmt, see)
    return list(found.items()), rules


def compress_tool_results(body: dict, fmt: str, cfg: CompressionConfig, compressed: dict[str, str] | None = None,
                          rules: _Rules | None = None) -> tuple[dict, Result]:
    """Returns a (shallow-copied where changed) body with large tool results compressed: by the rules when they're on,
    then, for texts in ``compressed`` (post-rules text -> what model-based compression made of it), by the model."""
    result = Result()
    if not cfg.enabled and not compressed:
        return body, result
    rules = rules or _Rules(cfg)

    def shrink(text: str, newest: bool, tool: str | None) -> str:
        out = rules(text, tool)
        if out != text:
            result.add(newest, len(text) - len(out), text_tokens(text) - text_tokens(out))
        if compressed and not cfg.model.skips(tool) and len(out) >= cfg.model.min_chars:
            model_out = compressed.get(out)
            if model_out is not None and model_out != out:
                result.add(newest, len(out) - len(model_out), text_tokens(out) - text_tokens(model_out), model=True)
                out = model_out
        return out

    return map_tool_results(body, fmt, shrink), result
