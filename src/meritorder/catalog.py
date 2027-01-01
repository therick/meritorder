"""Model catalog helpers: live prices, context windows and output limits; discover backend models.

Routing compares prices on every request, so they come from live lists, refreshed by the worker
(``prices_refresh_minutes``), never typed in:

- OpenRouter routes: OpenRouter's public catalog, which is what OpenRouter charges, long-prompt tiers included.
- Direct provider APIs (Anthropic, OpenAI, the Gemini API, Bedrock, Vertex, Azure, Foundry, Mistral, ...): the price list
  LiteLLM maintains (MIT licensed; fetched as data, not a dependency), long-prompt tiers included. Where a model
  also has an OpenRouter route, the two are compared and a disagreement raises an alert.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .capabilities import STRUCTURED
from .config import BackendConfig, Config

OPENROUTER_MODELS = "https://openrouter.ai/api/v1/models"
OPENROUTER_EMBEDDINGS = "https://openrouter.ai/api/v1/embeddings/models"
OPENROUTER_RERANK = "https://openrouter.ai/api/v1/rerank/models"
OPENROUTER_IMAGE_ENDPOINTS = "https://openrouter.ai/api/v1/images/models/{id}/endpoints"  # an image model's providers and prices
LITELLM_PRICES = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
DISAGREE = 0.02  # first-party list prices that differ from OpenRouter's by more than this are flagged
# LiteLLM's key prefix for each provider API, by the backend's host (Anthropic, OpenAI and Bedrock use bare ids). Bedrock
# charges 10% more in one region (bedrock-mantle, or a us. profile) than through a global. profile.
_PREFIXES = [("anthropic.com", ""), ("bedrock-mantle", "bedrock_mantle/"), ("bedrock", ""), ("api.openai.com", ""), ("mistral.ai", "mistral/"), ("deepseek.com", "deepseek/"),
             ("moonshot", "moonshot/"), ("z.ai", "zai/"), ("minimax", "minimax/"), ("x.ai", "xai/"), ("groq.com", "groq/"),
             ("generativelanguage.googleapis.com", "gemini/"), ("api.cohere.com", ""), ("voyageai.com", "voyage/"), ("jina.ai", "")]
_TIER = re.compile(r"(input_cost_per_token|output_cost_per_token|cache_read_input_token_cost|cache_creation_input_token_cost_above_1hr"
                   r"|cache_creation_input_token_cost)_above_(\d+)k_tokens")
_TIER_FIELD = {"input_cost_per_token": "input", "output_cost_per_token": "output", "cache_read_input_token_cost": "cache_read",
               "cache_creation_input_token_cost": "cache_write", "cache_creation_input_token_cost_above_1hr": "cache_write_1h"}


def price_source(b: BackendConfig) -> tuple[str, str]:
    """Where a backend's live prices come from, and its prefix in LiteLLM's list."""
    if b.price_source != "auto":
        return b.price_source, b.price_prefix or ""
    url = (b.base_url or "").lower()
    host = urlparse(url).hostname or ""
    if host == "openrouter.ai" or host.endswith(".openrouter.ai"):
        return "openrouter", ""
    if b.kind != "api":
        return "none", ""
    if b.price_prefix is not None:
        return "litellm", b.price_prefix
    if b.flavor == "vertex":
        return "litellm", "vertex_ai/"
    if "azure" in url:
        return "litellm", "azure_ai/" if b.format == "anthropic" else "azure/"
    for needle, prefix in _PREFIXES:
        if needle in host:
            return "litellm", prefix
    return "none", ""


def overridden(route) -> bool:
    """A price written into the configuration (a negotiated discount, say): the live lists leave it alone."""
    return route.price is not None and route.price.source == "config"


def _non_negative(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v >= 0 else None


def ocr_price(entry: dict) -> dict | None:
    """An OCR model's LiteLLM entry (``mode: ocr``) as a price per page, annotated pages and the batch API's included."""
    page = _non_negative(entry.get("ocr_cost_per_page"))
    if page is None:
        return None
    price: dict = {"input": 0.0, "output": 0.0, "per_page": page}
    if (annotated := _non_negative(entry.get("annotation_cost_per_page"))) is not None:
        price["per_annotated_page"] = annotated
    if (b_page := _non_negative(entry.get("ocr_cost_per_page_batches"))) is not None:
        price["batch"] = {"input": 0.0, "output": 0.0, "per_page": b_page}
        if (b_annotated := _non_negative(entry.get("annotation_cost_per_page_batches"))) is not None:
            price["batch"]["per_annotated_page"] = b_annotated
    return price


# LiteLLM's modes for the media endpoints (media.py), and its fields for their units: per second, character, image or
# search, and per token of an image or of audio (dollars a token there, a million here).
MEDIA_MODES = {"audio_transcription", "audio_speech", "image_generation", "rerank"}
_MEDIA_UNITS = (("input_cost_per_second", "per_second"), ("output_cost_per_second", "per_second"),
                ("input_cost_per_character", "per_character"), ("output_cost_per_image", "per_image"),
                ("input_cost_per_query", "per_query"))
_MEDIA_TOKENS = (("input_cost_per_image_token", "image_input"), ("output_cost_per_image_token", "image_output"),
                 ("input_cost_per_audio_token", "audio_input"), ("output_cost_per_audio_token", "audio_output"))


def media_price(entry: dict) -> dict | None:
    """A media model's LiteLLM entry as a price: tokens where listed, and its own unit. A transcription model's seconds
    are the audio heard (``input_cost_per_second``); a speech model's, the audio spoken (``output_cost_per_second``); a
    model listing both a per-second and a token price is charged by tokens when the reply reports them."""
    price: dict = {"input": _per_million(entry.get("input_cost_per_token")) or 0.0,
                   "output": _per_million(entry.get("output_cost_per_token")) or 0.0}
    if _per_million(entry.get("cache_read_input_token_cost")) is not None:
        price["cache_read"] = _per_million(entry.get("cache_read_input_token_cost"))
    speech = entry.get("mode") == "audio_speech"
    for key, field in _MEDIA_UNITS:
        if key == ("input_cost_per_second" if speech else "output_cost_per_second"):
            continue
        if (v := _non_negative(entry.get(key))) is not None:
            price[field] = v
    for key, field in _MEDIA_TOKENS:
        if (v := _per_million(entry.get(key))) is not None:
            price[field] = v
    return price if len(price) > 2 or price["input"] or price["output"] else None


def litellm_price(entry: dict) -> dict | None:
    """One LiteLLM entry as a price (dollars per million tokens, or per page for OCR, or a media model's own unit), with
    its long-prompt tiers."""
    if entry.get("mode") == "ocr" or entry.get("ocr_cost_per_page") is not None:
        return ocr_price(entry)
    if entry.get("mode") in MEDIA_MODES:
        return media_price(entry)
    if entry.get("input_cost_per_token") is None and entry.get("output_cost_per_token") is None:
        return None
    price: dict = {"input": _per_million(entry.get("input_cost_per_token")) or 0.0, "output": _per_million(entry.get("output_cost_per_token")) or 0.0}
    for key, field in (("cache_read_input_token_cost", "cache_read"), ("cache_creation_input_token_cost", "cache_write"),
                       ("cache_creation_input_token_cost_above_1hr", "cache_write_1h")):  # Claude's 1-hour writes
        if _per_million(entry.get(key)) is not None:
            price[field] = _per_million(entry.get(key))
    tiers: dict[int, dict] = {}
    for key, value in entry.items():
        m = _TIER.fullmatch(key)
        if m and _per_million(value) is not None:
            above = int(m.group(2)) * 1000
            tiers.setdefault(above, {"above": above})[_TIER_FIELD[m.group(1)]] = _per_million(value)
    complete = [t for _, t in sorted(tiers.items()) if "input" in t and "output" in t]
    if complete:
        price["tiers"] = complete
    # The batch API's price, where the list has one (most direct provider APIs): what batches are priced and routed at.
    b_in, b_out = _per_million(entry.get("input_cost_per_token_batches")), _per_million(entry.get("output_cost_per_token_batches"))
    if b_in is not None and b_out is not None:
        price["batch"] = {"input": b_in, "output": b_out}
        for key, field in (("cache_read_input_token_cost_batches", "cache_read"), ("cache_creation_input_token_cost_batches", "cache_write")):
            if _per_million(entry.get(key)) is not None:
                price["batch"][field] = _per_million(entry.get(key))
    return price


_OPENROUTER_FIELD = {"prompt": "input", "completion": "output", "input_cache_read": "cache_read", "input_cache_write": "cache_write",
                     "input_cache_write_1h": "cache_write_1h"}


def openrouter_tiers(pricing: dict) -> list[dict]:
    """The long-prompt tiers in an OpenRouter entry's ``overrides`` (Claude Haiku 5.5 costs five times as much from 100,000
    tokens). An override for hours or days of the week isn't a tier: those routes keep the list's main price."""
    tiers = {}
    for o in pricing.get("overrides") or []:
        above = _non_negative(o.get("min_prompt_tokens")) if isinstance(o, dict) else None
        if not above or any(k.startswith("utc_") for k in o):
            continue
        tier = {field: v for key, field in _OPENROUTER_FIELD.items() if (v := _per_million(o.get(key))) is not None}
        if "input" in tier and "output" in tier:
            tiers[int(above)] = {"above": int(above), **tier}
    return [t for _, t in sorted(tiers.items())]


def openrouter_image_price(endpoints: list) -> dict | None:
    """An OpenRouter image model's price from its endpoints' list: per image, the highest of its variants (sizes and
    qualities; what's charged is the cost each reply reports, so this is the bound before sending), or per token of
    the image made; and per image or token sent in, for edits."""
    out: dict[str, float] = {}
    for ep in endpoints or []:
        for p in ep.get("pricing") or [] if isinstance(ep, dict) else []:
            cost = _non_negative(p.get("cost_usd"))
            if cost is None:
                continue
            field = {("output_image", "image"): "per_image", ("output_image", "token"): "image_output",
                     ("input_image", "token"): "image_input", ("input", "token"): "input", ("prompt", "token"): "input"}.get(
                         (p.get("billable"), p.get("unit")))
            if field is None:
                continue
            value = cost if field == "per_image" else round(cost * 1e6, 6)
            out[field] = max(out.get(field, 0.0), value)
    if not out:
        return None
    return {"input": out.pop("input", 0.0), "output": 0.0, **out}


def fetch_openrouter_image_endpoints(model_id: str) -> list:
    resp = httpx.get(OPENROUTER_IMAGE_ENDPOINTS.format(id=model_id), timeout=30)
    resp.raise_for_status()
    data = resp.json()
    data = data.get("data", data) if isinstance(data, dict) else data
    return (data.get("endpoints") if isinstance(data, dict) else data) or []


# What a model reads besides text (decision 87), in the gateway's words: LiteLLM's flags, OpenRouter's modalities.
_LITELLM_INPUTS = (("supports_vision", "image"), ("supports_pdf_input", "pdf"), ("supports_audio_input", "audio"),
                   ("supports_video_input", "video"))
_OPENROUTER_INPUTS = {"image": "image", "file": "pdf", "audio": "audio", "video": "video"}


def litellm_inputs(entry: dict) -> set[str]:
    return {kind for flag, kind in _LITELLM_INPUTS if entry.get(flag) is True}


def openrouter_structured(params: list) -> str:
    """What structured output OpenRouter's supported_parameters say a model gives: ``structured_outputs`` is a JSON
    schema, ``response_format`` alone JSON mode. Some of its providers for a model may not: a request asking for it is
    sent with ``provider.require_parameters`` (proxy.py), so OpenRouter picks one that does."""
    return "schema" if "structured_outputs" in params else "json" if "response_format" in params else "none"


def openrouter_inputs(entry: dict) -> set[str]:
    mods = (entry.get("architecture") or {}).get("input_modalities") or []
    return {_OPENROUTER_INPUTS[m] for m in mods if m in _OPENROUTER_INPUTS}


def fetch_litellm() -> dict:
    resp = httpx.get(LITELLM_PRICES, timeout=60)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError("LiteLLM's price list isn't a JSON object")
    return data


def _per_million(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return round(v * 1e6, 6) if v >= 0 else None


def refresh_prices(cfg: Config, catalog: dict | None = None, write: bool = True, litellm: dict | None = None) -> tuple[Path, int, list[str], dict]:
    """Build prices.json from the live lists: OpenRouter's catalog for OpenRouter routes (prices, context windows,
    output limits from ``top_provider``, which models take a reasoning effort) and LiteLLM's list for direct provider
    APIs (prices with long-prompt tiers, and limits for models OpenRouter doesn't have). A list that can't be fetched
    is reported in ``sources`` and its routes left out, so the caller can keep their previous prices.

    Returns (path, number of routes priced, routes not found in their list, the data).
    """
    now = datetime.now(UTC).isoformat(timespec="seconds")
    sources: dict[str, dict] = {}
    if catalog is None:
        try:
            catalog = {"data": []}
            for url in (OPENROUTER_MODELS, OPENROUTER_EMBEDDINGS, OPENROUTER_RERANK):
                resp = httpx.get(url, timeout=60)
                resp.raise_for_status()
                catalog["data"] += resp.json().get("data", [])
            sources["openrouter"] = {"ok": True, "fetched_at": now}
        except (httpx.HTTPError, ValueError) as e:
            catalog, sources["openrouter"] = {"data": []}, {"ok": False, "fetched_at": now, "error": f"{type(e).__name__}: {e}"[:300]}
    else:
        sources["openrouter"] = {"ok": True, "fetched_at": now}
    by_id = {m["id"]: m for m in catalog.get("data", [])}
    kinds = {b.name: price_source(b) for b in cfg.backends}
    openrouter_backends = {name for name, (src, _) in kinds.items() if src == "openrouter"}
    wants_litellm = any(kinds.get(r.backend, ("none", ""))[0] == "litellm" for m in cfg.models for r in m.routes if not overridden(r))
    if litellm is None and wants_litellm:
        try:
            litellm = fetch_litellm()
            sources["litellm"] = {"ok": True, "fetched_at": now}
        except (httpx.HTTPError, ValueError) as e:
            litellm, sources["litellm"] = {}, {"ok": False, "fetched_at": now, "error": f"{type(e).__name__}: {e}"[:300]}
    elif litellm is not None:
        sources["litellm"] = {"ok": True, "fetched_at": now}
    litellm = litellm or {}

    prices: dict[str, dict] = {}
    contexts: dict[str, int] = {}
    outputs: dict[str, int] = {}
    reasoning: set[str] = set()
    inputs: dict[str, set[str]] = {}  # a chat model's inputs beyond text, from any of its routes' lists
    tools: dict[str, set[bool]] = {}  # whether a chat model calls tools, as each of its routes' lists says
    structured: dict[str, set[str]] = {}  # what structured output a chat model gives, as each of its routes' lists says
    missing: list[str] = []
    for m in cfg.models:
        for r in m.routes:
            src, prefix = kinds.get(r.backend, ("none", ""))
            if src == "litellm" and sources.get("litellm", {}).get("ok"):
                key = f"{prefix}{r.price_key or r.model}"
                entry = litellm.get(key)
                price = litellm_price(entry) if isinstance(entry, dict) else None
                if price is None:
                    if not overridden(r):
                        missing.append(f"{m.name}@{r.backend} ({key})")
                    continue
                if m.kind == "chat" and "cache_read" not in price and (price.get("input") or price.get("output")):
                    price["caches"] = False  # no cache-read price listed: cached input costs what input does
                prices[f"{r.backend}:{r.model}"] = {**price, "source": "litellm"}
                if m.kind == "chat" and entry.get("supports_function_calling") is True:  # absent there doesn't mean no
                    tools.setdefault(m.name, set()).add(True)
                if m.kind == "chat" and entry.get("supports_response_schema") is True:  # absent there doesn't mean no
                    structured.setdefault(m.name, set()).add("schema")
                if m.kind == "chat":  # "text" marks the model as known, so one that reads only text is known to
                    inputs.setdefault(m.name, {"text"}).update(litellm_inputs(entry))
                if entry.get("max_output_tokens") and m.name not in outputs:
                    outputs[m.name] = int(entry["max_output_tokens"])
                if entry.get("max_input_tokens") and m.name not in contexts:
                    contexts[m.name] = int(entry["max_input_tokens"])
                continue
            if r.backend not in openrouter_backends or not sources.get("openrouter", {}).get("ok"):
                continue
            entry = by_id.get(r.model)
            if m.kind == "image":  # image models have their own list, with prices per image or per image token
                try:
                    price = openrouter_image_price(fetch_openrouter_image_endpoints(r.model))
                except (httpx.HTTPError, ValueError, AttributeError):
                    price = None
                if price is not None:
                    text = (entry or {}).get("pricing") or {}  # a model that also writes text (Gemini's) has its text prices there
                    price["input"] = price.get("input") or _per_million(text.get("prompt")) or 0.0
                    price["output"] = _per_million(text.get("completion")) or 0.0
                    prices[f"{r.backend}:{r.model}"] = {**price, "source": "openrouter"}
                    continue
            if entry is None:
                if not overridden(r):
                    missing.append(f"{m.name}@{r.backend} ({r.model})")
                continue
            p = entry.get("pricing") or {}
            p_in, p_out = _per_million(p.get("prompt")), _per_million(p.get("completion"))
            if p_in is None or (p_out is None and (m.kind == "chat" or p.get("completion") is not None)):
                # OpenRouter writes "-1" for a price it doesn't know (its own router, a model priced per request). Not
                # known is not free: the route is left unpriced, and an unpriced route isn't used.
                if not overridden(r):
                    missing.append(f"{m.name}@{r.backend} ({r.model}: no price listed)")
                continue
            price = {"input": p_in, "output": p_out or 0.0}
            if _per_million(p.get("input_cache_read")):
                price["cache_read"] = _per_million(p.get("input_cache_read"))
            elif m.kind == "chat":
                price["caches"] = False  # no cache-read price listed: cached input costs what input does
            if _per_million(p.get("input_cache_write")):
                price["cache_write"] = _per_million(p.get("input_cache_write"))
            if tiers := openrouter_tiers(p):
                price["tiers"] = tiers
            if m.kind == "rerank" and _non_negative(p.get("request")):  # a rerank model priced per search
                price["per_query"] = _non_negative(p.get("request"))
            prices[f"{r.backend}:{r.model}"] = {**price, "source": "openrouter"}
            if entry.get("context_length") and m.name not in contexts:
                contexts[m.name] = int(entry["context_length"])
            most = (entry.get("top_provider") or {}).get("max_completion_tokens")
            if most and m.name not in outputs:
                outputs[m.name] = int(most)
            if "reasoning" in (entry.get("supported_parameters") or []):
                reasoning.add(m.name)
            if m.kind == "chat" and entry.get("supported_parameters"):  # listed: whether tools are among them is known
                tools.setdefault(m.name, set()).add("tools" in entry["supported_parameters"])
                structured.setdefault(m.name, set()).add(openrouter_structured(entry["supported_parameters"]))
            if m.kind == "chat":
                inputs.setdefault(m.name, {"text"}).update(openrouter_inputs(entry))

    data = {
        "source": OPENROUTER_MODELS,
        "updated": now,
        "sources": sources,
        "disagreements": disagreements(cfg, prices),
        "prices": dict(sorted(prices.items())),
        "context": dict(sorted(contexts.items())),
        "max_output": dict(sorted(outputs.items())),  # most output tokens per response
        "reasoning": sorted(reasoning),  # models that accept a reasoning effort setting
        "inputs": {name: sorted(kinds) for name, kinds in sorted(inputs.items())},  # what each chat model reads besides text
        # Chat models known to call tools (true) or not to (false: no list says they do, and one says they don't).
        "tools": {name: any(said) for name, said in sorted(tools.items())},
        # What structured output each chat model gives (capabilities.STRUCTURED): the most any of its routes' lists says.
        "structured_output": {name: max(said, key=STRUCTURED.index) for name, said in sorted(structured.items())},
    }
    path = Path(cfg.config_dir) / cfg.prices_file
    if write:
        try:
            before = json.loads(path.read_text())
            kept = before.get("quality")  # quality scores share the file
        except (FileNotFoundError, json.JSONDecodeError, AttributeError):
            before, kept = {}, None
        if kept:
            data["quality"] = kept
        if not isinstance(before, dict):
            before = {}
        # The worker's rules (live_prices.refresh_once), against the file's previous prices: a list that couldn't be
        # fetched keeps its routes' prices, and a price that jumped out of bounds is held.
        from .live_prices import hold_suspect, keep_unfetched

        hold_suspect(before, data, datetime.now(UTC).timestamp(), keep_unfetched(cfg, before, data))
        data["tier_pins"], _ = pin_tiers(cfg, before.get("tier_pins"))
        path.write_text(json.dumps(data, indent=2) + "\n")
    return path, len(data["prices"]), missing, data


def pin_tiers(cfg: Config, pins: dict | None) -> tuple[dict[str, str], list[tuple[str, str, str]]]:
    """Embedding tiers without a ``model`` (the default ``embed``) keep the model they first resolved to: vectors from
    two models can't be compared, so a price refresh or a backend that's off must not move the tier. Returns the pins
    (tier -> model: the stored ones, plus a first resolution for a tier that has none or whose model is gone) and the
    tiers that would resolve to another model today, as (tier, pinned, cheapest now), for an alert. To move a tier
    on purpose, set its ``model``."""
    out: dict[str, str] = {}
    moved: list[tuple[str, str, str]] = []
    pins = pins if isinstance(pins, dict) else {}
    for name, t in cfg.tiers.items():
        if t.kind != "embedding" or t.model or cfg.tier(name) is None:
            continue
        now = cfg.tier_default(name)
        pinned = next((m.name for m in cfg.models if m.name == pins.get(name) and m.kind == "embedding"), None)
        if pinned is None:
            if now is not None:
                out[name] = now.name
            continue
        out[name] = pinned
        if now is not None and now.name != pinned:
            moved.append((name, pinned, now.name))
    return out, moved


# A refreshed price this far from the one before is more likely a mistake in a list (a unit error, a placeholder) than
# a price change: it's held and reported (live_prices.hold_suspect), not applied.
SUSPECT_DROP = 0.1  # below a tenth of the previous price
SUSPECT_RISE = 10.0  # above ten times it


# Prices that have a fallback when a list leaves them out (cache prices follow input; image and audio tokens cost what
# text does): one that goes missing isn't a price that fell to nothing. Any other price that goes missing is.
_HAS_FALLBACK = frozenset({"cache_read", "cache_write", "cache_write_1h", "image_input", "image_output", "audio_input", "audio_output"})


_TIER_PRICES = ("input", "output", "cache_read", "cache_write", "cache_write_1h")  # what a long-prompt tier prices


def _number(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _out_of_bounds(a: float | None, b: float | None) -> bool:
    return bool(a and a > 0 and b is not None and (b < a * SUSPECT_DROP or b > a * SUSPECT_RISE))


def _suspect_fields(old: dict, new: dict) -> bool:
    """Every price in ``old`` (a route's, a long-prompt tier's or its batch prices: the numbers in the dict) against
    the same one in ``new``."""
    for field, was in old.items():
        a = _number(was)
        if a is None or field == "above":
            continue
        b = _number(new.get(field))
        if b is None and field not in _HAS_FALLBACK:
            b = 0.0  # no longer priced by the page, the image, the second: as good as free
        if _out_of_bounds(a, b):
            return True
    return False


def _at(price: dict, tokens: int) -> dict:
    """The prices a prompt of this many tokens pays: the highest long-prompt tier it's above, else the route's own."""
    tiers = [t for t in price.get("tiers") or [] if isinstance(t, dict) and (_number(t.get("above")) or 0) < tokens]
    return max(tiers, key=lambda t: t["above"]) if tiers else price


def suspect(old: dict, new: dict) -> bool:
    """Whether a route's refreshed prices fall outside the sanity bounds against its previous ones. Every price is
    compared, since any of them can decide a ranking or a bill: tokens (input, output, cache reads and writes, image
    and audio tokens), a media model's units (a page, an image, a second, a character, a search), OCR add-ons, each
    long-prompt tier against what a prompt of that length paid before, and the batch prices."""
    if _suspect_fields(old, new):
        return True
    for name, was in (old.get("per_page_addons") or {}).items():
        if _out_of_bounds(_number(was), _number((new.get("per_page_addons") or {}).get(name))):
            return True
    # Long prompts: at each length where either list changes price, what such a prompt paid against what it would pay.
    for t in [*(old.get("tiers") or []), *(new.get("tiers") or [])]:
        above = _number(t.get("above")) if isinstance(t, dict) else None
        if above is None:
            continue
        was = _at(old, int(above) + 1)
        if _suspect_fields({k: was[k] for k in _TIER_PRICES if k in was}, _at(new, int(above) + 1)):
            return True
    # Batch prices: against the batch prices before; a list that has them for the first time, against the live ones
    # (a batch price is about half, well inside the bounds).
    was, now = old.get("batch"), new.get("batch")
    if isinstance(now, dict) and _suspect_fields({k: v for k, v in (was if isinstance(was, dict) else old).items() if k in now}, now):
        return True
    return False


def disagreements(cfg: Config, prices: dict[str, dict]) -> list[dict]:
    """Models whose direct-API list price (LiteLLM's) differs from OpenRouter's price for the same model. They're
    the same when OpenRouter passes the maker's price through, so a difference means one list is wrong or stale. Only
    the maker's own API (and Bedrock) is compared: Azure, Vertex and Foundry may charge regional premiums."""
    out = []
    direct = {b.name for b in cfg.backends if price_source(b) == ("litellm", "")}
    for m in cfg.models:
        own = [(r.backend, prices.get(f"{r.backend}:{r.model}")) for r in m.routes]
        listed = [(b, p) for b, p in own if p and p.get("source") == "litellm" and b in direct]
        openrouter = next((p for _, p in own if p and p.get("source") == "openrouter"), None)
        if not openrouter:
            continue
        for backend, p in listed:
            for field in ("input", "output"):
                a, b = p.get(field) or 0.0, openrouter.get(field) or 0.0
                if max(a, b) > 0 and abs(a - b) / max(a, b) > DISAGREE:
                    out.append({"model": m.name, "backend": backend, "field": field, "listed": a, "openrouter": b})
    return out


async def discover(cfg: Config, backends: dict) -> dict[str, list[str] | str]:
    """List the model IDs each enabled (non-mock) backend says it serves."""
    out: dict[str, list[str] | str] = {}
    async with httpx.AsyncClient(timeout=30) as client:
        for name, backend in backends.items():
            if backend.kind == "mock" or backend.cfg.flavor == "vertex":
                continue
            base = backend.cfg.base_url.rstrip("/")
            if backend.cfg.flavor == "bedrock-runtime":  # what it runs is listed by Bedrock's control plane
                url = f"{base.replace('bedrock-runtime', 'bedrock', 1)}/inference-profiles?maxResults=1000&type=SYSTEM_DEFINED"
                try:
                    resp = await client.get(url, headers=await backend.auth.apply("GET", url, {}, b""))
                    out[name] = (sorted(p["inferenceProfileId"] for p in resp.json().get("inferenceProfileSummaries") or []
                                        if ".anthropic." in p.get("inferenceProfileId", ""))
                                 if resp.status_code == 200 else f"HTTP {resp.status_code}: {resp.text[:200]}")
                except Exception as e:  # report and keep going
                    out[name] = f"{type(e).__name__}: {e}"
                continue
            gemini = backend.cfg.api == "gemini"  # the Gemini API lists {"models": [{"name": "models/<id>"}]}, 50 a page by default
            url = f"{base}/v1/models" if backend.format == "anthropic" else f"{base}/models?pageSize=1000" if gemini else f"{base}/models"
            headers = {"anthropic-version": "2023-06-01"} if backend.format == "anthropic" else {}
            try:
                headers = await backend.auth.apply("GET", url, headers, b"")
                resp = await client.get(url, headers=headers)
                if resp.status_code != 200:
                    out[name] = f"HTTP {resp.status_code}: {resp.text[:200]}"
                    continue
                data = resp.json().get("data", [])
                if gemini:
                    data = [{"id": str(m["name"]).removeprefix("models/")} for m in resp.json().get("models") or [] if m.get("name")]
                out[name] = sorted(str(m.get("id")) for m in data if m.get("id"))
            except Exception as e:  # report and keep going
                out[name] = f"{type(e).__name__}: {e}"
    return out
