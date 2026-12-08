"""The shape of a request, checked once at the door.

Routing, token estimates, compression and the converters all read a request's messages, parts and tools as objects and
lists. A null or a string where one belongs was an AttributeError somewhere past the door: a 500 for what is the
client's mistake. ``bad_shape`` names the first field that isn't what its API says, for a 400. Only shapes are checked
(what is an object, a list, a string, a whole number), never values: those are the provider's to judge.
"""

from __future__ import annotations

from typing import Any


def json_kind(value: Any) -> str:
    """What a JSON value is, in words for an error message."""
    return {type(None): "null", bool: "a boolean", int: "a number", float: "a number", str: "a string", list: "an array",
            dict: "an object"}.get(type(value), type(value).__name__)


def _whole(value: Any) -> bool:
    return not isinstance(value, bool) and (isinstance(value, int) or (isinstance(value, float) and value.is_integer()))


def _object(value: Any, where: str, what: str = "an object") -> str | None:
    return None if isinstance(value, dict) else f"'{where}' must be {what}, not {json_kind(value)}"


def _objects(value: Any, where: str, each: str = "an object") -> str | None:
    """None, or a list of objects."""
    if value is None:
        return None
    if not isinstance(value, list):
        return f"'{where}' must be an array, not {json_kind(value)}"
    for i, item in enumerate(value):
        if not isinstance(item, dict):
            return f"'{where}[{i}]' must be {each}, not {json_kind(item)}"
    return None


def _strings(value: Any, where: str, single: bool) -> str | None:
    """None, a list of strings, or (``single``) one string."""
    if value is None or (single and isinstance(value, str)):
        return None
    what = "a string or an array of strings" if single else "an array of strings"
    if not isinstance(value, list):
        return f"'{where}' must be {what}, not {json_kind(value)}"
    for i, item in enumerate(value):
        if not isinstance(item, str):
            return f"'{where}[{i}]' must be a string, not {json_kind(item)}"
    return None


def _optional_object(body: dict, name: str) -> str | None:
    return None if body.get(name) is None else _object(body[name], name)


def _tokens(body: dict, names: tuple[str, ...]) -> str | None:
    for name in names:
        if body.get(name) is not None and not _whole(body[name]):
            return f"'{name}' must be a whole number, not {json_kind(body[name])}"
    return None


def _content(content: Any, where: str) -> str | None:
    if content is None or isinstance(content, str):
        return None
    if not isinstance(content, list):
        return f"'{where}' must be a string or an array of content parts, not {json_kind(content)}"
    return _objects(content, where, "an object (a content part)")


def _chat(body: dict) -> str | None:
    for i, m in enumerate(body["messages"]):
        where = f"messages[{i}]"
        if (bad := _object(m, where, "an object (a message)")) or (bad := _content(m.get("content"), f"{where}.content")):
            return bad
        if bad := _objects(m.get("tool_calls"), f"{where}.tool_calls", "an object (a tool call)"):
            return bad
        for j, call in enumerate(m.get("tool_calls") or []):
            if call.get("function") is not None and (bad := _object(call["function"], f"{where}.tool_calls[{j}].function")):
                return bad
    if bad := _objects(body.get("tools"), "tools", "an object (a tool)"):
        return bad
    for i, tool in enumerate(body.get("tools") or []):
        if tool.get("function") is not None and (bad := _object(tool["function"], f"tools[{i}].function")):
            return bad
    rf = body.get("response_format")
    if rf is not None:
        if bad := _object(rf, "response_format"):
            return bad
        if rf.get("json_schema") is not None and (bad := _object(rf["json_schema"], "response_format.json_schema")):
            return bad
    return (_strings(body.get("stop"), "stop", single=True) or _optional_object(body, "stream_options") or _optional_object(body, "metadata")
            or _tokens(body, ("max_tokens", "max_completion_tokens")))


def _messages(body: dict) -> str | None:
    for i, m in enumerate(body["messages"]):
        where = f"messages[{i}]"
        if (bad := _object(m, where, "an object (a message)")) or (bad := _content(m.get("content"), f"{where}.content")):
            return bad
        for j, block in enumerate(m["content"] if isinstance(m.get("content"), list) else []):
            at = f"{where}.content[{j}]"
            if block.get("type") == "tool_result" and (bad := _content(block.get("content"), f"{at}.content")):
                return bad
            if block.get("type") in ("image", "document") and block.get("source") is not None and (bad := _object(block["source"], f"{at}.source")):
                return bad
    system = body.get("system")
    if system is not None and not isinstance(system, str):
        if not isinstance(system, list):
            return f"'system' must be a string or an array of text blocks, not {json_kind(system)}"
        if bad := _objects(system, "system", "an object (a text block)"):
            return bad
    return (_objects(body.get("tools"), "tools", "an object (a tool)") or _strings(body.get("stop_sequences"), "stop_sequences", single=False)
            or _optional_object(body, "thinking") or _optional_object(body, "metadata") or _optional_object(body, "tool_choice")
            or _tokens(body, ("max_tokens",)))


def bad_shape(body: Any, fmt: str) -> str | None:
    """What to tell a client whose request (Chat Completions for ``openai``, Messages for ``anthropic``) has a field of
    the wrong shape, or None. The body is already known to be an object with a ``messages`` list."""
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        return None
    return _messages(body) if fmt == "anthropic" else _chat(body)
