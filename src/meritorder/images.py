"""Images: ``POST /v1/images/generations`` and ``POST /v1/images/edits`` (decision 86, docs/guides/routing.md#text-to-speech-images-and-rerank).

OpenAI's images API (``model``, ``prompt``, ``n``, ``size``, ``quality``, ``background``, ``output_format``, ...), so
OpenAI's SDKs and LiteLLM work unchanged; an edit takes JSON (``images: [{"image_url": ...}]``, ``mask``) or OpenAI's
multipart upload (``image[]``, ``mask``), which the gateway sends on as JSON with the files as data URIs. Behind it:

* OpenAI's API shape: OpenAI (GPT Image), Azure OpenAI, and OpenRouter, whose ``/images/generations`` speaks it too (with
  ``aspect_ratio``, ``resolution`` and ``seed`` beside, and the cost in ``usage.cost``). OpenRouter makes an edit as a
  generation with ``input_references``;
* Gemini's (its image models, "Nano Banana", on the Gemini API or Vertex AI): ``generateContent`` with an image reply,
  ``size`` as its aspect ratio and image size (1K, 2K, 4K), one request per image. When some of a request's images
  are declined or fail, the ones made are returned and charged, with the count in the reply's headers; when none is
  made, the answer is a 400 (and what the provider charged for trying is on the ledger).

Priced by the cost the provider reports (OpenRouter), else by token (GPT Image and Gemini: text and images in, the image
out), else per image. Before sending, the most a request can cost is worked out from ``n``, the size and the quality,
so the per-request limit applies. A URL the caller gives for an image is passed to a provider that fetches it itself;
the gateway never fetches one (Gemini needs the image in the request).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import time
from typing import Any

from fastapi.responses import JSONResponse

from .backends import BackendError
from .config import uses_reported_cost
from .media import Job, MediaError, Outcome, Spent, reserved_fields, with_options

GENERATION_FIELDS = {"model", "prompt", "n", "size", "quality", "background", "output_format", "output_compression", "moderation",
                     "style", "user", "safety_identifier", "complexity", "svg", "frame_count", "frame_duration_ms", "response_format",
                     "stream", "partial_images", "aspect_ratio", "resolution", "seed"}
GENERATION_FIELDS = GENERATION_FIELDS | {"provider_options"}
EDIT_FIELDS = GENERATION_FIELDS | {"images", "image", "mask", "input_fidelity", "markup"}
MAX_N = 10
MAX_PROMPT = 32_000
_DATA_URI = re.compile(r"^data:([\w.+-]+/[\w.+-]+)?(?:;[\w-]+=[^;,]*)*;base64,", re.I)
_SIZE = re.compile(r"^(\d{2,5})x(\d{2,5})$")
# GPT Image's image tokens for a 1024x1024 image at each quality (OpenAI's guide: about 272, 1056 and 4160 at low,
# medium and high), the higher qualities and `auto` taken at twice high: the worst case, scaled by the image's area.
QUALITY_TOKENS = {"low": 300, "medium": 1100, "high": 4200, "standard": 1100, "hd": 4200}
WORST_TOKENS = 8400
PARTIAL_TOKENS = 100  # each partial image of a stream
INPUT_IMAGE_TOKENS = 6000  # the most an input image costs in tokens, near enough
GEMINI_IMAGE_TOKENS = 2520  # Gemini's image tokens for its largest (4K) image
GEMINI_THOUGHT_TOKENS = 4000  # the most a Gemini image model thinks before an image, near enough (Nano Banana 2.1: about 1,100)
GEMINI_RATIOS = ("1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9")
GEMINI_REFUSES = ("background", "output_compression", "moderation", "style", "complexity", "svg", "frame_count", "frame_duration_ms",
                  "partial_images", "input_fidelity", "markup", "resolution", "seed")
# What provider_options can't set (decision 88): the standard fields, and what providers call them.
RESERVED = reserved_fields(EDIT_FIELDS, input_references="images", contents="prompt", messages="prompt")


def dialect(backend) -> str:
    if getattr(backend.cfg, "api", None) == "gemini":
        return "gemini"
    url = (getattr(backend.cfg, "base_url", None) or "").lower()
    return "openrouter" if "openrouter.ai" in url else "openai"


def serves(backend) -> bool:
    if dialect(backend) == "gemini":
        return hasattr(backend, "generate")
    return hasattr(backend, "post_media") and backend.format == "openai" and backend.kind in ("api", "mock", "self_hosted")


# ------------------------------------------------------------------------------------------------ the request

def _image_ref(item: Any, what: str) -> dict:
    """An input image as OpenAI's JSON names it: {"image_url": "https://..." or "data:..."}; a file id is refused."""
    if isinstance(item, str):
        item = {"image_url": item}
    if not isinstance(item, dict):
        raise MediaError(400, f"each of '{what}' must be {{\"image_url\": \"https://... or data:...;base64,...\"}}")
    if item.get("file_id"):
        raise MediaError(400, "a file id belongs to one provider's account; send the image itself (a data URI, or a multipart upload)")
    url = item.get("image_url")
    if isinstance(url, dict):
        url = url.get("url")
    if not isinstance(url, str) or not (url.startswith(("https://", "http://")) or _DATA_URI.match(url)):
        raise MediaError(400, f"'{what}' takes an http(s) URL or a base64 data URI (data:<type>;base64,...)")
    return {"image_url": url}


async def read_edit_form(request) -> dict:
    """OpenAI's multipart edit (``image`` or ``image[]`` files, ``mask``, and the fields) as its JSON request."""
    try:
        form = await request.form(max_files=17, max_fields=64, max_part_size=1024 * 1024)
    except Exception as e:
        raise MediaError(400, f"couldn't read the form: {e}")
    body: dict[str, Any] = {"images": []}
    for name, value in form.multi_items():
        key = name[:-2] if name.endswith("[]") else name
        if key in ("image", "mask") and not isinstance(value, str):
            data = await value.read()
            if not data:
                raise MediaError(400, f"the uploaded '{key}' is empty")
            mime = getattr(value, "content_type", None) or "image/png"
            uri = {"image_url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}
            if key == "mask":
                body["mask"] = uri
            else:
                body["images"].append(uri)
            continue
        if key not in EDIT_FIELDS:
            raise MediaError(400, f"unknown field '{name}' (OpenAI's images API fields only)")
        text = str(value)
        if key in ("n", "output_compression", "partial_images", "frame_count", "frame_duration_ms", "seed"):
            try:
                body[key] = int(text)
            except ValueError:
                raise MediaError(400, f"'{key}' must be a whole number")
        elif key == "stream":
            body[key] = text.lower() in ("1", "true", "yes")
        elif key == "svg":
            try:
                body[key] = json.loads(text)
            except json.JSONDecodeError:
                raise MediaError(400, "'svg' must be JSON")
        else:
            body[key] = text
    return body


def check(body: dict, edit: bool) -> None:
    fields = EDIT_FIELDS if edit else GENERATION_FIELDS
    unknown = sorted(set(body) - fields)
    if unknown:
        raise MediaError(400, f"unknown field{'s' if len(unknown) > 1 else ''}: {', '.join(unknown)} (OpenAI's images API fields only)")
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise MediaError(400, "'prompt' is required: what to make")
    if len(prompt) > MAX_PROMPT:
        raise MediaError(400, f"'prompt' is {len(prompt):,} characters; the most is {MAX_PROMPT:,}")
    n = body.get("n", 1)
    if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= MAX_N:
        raise MediaError(400, f"'n' must be a whole number from 1 to {MAX_N}")
    if body.get("stream"):
        raise MediaError(400, "streamed images (partial images as they're made) aren't supported through the gateway yet; leave out 'stream'")
    size = body.get("size")
    if size not in (None, "auto") and not (isinstance(size, str) and _SIZE.match(size)):
        raise MediaError(400, "'size' must be auto or WIDTHxHEIGHT (1024x1024, 1536x1024, ...)")
    if edit:
        if "image" in body:  # OpenAI's older edit field: one image, or several
            images = body.pop("image")
            body["images"] = (body.get("images") or []) + (images if isinstance(images, list) else [images])
        images = body.get("images")
        if not isinstance(images, list) or not images:
            raise MediaError(400, "'images' is required for an edit: [{\"image_url\": \"https://... or data:...\"}], or upload them as image[]")
        if len(images) > 16:
            raise MediaError(400, "an edit takes up to 16 images")
        body["images"] = [_image_ref(i, "images") for i in images]
        if body.get("mask") is not None:
            body["mask"] = _image_ref(body["mask"], "mask")


def area_ratio(size: str | None) -> float:
    """The image's area against 1024x1024's; `auto` taken as the largest common size (1536x1024)."""
    m = _SIZE.match(size or "")
    return int(m.group(1)) * int(m.group(2)) / (1024 * 1024) if m else 1.5


def gemini_size(size: str | None) -> dict:
    """OpenAI's WIDTHxHEIGHT as Gemini's imageConfig: the nearest aspect ratio it makes, and 1K, 2K or 4K by the longer edge."""
    m = _SIZE.match(size or "")
    if not m:
        return {}
    w, h = int(m.group(1)), int(m.group(2))

    def ratio(r: str) -> float:
        a, b = r.split(":")
        return int(a) / int(b)

    nearest = min(GEMINI_RATIOS, key=lambda r: abs(ratio(r) - w / h))
    edge = max(w, h)
    return {"aspectRatio": nearest, "imageSize": "1K" if edge <= 1024 else "2K" if edge <= 2048 else "4K"}


# ------------------------------------------------------------------------------------------------ each provider

def openai_request(body: dict, model: str, edit: bool, d: str) -> tuple[str, dict]:
    """(path, request) for an OpenAI-shaped provider. OpenRouter makes an edit as a generation with input_references."""
    out = {k: v for k, v in body.items() if k != "model"}
    out["model"] = model
    if not edit:
        return "images/generations", out
    if d == "openrouter":
        refs = [{"type": "image_url", "image_url": {"url": i["image_url"]}} for i in out.pop("images")]
        if out.pop("mask", None) is not None:
            raise MediaError(400, "a mask isn't something this model's provider (OpenRouter) takes")
        return "images/generations", {**out, "input_references": refs}
    return "images/edits", out


def gemini_request(body: dict, edit: bool) -> dict:
    refused = sorted(k for k in GEMINI_REFUSES if body.get(k) not in (None, "auto"))
    if refused:
        raise MediaError(400, f"{', '.join(refused)}: not something this model's provider (Google) takes")
    if body.get("quality") not in (None, "auto"):
        raise MediaError(400, "'quality' isn't something this model's provider (Google) takes: ask for a larger 'size' for more detail")
    if body.get("output_format") not in (None, "png"):
        raise MediaError(400, "this model's provider (Google) makes PNG images")
    if body.get("response_format") not in (None, "b64_json"):
        raise MediaError(400, f"response_format={body['response_format']} isn't something this model's provider (Google) takes: "
                              "it answers the image itself (b64_json), never a URL")
    if body.get("mask") is not None:
        raise MediaError(400, "a mask isn't something this model's provider (Google) takes: say what to change in the prompt")
    parts: list[dict] = [{"text": body["prompt"]}]
    for img in body.get("images") or [] if edit else []:
        m = _DATA_URI.match(img["image_url"])
        if not m:
            raise MediaError(400, "this model's provider (Google) needs each image in the request itself: a data URI, or an upload")
        parts.append({"inlineData": {"mimeType": m.group(1) or "image/png", "data": img["image_url"][m.end():]}})
    config: dict = {"responseModalities": ["IMAGE"]}
    if (size := gemini_size(body.get("size"))):
        config["imageConfig"] = size
    return {"contents": [{"role": "user", "parts": parts}], "generationConfig": config}


def gemini_images(resp: dict) -> list[dict]:
    out = []
    for cand in resp.get("candidates") or []:
        for part in (cand.get("content") or {}).get("parts") or []:
            blob = part.get("inlineData") or part.get("inline_data")
            if isinstance(blob, dict) and blob.get("data") and str(blob.get("mimeType") or blob.get("mime_type") or "").startswith("image/"):
                out.append({"b64_json": blob["data"]})
    return out


def gemini_decline(resp: dict) -> str:
    """Why a generateContent reply has no image, in the provider's own words: a finish or block reason (IMAGE_SAFETY)."""
    reasons = [str(c.get("finishReason")) for c in resp.get("candidates") or [] if isinstance(c, dict) and c.get("finishReason")]
    block = (resp.get("promptFeedback") or {}).get("blockReason")
    return ", ".join(dict.fromkeys([*reasons, *([str(block)] if block else [])]))[:200]


def _modality_tokens(details: list | None, modality: str) -> int:
    return sum(int(d.get("tokenCount") or 0) for d in details or [] if str(d.get("modality") or "").upper() == modality)


# ------------------------------------------------------------------------------------------------ cost

def cost_of(price, usage: dict | None, images: int) -> tuple[float, int, int]:
    """(cost, input tokens, output tokens): the cost the provider reports; else its tokens at the price's token prices
    (image tokens at the image prices); else per image."""
    usage = usage or {}
    if isinstance(usage.get("cost"), (int, float)):
        return float(usage["cost"]), int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0), \
            int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    tin, tout = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
    if (tin or tout) and (price.image_output is not None or price.output or price.input):
        din = usage.get("input_tokens_details") or {}
        img_in = int(din.get("image_tokens") or 0)
        text_in = int(din.get("text_tokens") if din.get("text_tokens") is not None else tin - img_in)
        dout = usage.get("output_tokens_details") or {}
        text_out = int(dout.get("text_tokens") or 0)
        img_out = int(dout.get("image_tokens") if dout.get("image_tokens") is not None else tout - text_out)
        image_in_price = price.image_input if price.image_input is not None else price.input
        image_out_price = price.image_output if price.image_output is not None else price.output
        cost = (text_in * price.input + img_in * image_in_price + img_out * image_out_price + text_out * price.output) / 1e6
        return cost, tin, tout
    return images * (price.per_image or 0.0), tin, tout


def worst_cost(price, body: dict, d: str) -> float:
    n = int(body.get("n") or 1)
    images_in = len(body.get("images") or [])
    if price.per_image is not None and price.image_output is None:
        return n * price.per_image + images_in * (price.image_input or 0) * INPUT_IMAGE_TOKENS / 1e6
    out_price = price.image_output if price.image_output is not None else price.output
    in_price = price.image_input if price.image_input is not None else price.input
    if d == "gemini":
        per_image = GEMINI_IMAGE_TOKENS + GEMINI_THOUGHT_TOKENS * price.output / out_price if out_price else GEMINI_IMAGE_TOKENS
    else:
        per_image = QUALITY_TOKENS.get(str(body.get("quality") or ""), WORST_TOKENS) * area_ratio(body.get("size"))
        per_image += PARTIAL_TOKENS * int(body.get("partial_images") or 0)
    text_in = len(body.get("prompt") or "") / 3
    return (n * per_image * out_price + n * (text_in * price.input + images_in * INPUT_IMAGE_TOKENS * in_price)) / 1e6


# ------------------------------------------------------------------------------------------------ the endpoints

async def _read(request, edit: bool) -> dict:
    ctype = (request.headers.get("content-type") or "").lower()
    if edit and ctype.startswith("multipart/form-data"):
        return await read_edit_form(request)
    try:
        body = json.loads(await request.body())
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise MediaError(400, "request body must be valid JSON" + (", or a multipart form with the images as image[]" if edit else ""))
    if not isinstance(body, dict):
        raise MediaError(400, "request body must be a JSON object")
    return body


async def _build(gw, request, headers: dict, team, edit: bool) -> Job:
    return job_for(gw, await _read(request, edit), team, edit)


def job_for(gw, body: dict, team, edit: bool) -> Job:
    """An image request (OpenAI's images API, as JSON) as a media Job: /v1/images/*, and chat requests asking for an
    image (chat_images.py)."""
    check(body, edit)
    from .media import take_provider_options

    extra = take_provider_options(body, RESERVED)
    tags: dict = {"provider_options": "1"} if extra else {}
    if team.screening.secrets != "off":  # a key in the prompt isn't sent on either
        redacted, found = gw.redact_secrets({"input": body["prompt"]}, team)
        body["prompt"], tags = redacted["input"], {**tags, **found}
    requested = str(body.get("model") or "image")
    n = int(body.get("n") or 1)

    async def send(backend, route):
        d = dialect(backend)
        if d == "gemini":
            req = with_options(extra, gemini_request(body, edit))
            # One request an image. Each that answers is charged by the provider whatever the others do, so one failing
            # doesn't discard the rest: only when none answers is it the backend's failure.
            answers = await asyncio.gather(*[backend.generate(route.model, req) for _ in range(n)], return_exceptions=True)
            for a in answers:
                if isinstance(a, BaseException) and not isinstance(a, BackendError):
                    raise a
            if all(isinstance(a, BackendError) for a in answers):
                raise answers[0]
            return answers
        path, req = openai_request(body, route.model, edit, d)
        return await backend.post_media(path, with_options(extra, req))

    def settle(backend, route, answer) -> Outcome:
        price = route.cost_price()
        short: dict[str, str] = {}
        if dialect(backend) == "gemini":
            data, tin, tout, cost = [], 0, 0, 0.0
            declined, failed, why = 0, 0, ""
            for a in answer:
                if isinstance(a, BackendError):  # this image's request failed; the others' answers stand
                    failed += 1
                    continue
                got = gemini_images(a.body or {})
                if not got:  # answered without an image: declined (its thinking is still charged, below)
                    declined += 1
                    why = why or gemini_decline(a.body or {})
                data += got
                meta = (a.body or {}).get("usageMetadata") or {}
                thoughts = int(meta.get("thoughtsTokenCount") or 0)  # billed as output text
                usage = {"input_tokens": int(meta.get("promptTokenCount") or 0),
                         "output_tokens": int(meta.get("candidatesTokenCount") or 0) + thoughts,
                         "input_tokens_details": {"image_tokens": _modality_tokens(meta.get("promptTokensDetails"), "IMAGE")},
                         "output_tokens_details": {"text_tokens": _modality_tokens(meta.get("candidatesTokensDetails"), "TEXT") + thoughts}}
                c, i, o = cost_of(price, usage, len(got))
                cost, tin, tout = cost + c, tin + i, tout + o
            if not data:  # nothing to return: the caller's to change (the prompt), not the backend's failure
                if not declined:  # every answer that came was an error, and none was left to return
                    raise next(a for a in answer if isinstance(a, BackendError))
                raise Spent(400, (f"the provider declined to make the image under its content policy ({why})" if why else
                                  "the provider answered without an image: it may have declined the prompt under its content policy")
                            + ". Change the prompt and send it again", cost, tin, tout)
            reply = {"created": int(time.time()), "data": data, "output_format": "png",
                     "usage": {"input_tokens": tin, "output_tokens": tout, "total_tokens": tin + tout}}
            if declined or failed:  # fewer images than asked for: said in the headers, and not kept in the cache
                short = {"x-meritorder-images-declined": str(declined), "x-meritorder-images-failed": str(failed)}
        else:
            reply = answer.body if isinstance(answer.body, dict) else None
            if reply is None or not isinstance(reply.get("data"), list):
                raise MediaError(502, "the reply had no images")
            # A cost in the reply is taken only from a backend whose bills are its reported costs (uses_reported_cost).
            usage = reply.get("usage") if uses_reported_cost(backend.cfg) else {**(reply.get("usage") or {}), "cost": None}
            cost, tin, tout = cost_of(price, usage, len(reply["data"]))
            if isinstance((usage or {}).get("cost"), (int, float)):
                cost *= backend.cfg.fee_factor
        units = len(reply["data"])
        return Outcome(reply=JSONResponse(reply), cost=cost, units=units, input_tokens=tin, output_tokens=tout, cacheable=reply,
                       keep=not short, headers={"x-meritorder-images": str(units), **short})

    def worst(route) -> float:
        b = gw.backends.get(route.backend)
        return worst_cost(route.cost_price(), body, dialect(b) if b is not None else "openai")

    key_body = {**{k: v for k, v in body.items() if k not in ("model", "images", "mask")}, "provider_options": extra}
    if edit:  # the images by their hashes: the cache key isn't the images themselves
        key_body["images_sha256"] = [hashlib.sha256(i["image_url"].encode()).hexdigest() for i in body["images"]]
        if body.get("mask"):
            key_body["mask_sha256"] = hashlib.sha256(body["mask"]["image_url"].encode()).hexdigest()
    from .capabilities import asked

    return Job(kind="image", requested=requested, serves=serves, send=send, settle=settle, worst=worst, cache_body=key_body,
               asks=asked("image", body, edit),
               replay=lambda cached: JSONResponse(cached), tags={**tags, **({"image_edit": "1"} if edit else {})})


async def build_generation(gw, request, headers: dict, team) -> Job:
    return await _build(gw, request, headers, team, edit=False)


async def build_edit(gw, request, headers: dict, team) -> Job:
    return await _build(gw, request, headers, team, edit=True)

