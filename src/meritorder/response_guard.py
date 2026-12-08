"""What a model's answer does, read before the client gets it (decision 80, docs/06-auth-and-spend.md#tool-calls-in-answers).

Request screening (screening.py) sees an agent's tool calls only on its next request, after the agent has run them. This
reads the answer itself, in the backend's format, before it's translated for the client:

* **Risky tool calls** (``teams[].screening.tool_calls``): a call the screening rules mark as risky (a download piped to a
  shell, an upload, a DNS lookup with command substitution, reading credential files, writing agent or shell
  configuration, a key in its arguments) is held back and replaced with a short text saying so. ``after_untrusted``
  does it only once the session has read untrusted content (the shape of a prompt injection: text the agent read telling
  it what to do); ``always`` for every such call; ``off`` never. With nothing left to call, the answer ends as a normal
  turn (``end_turn`` / ``stop``), so the agent stops and the person sees why.
* **Secrets the model writes**: counted by kind in its text and tool calls (``screen_response`` tag), never changed.

Streams: a tool call is held until it's complete (Anthropic: its content block's stop; Chat Completions: the chunk with
the finish reason), then let through as it came, or replaced. Text streams through as it comes. Only the held call
waits, and only for its own arguments.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from .formats.sse import SSEEvent, event
from .redact import redact_text
from .screening import risky_call

TEXT_SCANNED = 200_000  # characters of an answer's text and tool arguments scanned for secrets


def notice(name: str, kinds: list[str], untrusted: bool) -> str:
    why = ", ".join(kinds)
    after = " after this conversation read untrusted content (a web page, a search result or a document)" if untrusted else ""
    return (f"[Merit Order held back a call to the tool `{name}` ({why}){after}: this organization's policy doesn't let a model "
            f"make that call. If it's wanted, the person can run it themselves.]")


class Guard:
    """One answer's guard. ``policy``: off, after_untrusted or always; ``untrusted``: the session has read untrusted
    content."""

    def __init__(self, fmt: str, policy: str, untrusted: bool) -> None:
        self.fmt = fmt
        self.block = policy == "always" or (policy == "after_untrusted" and untrusted)
        self.untrusted = untrusted
        self.blocked: list[str] = []  # kinds of every call held back
        self.secrets: Counter = Counter()
        self.text_len = 0
        self.released = 0
        # Anthropic: the tool_use block being held (index -> its events, name, arguments so far)
        self.held: dict[int, dict] = {}
        # Chat Completions: the chunks from the first tool call on, and each call as it's assembled
        self.chunks: list[dict] = []
        self.calls: dict[tuple[int, int], dict] = {}  # by (index, which call on that index)
        self.at: dict[int, tuple[int, int]] = {}  # index -> the call its chunks are adding to
        self.holding = False

    # -------------------------------------------------------------- what's found

    def _scan(self, text: str) -> None:
        if text and self.text_len < TEXT_SCANNED:
            text = text[: TEXT_SCANNED - self.text_len]
            self.text_len += len(text)
            redact_text(text, self.secrets)

    def _verdict(self, name: str, raw: str) -> list[str]:
        try:
            args = json.loads(raw) if raw.strip() else {}
        except ValueError:
            args = {"input": raw}
        if not isinstance(args, dict):
            args = {"input": raw}
        self._scan(raw)
        kinds = risky_call(name.lower(), args)
        return kinds if self.block else []

    def tags(self) -> dict[str, str]:
        out = {}
        if self.blocked:
            out["screen_blocked"] = "+".join(sorted(set(self.blocked)))
        if self.secrets:
            out["screen_response"] = "+".join(f"secret_{k}" for k in sorted(self.secrets))
        return out

    # -------------------------------------------------------------- streams

    def feed(self, ev: SSEEvent) -> list[SSEEvent]:
        d = ev.json()
        if d is None:
            if self.fmt == "openai" and ev.data.strip() == "[DONE]" and self.holding:
                return [*self._release_openai(), ev]
            return [ev]
        return self._anthropic(ev, d) if self.fmt == "anthropic" else self._openai(ev, d)

    def finish(self) -> list[SSEEvent]:
        """Whatever is still held when the stream ends (a stream cut short): let through as it came."""
        out: list[SSEEvent] = []
        for h in self.held.values():
            out += h["events"] if self.block else []
        self.held = {}
        if self.holding:
            out += [event(c) for c in self.chunks]
            self.chunks, self.holding = [], False
        return out

    def _anthropic(self, ev: SSEEvent, d: dict) -> list[SSEEvent]:
        t = d.get("type")
        idx = d.get("index")
        if t == "content_block_start" and (d.get("content_block") or {}).get("type") == "tool_use":
            self.held[idx] = {"events": [ev], "name": str(d["content_block"].get("name") or ""), "json": "", "start": d}
            return [] if self.block else [ev]  # held only when it may be replaced; otherwise only read
        if idx in self.held and t == "content_block_delta":
            h = self.held[idx]
            h["json"] += str((d.get("delta") or {}).get("partial_json") or "")
            if not self.block:
                return [ev]
            h["events"].append(ev)
            return []
        if idx in self.held and t == "content_block_stop":
            h = self.held.pop(idx)
            pre = h["start"]["content_block"].get("input")
            raw = h["json"] or (json.dumps(pre) if isinstance(pre, dict) and pre else "")
            kinds = self._verdict(h["name"], raw)
            if not self.block:
                return [ev]
            if not kinds:
                self.released += 1
                return [*h["events"], ev]
            self.blocked += kinds
            text = notice(h["name"], kinds, self.untrusted)
            return [event({"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}}, "content_block_start"),
                    event({"type": "content_block_delta", "index": idx, "delta": {"type": "text_delta", "text": text}}, "content_block_delta"),
                    ev]
        if t == "content_block_delta":
            self._scan(str((d.get("delta") or {}).get("text") or ""))
        if t == "message_delta" and self.blocked and not self.released and (d.get("delta") or {}).get("stop_reason") == "tool_use":
            d = {**d, "delta": {**d["delta"], "stop_reason": "end_turn"}}
            return [event(d, ev.event)]
        return [ev]

    def _openai(self, ev: SSEEvent, d: dict) -> list[SSEEvent]:
        choices = d.get("choices") or []
        delta = (choices[0].get("delta") or {}) if choices else {}
        if delta.get("tool_calls") or self.holding or self.calls:
            self.holding = self.block
            if self.block:
                self.chunks.append(d)
            for tc in delta.get("tool_calls") or []:
                i = int(tc.get("index") or 0)
                key = self.at.get(i, (i, 0))
                if tc.get("id") and (self.calls.get(key) or {}).get("id") not in (None, tc["id"]):
                    # Some providers send parallel calls all on index 0, each with its own id: another id is another call
                    # (as formats/assemble.py reads them), judged on its own name and arguments.
                    key = (i, key[1] + 1)
                self.at[i] = key
                c = self.calls.setdefault(key, {"id": None, "name": "", "args": ""})
                c["id"] = tc.get("id") or c["id"]
                fn = tc.get("function") or {}
                c["name"] += str(fn.get("name") or "")
                c["args"] += str(fn.get("arguments") or "")
            if choices and choices[0].get("finish_reason"):
                if not self.block:
                    for c in self.calls.values():
                        self._verdict(c["name"], c["args"])  # read for secrets only
                    self.calls, self.at = {}, {}
                    return [ev]
                return self._release_openai()
            return [] if self.block else [ev]
        if delta.get("content"):
            self._scan(str(delta["content"]))
        return [ev]

    def _release_openai(self) -> list[SSEEvent]:
        chunks, calls = self.chunks, self.calls
        self.chunks, self.calls, self.at, self.holding = [], {}, {}, False
        verdicts = {i: self._verdict(c["name"], c["args"]) for i, c in calls.items()}
        if not any(verdicts.values()):
            self.released += len(calls)
            return [event(c) for c in chunks]
        head = {k: v for k, v in chunks[0].items() if k not in ("choices", "usage")}
        content = "".join(str(((c.get("choices") or [{}])[0].get("delta") or {}).get("content") or "") for c in chunks)
        notes = []
        kept = []
        for i, c in sorted(calls.items()):
            if verdicts[i]:
                self.blocked += verdicts[i]
                notes.append(notice(c["name"], verdicts[i], self.untrusted))
            else:
                kept.append(c)
        self.released += len(kept)
        out = [event({**head, "choices": [{"index": 0, "delta": {"content": (content + "\n" if content else "") + "\n".join(notes)}, "finish_reason": None}]})]
        if kept:
            out.append(event({**head, "choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": n, "id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["args"]}} for n, c in enumerate(kept)]},
                "finish_reason": None}]}))
        last = chunks[-1]
        finish = (last.get("choices") or [{}])[0].get("finish_reason")
        if finish:
            reason = "tool_calls" if kept else "stop"
            out.append(event({**head, **({"usage": last["usage"]} if last.get("usage") else {}),
                              "choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}))
        return out

    # -------------------------------------------------------------- whole answers

    def answer(self, data: dict) -> dict:
        """A complete (non-streamed) answer, with its risky calls replaced."""
        if self.fmt == "anthropic":
            content = data.get("content")
            if not isinstance(content, list):
                return data
            out = []
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    kinds = self._verdict(str(b.get("name") or ""), json.dumps(b.get("input") or {}))
                    if kinds:
                        self.blocked += kinds
                        out.append({"type": "text", "text": notice(str(b.get("name") or ""), kinds, self.untrusted)})
                        continue
                    self.released += 1
                elif isinstance(b, dict) and b.get("type") == "text":
                    self._scan(str(b.get("text") or ""))
                out.append(b)
            if not self.blocked:
                return data
            data = {**data, "content": out}
            if not self.released and data.get("stop_reason") == "tool_use":
                data["stop_reason"] = "end_turn"
            return data
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return data
        msg: dict[str, Any] = choices[0].get("message") or {}
        self._scan(str(msg.get("content") or ""))
        calls = msg.get("tool_calls") or []
        kept, notes = [], []
        for tc in calls:
            fn = tc.get("function") or {}
            kinds = self._verdict(str(fn.get("name") or ""), str(fn.get("arguments") or ""))
            if kinds:
                self.blocked += kinds
                notes.append(notice(str(fn.get("name") or ""), kinds, self.untrusted))
            else:
                kept.append(tc)
        if not notes:
            return data
        self.released += len(kept)
        msg = {**msg, "content": "\n".join([*([msg["content"]] if msg.get("content") else []), *notes])}
        if kept:
            msg["tool_calls"] = kept
        else:
            msg.pop("tool_calls", None)
        choice = {**choices[0], "message": msg}
        if not kept and choice.get("finish_reason") == "tool_calls":
            choice["finish_reason"] = "stop"
        return {**data, "choices": [choice, *choices[1:]]}
