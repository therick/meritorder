"""What each model of a kind can do, declared, and checked before a request is sent (decision 88).

Merit Order is provider-neutral: every endpoint has one standard request and reply, whichever provider serves it.
What varies between providers, and between models of one provider, is which of the standard options they can honor.
That's declared here, per provider API (a kind's "dialect"), and a model can say otherwise in its config
(``features``). A request asking for an option a model can't honor skips that model; when no model of the request's
can, it's refused, naming the option and the models that can. An option is never dropped silently. A provider's own
options beyond the standard ones go in ``provider_options`` and are passed through as they are, marked on the ledger.

``FEATURES[kind][dialect]`` is what a provider API offers by default; ``OPTIONS[kind][feature]`` names the request
option behind each feature, for messages and the docs; ``asked(kind, body)`` is what a request asks for.
"""

from __future__ import annotations

from typing import Any

FEATURES: dict[str, dict[str, set[str]]] = {
    "ocr": {
        "mistral": {"pages", "urls", "blocks", "confidence", "word_confidence", "tables", "header_footer", "images", "annotations"},
        "azure-di": {"pages", "urls", "blocks", "words", "confidence", "word_confidence"},
        "azure-di-layout": {"pages", "urls", "blocks", "words", "confidence", "word_confidence", "tables", "header_footer"},
        "vision": set(),
    },
    "transcription": {
        # OpenAI's API as Whisper and the servers modelled on it take it; OpenAI's own newer models declare their own
        # (config/models-media.yaml), since each takes a different part of it.
        "openai": {"timestamps", "word_timestamps", "prompt", "temperature", "language", "stream"},
        "mistral": {"timestamps", "diarization", "known_speakers", "keywords", "temperature", "language"},
    },
    # Live sessions (/v1/realtime?intent=transcription, realtime.py), by the streaming protocol a backend speaks. The
    # feature ``realtime`` is the session itself: a model whose config lists its features must list it to take one.
    "realtime": {
        "openai": {"realtime", "language", "prompt", "keywords"},
        "vllm": {"realtime", "language", "prompt"},
        "transcribe-medical": {"realtime", "language", "diarization", "medical"},
        "deepgram": {"realtime", "language", "diarization", "keywords"},  # a medical model (nova-3-medical) lists its features
        "mock": {"realtime", "language", "prompt", "keywords", "diarization", "medical"},
    },
    "speech": {
        "openai": {"instructions", "speed", "voice", "format:mp3", "format:opus", "format:aac", "format:flac", "format:wav", "format:pcm"},
        "mistral": {"voice", "format:mp3", "format:opus", "format:flac", "format:wav", "format:pcm"},
        "gemini": {"instructions", "voice", "format:wav", "format:pcm"},
    },
    "image": {
        "openai": {"edits", "mask", "background", "quality", "compression", "moderation", "style", "complexity", "svg", "animation",
                   "markup", "input_fidelity", "format:png", "format:jpeg", "format:webp", "format:gif", "format:svg"},
        # OpenRouter's image models differ (its endpoints list says which takes what): these are what its API takes.
        "openrouter": {"edits", "background", "quality", "compression", "aspect_ratio", "resolution", "seed",
                       "format:png", "format:jpeg", "format:webp"},
        "gemini": {"edits", "format:png"},
    },
    "rerank": {
        "cohere-api": {"max_tokens_per_doc"},
        "cohere": set(),
        "voyage": set(),
    },
}

OPTIONS: dict[str, dict[str, str]] = {
    "ocr": {"pages": "pages", "urls": "a document at a URL", "blocks": "include_blocks", "words": "include_words",
            "confidence": "confidence_scores_granularity", "word_confidence": "confidence_scores_granularity=word",
            "tables": "table_format", "header_footer": "extract_header/extract_footer", "images": "include_image_base64",
            "annotations": "bbox_annotation_format/document_annotation_format"},
    "transcription": {"timestamps": "timestamps (response_format verbose_json, srt or vtt, or timestamp_granularities[]=segment)",
                      "word_timestamps": "timestamp_granularities[]=word", "diarization": "response_format=diarized_json",
                      "known_speakers": "known_speaker_names[]", "prompt": "prompt", "keywords": "keywords[]", "logprobs": "include[]=logprobs",
                      "chunking": "chunking_strategy", "temperature": "temperature", "language": "language",
                      "stream": "stream=true"},
    "realtime": {"realtime": "a live session (/v1/realtime?intent=transcription)", "language": "transcription.language",
                 "prompt": "transcription.prompt", "keywords": "transcription.keywords",
                 "diarization": "transcription.diarization (speaker labels)", "medical": "transcription.domain=medical"},
    "speech": {"instructions": "instructions", "speed": "speed", "voice": "voice",
               **{f"format:{f}": f"response_format={f}" for f in ("mp3", "opus", "aac", "flac", "wav", "pcm")}},
    "image": {"edits": "an edit (/v1/images/edits)", "mask": "mask", "background": "background", "quality": "quality",
              "compression": "output_compression", "moderation": "moderation", "style": "style", "complexity": "complexity", "svg": "svg",
              "animation": "frame_count/frame_duration_ms", "markup": "markup", "input_fidelity": "input_fidelity",
              "aspect_ratio": "aspect_ratio", "resolution": "resolution", "seed": "seed",
              **{f"format:{f}": f"output_format={f}" for f in ("png", "jpeg", "webp", "gif", "svg")}},
    "rerank": {"max_tokens_per_doc": "max_tokens_per_doc"},
}


# Each dialect in words, for a refusal: the names above are the gateway's own ("cohere" is the Cohere-style rerank API
# that other providers serve, not Cohere's), and a person reading a 400 shouldn't need to know them.
DIALECT_WORDS: dict[str, dict[str, str]] = {
    "ocr": {"mistral": "Mistral's OCR API", "azure-di": "Azure Document Intelligence's read model",
            "azure-di-layout": "Azure Document Intelligence's layout model", "vision": "a chat model reading the pages as images"},
    "transcription": {"openai": "an OpenAI-style transcription API (Whisper and servers like it)", "mistral": "Mistral's transcription API"},
    "realtime": {"openai": "OpenAI's Realtime API", "vllm": "vLLM's realtime API", "transcribe-medical": "Amazon Transcribe Medical",
                 "deepgram": "Deepgram's live API", "mock": "a mock backend", "none": "a backend without live sessions"},
    "speech": {"openai": "an OpenAI-style speech API", "mistral": "Mistral's speech API", "gemini": "Gemini's API"},
    "image": {"openai": "an OpenAI-style images API", "openrouter": "OpenRouter's image API", "gemini": "Gemini's API"},
    "rerank": {"cohere-api": "Cohere's own rerank API",
               "cohere": "a Cohere-style rerank API as other providers serve it (OpenRouter, Jina, vLLM; not Cohere's own, which has it)",
               "voyage": "Voyage's rerank API"},
}


def not_offered(kind: str, missing: list[str], model, name: str) -> str:
    """Why a route can't take a request, in words: the options by the names a request uses, and whose API lacks them
    (or that the model's own ``features`` in the config leave them out)."""
    names = OPTIONS.get(kind, {})
    what = ", ".join(names.get(f, f) for f in missing)
    verb = "isn't" if len(missing) == 1 else "aren't"
    if getattr(model, "features", None):
        return f"{what} {verb} among this model's features (/v1/capabilities lists them)"
    return f"{what} {verb} offered by {DIALECT_WORDS.get(kind, {}).get(name, name)}"


def asked(kind: str, body: dict, edit: bool = False) -> set[str]:
    """The standard options a request asks for that not every model of its kind can honor."""
    want: set[str] = set()
    if kind == "ocr":
        from .ocr_providers import asked as ocr_asked

        return ocr_asked(body)
    if kind == "transcription":
        fmt = body.get("response_format") or "json"
        grains = set(body.get("timestamp_granularities") or [])
        if fmt in ("verbose_json", "srt", "vtt") or "segment" in grains:
            want.add("timestamps")
        if "word" in grains:
            want.add("word_timestamps")
        if fmt == "diarized_json":
            want.add("diarization")
        if body.get("known_speaker_names"):
            want.add("known_speakers")
        if str(body.get("stream") or "").lower() in ("true", "1"):
            want.add("stream")
        if "logprobs" in (body.get("include") or []):
            want.add("logprobs")
        for f, opt in (("prompt", "prompt"), ("keywords", "keywords"), ("chunking", "chunking_strategy"), ("temperature", "temperature"),
                       ("language", "language")):
            if body.get(opt) not in (None, "", []):
                want.add(f)
    elif kind == "speech":
        if body.get("instructions"):
            want.add("instructions")
        if body.get("speed") not in (None, 1, 1.0):
            want.add("speed")
        if body.get("response_format"):
            want.add(f"format:{body['response_format']}")
    elif kind == "image":
        if edit:
            want.add("edits")
        if body.get("mask") is not None:
            want.add("mask")
        for f in ("background", "quality", "moderation", "style"):
            if body.get(f) not in (None, "auto"):
                want.add(f)
        for f, opt in (("compression", "output_compression"), ("complexity", "complexity"), ("svg", "svg"), ("markup", "markup"),
                       ("input_fidelity", "input_fidelity"), ("aspect_ratio", "aspect_ratio"), ("resolution", "resolution"),
                       ("seed", "seed"), ("animation", "frame_count"), ("animation", "frame_duration_ms")):
            if body.get(opt) is not None:
                want.add(f)
        if body.get("output_format"):
            want.add(f"format:{body['output_format']}")
    elif kind == "rerank":
        if body.get("max_tokens_per_doc") is not None:
            want.add("max_tokens_per_doc")
    return want


def dialect(kind: str, backend, route=None) -> str:
    """Which provider API a backend speaks for this kind."""
    if kind == "ocr":
        from .ocr_providers import dialect as d

        return d(backend, route)
    if kind == "transcription":
        from .transcription import dialect as d
    elif kind == "realtime":
        from .realtime_upstreams import dialect as d
    elif kind == "speech":
        from .speech import dialect as d
    elif kind == "image":
        from .images import dialect as d
    elif kind == "rerank":
        from .rerank import dialect as d
    else:
        return "openai"
    return d(backend)


def can(kind: str, model, backend, route) -> set[str]:
    """What this route can honor: the model's own list when its config has one, else its provider API's."""
    own = set(getattr(model, "features", None) or [])
    return own if own else set(FEATURES.get(kind, {}).get(dialect(kind, backend, route), set()))


def why_not(kind: str, model, backend, route, want: set[str]) -> str | None:
    """Why this route can't take a request asking for ``want``, or None."""
    missing = sorted(want - can(kind, model, backend, route))
    if not missing:
        return None
    return not_offered(kind, missing, model, dialect(kind, backend, route))


def language_refusal(model, language: str | None) -> str | None:
    """Why a model can't take a request for ``language``: its config's ``languages`` don't include it (``en`` matches
    ``en-US``, and the other way round)."""
    have = [x.lower() for x in getattr(model, "languages", None) or []]
    if not language or not have:
        return None
    want = language.lower()
    if any(h == want or h.split("-")[0] == want.split("-")[0] for h in have):
        return None
    return f"language '{language}' isn't among this model's languages ({', '.join(model.languages)})"


def model_features(kind: str, model, backends: dict) -> list[str]:
    """What a model can do on any of its routes that's on, for /v1/capabilities, /v1/routes and the Models page."""
    out: set[str] = set()
    for r in model.routes:
        if (b := backends.get(r.backend)) is None:
            continue
        if kind != "transcription":
            out |= can(kind, model, b, r)
            continue
        # A transcription model's features are its file uploads' and its live sessions', on whichever routes take each.
        from .realtime_upstreams import dialect as live
        from .transcription import serves

        if serves(b):
            out |= can(kind, model, b, r)
        if live(b) != "none":
            out |= can("realtime", model, b, r)
    return sorted(out)


def models_that_can(kind: str, cfg, backends: dict, want: set[str]) -> list[str]:
    """The models of a kind that can honor all of ``want``, for a refusal to name."""
    return sorted(m.name for m in cfg.models if m.kind == kind and want <= set(model_features(kind, m, backends)))


def describe() -> dict[str, Any]:
    """Every kind's standard options, for the docs and /v1/capabilities: feature -> the request option behind it."""
    return {kind: dict(sorted(opts.items())) for kind, opts in OPTIONS.items()}


# --- chat: structured output (a reply held to a JSON schema, or JSON mode)

# What a chat model does with a request for structured output, weakest first: each level honors what the ones before it
# do. ``schema``: holds its reply to a JSON schema the request gives (OpenAI's response_format json_schema, the Responses
# API's text.format, Anthropic's output_config.format, Gemini's responseJsonSchema), and answers in JSON when asked for
# JSON with no schema. ``json``: JSON mode only. ``none``: neither. A model's value comes from its config
# (``structured_output``), else from the price lists when prices refresh (OpenRouter's supported_parameters, LiteLLM's
# supports_response_schema); with neither it's unknown, and an unknown model isn't ruled out.
STRUCTURED = ("none", "json", "schema")
STRUCTURED_WORDS = {
    "schema": "a JSON schema for the reply (response_format json_schema, text.format json_schema, output_config.format)",
    "json": "JSON mode (response_format json_object, text.format json_object)",
}


def output_schema(body: dict) -> dict | None:
    """The JSON schema a chat request holds its reply to, or None: Chat Completions' ``response_format`` (a Responses
    request's ``text.format`` has become that by now), Anthropic's ``output_config.format``, or its deprecated top-level
    ``output_format``."""
    rf = body.get("response_format") if isinstance(body.get("response_format"), dict) else {}
    js = rf.get("json_schema") if isinstance(rf.get("json_schema"), dict) else {}
    if rf.get("type") == "json_schema" and isinstance(js.get("schema"), dict):
        return js["schema"]
    config = body.get("output_config") if isinstance(body.get("output_config"), dict) else {}
    for f in (config.get("format"), body.get("output_format")):
        if isinstance(f, dict) and f.get("type") == "json_schema" and isinstance(f.get("schema"), dict):
            return f["schema"]
    return None


def structured_asked(body: dict) -> str | None:
    """What structured output a chat request asks for: ``schema``, ``json`` (JSON with no schema: json_object, or a
    json_schema that gives none), or None."""
    if output_schema(body) is not None:
        return "schema"
    rf = body.get("response_format") if isinstance(body.get("response_format"), dict) else {}
    return "json" if rf.get("type") in ("json_object", "json_schema") else None


def structured_honors(model, want: str | None) -> bool:
    """Whether a chat model may be sent a request asking for ``want``. Unknown counts as able: it's never ruled out."""
    have = getattr(model, "structured_output", None)
    return not want or have not in STRUCTURED or STRUCTURED.index(have) >= STRUCTURED.index(want)


def structured_refusal(want: str, names: list[str], known: list[str], maybe: list[str] | None = None) -> str:
    """The 400 for a request whose structured output none of ``names`` gives, naming the option, the models known to give
    it (``known``) and those that may (``maybe``: no list says either way, so they aren't ruled out)."""
    def some(xs: list[str]) -> str:
        return ", ".join(xs[:6]) + (" and others" if len(xs) > 6 else "")

    who = names[0] if len(names) == 1 else ", ".join(names[:4]) + (" and others" if len(names) > 4 else "")
    verb = "doesn't" if len(names) == 1 else "don't"
    what = STRUCTURED_WORDS[want]
    told = [f"models known to: {some(known)}"] if known else []
    if maybe:
        told.append(f"models that may (their lists don't say): {some(maybe)}")
    if told:
        return f"{who} {verb} take {what}; " + "; ".join(told)
    return f"{who} {verb} take {what}, and no model this team may use is known to"
