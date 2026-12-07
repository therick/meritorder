"""Images in a chat: a chat request that asks for an image gets one back, in the client's own format (decision 89).

A request goes this way when its model is an image model (``nano-banana``, ``gpt-image``, ``flux``, the ``image`` tier),
or when it asks for an image (OpenAI's ``modalities: ["image", ...]``) without naming a chat model. It's made through
the same path as ``/v1/images`` (images.py, media.py): the same models, prices, standard options and checks, budgets,
data policy and ledger, so any image model works in a chat, image-only ones (GPT Image, FLUX) included.

From the conversation: the prompt is the latest user message's text; the images to change are the ones in that message,
or else the last image the assistant returned, so a thread can keep refining one picture ("now make the sky purple").
With none, it's a new image. ``image_config`` in the request takes the images API's options (``size``, ``quality``,
``aspect_ratio``, ``output_format``, ``n``, ...).

The reply, streamed or not:

* OpenAI Chat Completions: ``message.images`` (``[{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}]``,
  as OpenRouter and LiteLLM return a model's images), with ``content`` empty;
* Anthropic Messages: ``image`` content blocks (base64);
* the Responses API: ``image_generation_call`` output items with the image in ``result``, as OpenAI's image tool returns.
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from typing import Any

from fastapi.responses import JSONResponse, Response, StreamingResponse

from .media import MediaError, Outcome

IMAGE_CONFIG = {"n", "size", "quality", "background", "output_format", "output_compression", "moderation", "style", "aspect_ratio",
                "resolution", "seed", "provider_options"}
_MAGIC = ((b"\x89PNG", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"RIFF", "image/webp"), (b"GIF8", "image/gif"), (b"<svg", "image/svg+xml"))


def target(gw, body: dict) -> str | None:
    """The image model (or tier) a chat request goes to, or None for an ordinary chat request."""
    name = str(body.get("model") or "")
    model = gw.cfg.model(name) if name else None
    if model is not None and model.kind == "image":
        return name
    mods = body.get("modalities")
    wants = isinstance(mods, list) and "image" in mods
    if not wants:
        return None
    if model is not None and model.kind == "chat" and name != gw.cfg.routing.auto_model and gw.cfg.tier(name) is None:
        raise MediaError(400, f"'{name}' doesn't make images: name an image model, or leave the model out (the image tier, the "
                              "cheapest); /v1/capabilities lists them under image_route")
    return "image"


# ------------------------------------------------------------------------------------------------ from the conversation

def _image_urls(content: Any) -> list[str]:
    """The images in a message's content, any client format, as URLs (data URIs or http)."""
    out: list[str] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        t = part.get("type")
        if t in ("image_url", "input_image"):
            url = part.get("image_url")
            url = url.get("url") if isinstance(url, dict) else url
            if isinstance(url, str) and url:
                out.append(url)
        elif t == "image":
            src = part.get("source") or {}
            if src.get("type") == "base64" and src.get("data"):
                out.append(f"data:{src.get('media_type') or 'image/png'};base64,{src['data']}")
            elif src.get("type") == "url" and src.get("url"):
                out.append(str(src["url"]))
    return out


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(str(p.get("text") or "") for p in content or [] if isinstance(p, dict) and p.get("type") in ("text", "input_text")).strip()


def image_request(body: dict) -> tuple[dict, bool]:
    """(an images API request, whether it's an edit) from a chat request."""
    messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
    last_user = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    if last_user is None:
        raise MediaError(400, "there's no user message to make an image from")
    prompt = _text(last_user.get("content"))
    if not prompt:
        raise MediaError(400, "the latest user message has no text: say what to make or change")
    images = _image_urls(last_user.get("content"))
    if not images:  # the last image the assistant returned: refine it
        for m in reversed(messages[: messages.index(last_user)]):
            if m.get("role") != "assistant":
                continue
            found = _image_urls(m.get("content")) + [i.get("image_url", {}).get("url") for i in m.get("images") or []
                                                      if isinstance(i, dict) and isinstance(i.get("image_url"), dict)]
            found = [f for f in found if f]
            if found:
                images = found[-1:]
                break
    config = body.get("image_config") or {}
    if not isinstance(config, dict):
        raise MediaError(400, "'image_config' must be an object of the images API's options (size, quality, n, ...)")
    unknown = sorted(set(config) - IMAGE_CONFIG)
    if unknown:
        raise MediaError(400, f"unknown image_config option{'s' if len(unknown) > 1 else ''}: {', '.join(unknown)}")
    req: dict = {"prompt": prompt, **config}
    if images:
        req["images"] = [{"image_url": u} for u in images]  # more than an edit takes (16) is refused, not cut (images.check)
    return req, bool(images)


# ------------------------------------------------------------------------------------------------ the reply

def media_type(b64: str) -> str:
    head = base64.b64decode(b64[:32] + "=" * (-len(b64[:32]) % 4), validate=False)
    return next((m for magic, m in _MAGIC if head.startswith(magic)), "image/png")


def chat_reply(images: list[str], model: str, usage: dict, fmt: str, wire: str) -> dict:
    created, rid = int(time.time()), uuid.uuid4().hex[:24]
    tin, tout = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0), int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    if fmt == "anthropic":
        return {"id": f"msg_{rid}", "type": "message", "role": "assistant", "model": model, "stop_reason": "end_turn", "stop_sequence": None,
                "content": [{"type": "image", "source": {"type": "base64", "media_type": media_type(b), "data": b}} for b in images],
                "usage": {"input_tokens": tin, "output_tokens": tout}}
    if wire == "responses":
        return {"id": f"resp_{rid}", "object": "response", "created_at": created, "status": "completed", "model": model,
                "output": [{"type": "image_generation_call", "id": f"ig_{rid}_{i}", "status": "completed", "result": b,
                            "output_format": media_type(b).split("/")[1].replace("svg+xml", "svg")} for i, b in enumerate(images)],
                "usage": {"input_tokens": tin, "output_tokens": tout, "total_tokens": tin + tout}}
    return {"id": f"chatcmpl-{rid}", "object": "chat.completion", "created": created, "model": model,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": "",
                "images": [{"type": "image_url", "image_url": {"url": f"data:{media_type(b)};base64,{b}"}} for b in images]}}],
            "usage": {"prompt_tokens": tin, "completion_tokens": tout, "total_tokens": tin + tout}}


def _sse(events: list[tuple[str | None, dict | str]]) -> bytes:
    out = []
    for name, data in events:
        payload = data if isinstance(data, str) else json.dumps(data)
        out.append((f"event: {name}\n" if name else "") + f"data: {payload}\n\n")
    return "".join(out).encode()


def stream_of(reply: dict, fmt: str, wire: str) -> bytes:
    """The whole reply as the client's stream: one event per image, then the end."""
    if fmt == "anthropic":
        start = {**reply, "content": [], "stop_reason": None}
        events: list = [("message_start", {"type": "message_start", "message": start})]
        for i, block in enumerate(reply["content"]):
            events += [("content_block_start", {"type": "content_block_start", "index": i, "content_block": block}),
                       ("content_block_stop", {"type": "content_block_stop", "index": i})]
        events += [("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                      "usage": {"output_tokens": reply["usage"]["output_tokens"]}}),
                   ("message_stop", {"type": "message_stop"})]
        return _sse(events)
    if wire == "responses":
        events = [("response.created", {"type": "response.created", "response": {**reply, "status": "in_progress", "output": []}})]
        for i, item in enumerate(reply["output"]):
            events += [("response.output_item.added", {"type": "response.output_item.added", "output_index": i,
                                                       "item": {**item, "status": "in_progress", "result": None}}),
                       ("response.output_item.done", {"type": "response.output_item.done", "output_index": i, "item": item})]
        events.append(("response.completed", {"type": "response.completed", "response": reply}))
        return _sse(events)
    msg = reply["choices"][0]["message"]
    base = {k: reply[k] for k in ("id", "object", "created", "model")} | {"object": "chat.completion.chunk"}
    return _sse([(None, {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "", "images": msg["images"]},
                                               "finish_reason": None}]}),
                 (None, {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": reply["usage"]}),
                 (None, "[DONE]")])


def present(reply: dict, stream: bool, fmt: str, wire: str) -> Response:
    if stream:
        data = stream_of(reply, fmt, wire)
        return StreamingResponse(iter([data]), media_type="text/event-stream")
    return JSONResponse(reply)


# ------------------------------------------------------------------------------------------------ the request

def without_images(body: dict) -> dict:
    """A chat request with the images on assistant messages (images made earlier in the conversation) left out: chat APIs
    take no images from the assistant. A message left empty says an image was there."""
    msgs = body.get("messages") or []
    if not any(isinstance(m, dict) and m.get("role") == "assistant" and m.get("images") for m in msgs):
        return body
    out = []
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "assistant" and m.get("images"):
            m = {k: v for k, v in m.items() if k != "images"}
            if not m.get("content") and not m.get("tool_calls"):
                m["content"] = "[an image]"
        out.append(m)
    return {**body, "messages": out}


async def serve(gw, principal, body: dict, headers: dict, fmt: str, wire: str, requested: str, t0: float, turn=None) -> Response:
    from . import images, media
    from .proxy import GatewayError

    team = gw.cfg.team(principal.team)
    try:
        req, edit = image_request(body)
        req["model"] = requested
        job = images.job_for(gw, req, team, edit)
    except MediaError as e:
        return gw.reject(fmt, e.status, e.message, e.kind)
    except GatewayError as e:
        return gw.reject(fmt, e.status, e.message, e.kind, e.headers)
    stream = bool(body.get("stream"))
    settle = job.settle
    held: dict = {}

    def chat_settle(backend, route, answer) -> Outcome:
        done = settle(backend, route, answer)
        data = done.cacheable or {}
        reply = chat_reply([d["b64_json"] for d in data.get("data") or [] if d.get("b64_json")], held.get("model") or requested,
                           data.get("usage") or {}, fmt, wire)
        done.reply, done.cacheable = present(reply, stream, fmt, wire), reply
        return done

    named = job.on_model

    def on_model(model) -> None:
        held["model"] = model.name
        if named is not None:
            named(model)

    job.settle, job.on_model = chat_settle, on_model
    job.replay = lambda cached: present(cached, stream, fmt, wire)
    job.tags = {**job.tags, "chat_image": "1"}
    job.cache_body = {**(job.cache_body or {}), "chat_format": f"{fmt}:{wire}"}
    if turn is not None and turn.background:
        return gw.reject(fmt, 400, "an image is made while you wait: leave out 'background'", "invalid_request_error")
    if turn is not None:  # a stored chain or conversation: the reply keeps its id, and is kept like any turn
        made = job.settle

        def stored_settle(backend, route, answer) -> Outcome:
            done = made(backend, route, answer)
            reply = {**done.cacheable, "id": turn.rid, "store": turn.store}
            held["reply"] = reply
            done.reply, done.cacheable = present(reply, stream, fmt, wire), reply
            return done

        job.settle = stored_settle
        job.cache_body = None  # a stored turn is its own: never answered from the cache
    response = await media.run(gw, principal, headers, job, t0, fmt=fmt)
    if turn is not None and held.get("reply") is not None:
        await gw.stored.save(turn, held["reply"], None)
    return response
