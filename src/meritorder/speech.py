"""Text to speech: ``POST /v1/audio/speech`` (decision 86, docs/guides/routing.md#text-to-speech-images-and-rerank).

OpenAI's speech API (``model``, ``input``, ``voice``, ``instructions``, ``response_format``, ``speed``), answering with the
audio itself, so OpenAI's SDKs and LiteLLM work unchanged. Behind it, three kinds of provider:

* OpenAI's API shape (Azure OpenAI, a self-hosted speech server): the request as it came, the audio as it comes back;
* Mistral's (Voxtral TTS), which answers the audio as base64 in JSON and names the voice ``voice_id``;
* Gemini's (its TTS models, on the Gemini API or Vertex AI), through ``generateContent`` with an audio reply: 24 kHz PCM,
  which the gateway sends as WAV (or as it is, for ``pcm``). It makes no MP3 or Opus: ask for ``wav`` or ``pcm`` there;
  with no ``response_format``, it's WAV.

OpenAI's own text-to-speech models (tts-1, gpt-4o-mini-tts) shut down on 6 January 2027 (OpenAI moves speech to its
Realtime API), so none of them ships. A voice named as OpenAI's (alloy, coral, ...) is left to the provider's default
voice on Mistral and Gemini, so a client that always sends one still works; any other voice goes to the provider as it is.

Priced per character of the text (Voxtral), per token (Gemini: the text in, the audio out), or per second of audio made.
The text's length is known before sending, so the per-request limit applies to the most it can cost. A model priced by
token on a provider that reports no tokens (an OpenAI-shaped server answers the audio alone) is charged an estimate,
from the audio's length and the text's, and its ledger row is tagged ``usage: estimated``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import struct

from fastapi.responses import Response

from .media import ESTIMATED, Job, MediaError, Outcome, reserved_fields, with_options

FIELDS = {"model", "input", "voice", "instructions", "response_format", "speed", "stream_format", "provider_options"}
FORMATS = ("mp3", "opus", "aac", "flac", "wav", "pcm")
MEDIA_TYPES = {"mp3": "audio/mpeg", "opus": "audio/ogg", "aac": "audio/aac", "flac": "audio/flac", "wav": "audio/wav", "pcm": "audio/pcm"}
MISTRAL_FORMATS = ("mp3", "opus", "flac", "wav", "pcm")
OPENAI_VOICES = {"alloy", "ash", "ballad", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer", "verse", "marin", "cedar"}
MAX_CHARACTERS = 20_000  # the most text one request may carry, `input` and `instructions` together (OpenAI's own limit is 4,096)
# For the worst case of a model priced by token or by the second: prose is about 15 characters a second, but a digit or a
# symbol is a word or several when spoken ("7", "%", "$3,000,000"), and a character of Chinese or Japanese a syllable.
# Bounds, not estimates: a tenth of a second for a letter of the Latin alphabet, a space or plain punctuation, six
# tenths for anything else; 30 audio tokens a second (Gemini's audio is 25); a token per 3 characters of text in.
SECONDS_PER_CHAR = 0.1
SECONDS_PER_OTHER_CHAR = 0.6
AUDIO_TOKENS_PER_SECOND_BOUND = 30
AUDIO_TOKENS_PER_SECOND = 25  # for the estimate, where a provider priced by token reports none
CHARS_PER_TOKEN = 3
_PLAIN = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ \t\n\r.,;:!?'\"-()")
# What provider_options can't set (decision 88): the standard fields, and what providers call them.
RESERVED = reserved_fields(FIELDS, voice_id="voice", contents="input", stream="", n="")


def seconds_bound(text: str) -> float:
    """The longest the text can take to say at normal speed, for the most a request can cost."""
    plain = sum(1 for c in text if c in _PLAIN or ("À" <= c <= "ɏ" and c.isalpha()))  # accented Latin letters too
    return plain * SECONDS_PER_CHAR + (len(text) - plain) * SECONDS_PER_OTHER_CHAR


def dialect(backend) -> str:
    if getattr(backend.cfg, "api", None) == "gemini":
        return "gemini"
    url = (getattr(backend.cfg, "base_url", None) or "").lower()
    return "mistral" if "api.mistral.ai" in url or "/providers/mistral" in url else "openai"


def serves(backend) -> bool:
    if dialect(backend) == "gemini":
        return hasattr(backend, "generate")
    return hasattr(backend, "post_media") and backend.format == "openai" and backend.kind in ("api", "mock", "self_hosted")


def check(body: dict) -> None:
    unknown = sorted(set(body) - FIELDS)
    if unknown:
        raise MediaError(400, f"unknown field{'s' if len(unknown) > 1 else ''}: {', '.join(unknown)} (OpenAI's speech API fields only)")
    text = body.get("input")
    if not isinstance(text, str) or not text.strip():
        raise MediaError(400, "'input' is required: the text to speak")
    if len(text) > MAX_CHARACTERS:
        raise MediaError(400, f"'input' is {len(text):,} characters; the most is {MAX_CHARACTERS:,}")
    for f in ("voice", "instructions"):
        if body.get(f) is not None and not isinstance(body[f], str) and not (f == "voice" and isinstance(body[f], dict)):
            raise MediaError(400, f"'{f}' must be a string")
    if len(text) + len(body.get("instructions") or "") > MAX_CHARACTERS:  # it's sent and paid for like the text
        raise MediaError(400, f"'input' and 'instructions' are {len(text) + len(body['instructions']):,} characters together; "
                              f"the most is {MAX_CHARACTERS:,}")
    if body.get("response_format") not in (None, *FORMATS):
        raise MediaError(400, f"'response_format' must be one of {', '.join(FORMATS)}")
    if body.get("stream_format") not in (None, "audio"):
        raise MediaError(400, "streamed speech events (stream_format sse) aren't supported through the gateway yet; leave it out")
    speed = body.get("speed")
    if speed is not None and (not isinstance(speed, (int, float)) or not 0.25 <= speed <= 4):
        raise MediaError(400, "'speed' must be a number from 0.25 to 4")


def voice_name(body: dict) -> str | None:
    """The voice for a provider other than OpenAI: the request's, unless it's one of OpenAI's names (which the provider
    doesn't have), else the model's default voice (``defaults.voice``, set as ``_default_voice``); None: the provider's own."""
    v = body.get("voice")
    if isinstance(v, dict):
        v = v.get("id")
    if not v or str(v).lower() in OPENAI_VOICES:
        return body.get("_default_voice")
    return str(v)


def wav(pcm: bytes, rate: int = 24000, channels: int = 1, width: int = 2) -> bytes:
    """Raw little-endian PCM as a WAV file."""
    return b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * width,
                                                                                 channels * width, width * 8) + b"data" + struct.pack("<I", len(pcm)) + pcm


def seconds_of(audio: bytes, fmt: str, rate: int = 24000) -> float | None:
    """How long the audio is: PCM from its size (16-bit mono at ``rate``), any other format from the file."""
    if fmt == "pcm":
        return len(audio) / (rate * 2)
    from .transcription import duration

    return duration(audio)


# ------------------------------------------------------------------------------------------------ each provider

def mistral_request(body: dict, model: str) -> dict:
    if body.get("speed") not in (None, 1, 1.0):
        raise MediaError(400, "'speed' isn't something this model's provider (Mistral) takes")
    fmt = body.get("response_format") or "mp3"
    if fmt not in MISTRAL_FORMATS:
        raise MediaError(400, f"this model's provider (Mistral) makes {', '.join(MISTRAL_FORMATS)}, not {fmt}")
    out = {"model": model, "input": body["input"], "response_format": fmt}
    if (v := voice_name(body)):
        out["voice_id"] = v
    else:
        raise MediaError(400, "this model's provider (Mistral) needs a voice: name one of its voices in 'voice' (an id from its "
                              "voice list), or set the model's `defaults: {voice: ...}`")
    if body.get("instructions"):
        raise MediaError(400, "'instructions' isn't something this model's provider (Mistral) takes")
    return out


def gemini_request(body: dict) -> dict:
    if body.get("speed") not in (None, 1, 1.0):
        raise MediaError(400, "'speed' isn't something this model's provider (Google) takes: say it in 'instructions' instead")
    if (body.get("response_format") or "wav") not in ("wav", "pcm"):
        raise MediaError(400, "this model's provider (Google) makes 24 kHz PCM: ask for response_format wav or pcm")
    text = body["input"] if not body.get("instructions") else f"{body['instructions'].strip()}\n\n{body['input']}"
    speech: dict = {}
    if (v := voice_name(body)):
        speech = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": v}}}
    return {"contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {"responseModalities": ["AUDIO"], **({"speechConfig": speech} if speech else {})}}


def gemini_audio(resp: dict) -> tuple[bytes, int]:
    """The PCM in a generateContent reply, and its sample rate (from ``audio/L16;codec=pcm;rate=24000``)."""
    for cand in resp.get("candidates") or []:
        for part in (cand.get("content") or {}).get("parts") or []:
            blob = part.get("inlineData") or part.get("inline_data")
            if isinstance(blob, dict) and blob.get("data"):
                m = re.search(r"rate=(\d+)", str(blob.get("mimeType") or blob.get("mime_type") or ""))
                return base64.b64decode(blob["data"]), int(m.group(1)) if m else 24000
    raise MediaError(502, "the reply had no audio")


# ------------------------------------------------------------------------------------------------ the endpoint

async def build(gw, request, headers: dict, team) -> Job:
    try:
        body = json.loads(await request.body())
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise MediaError(400, "request body must be valid JSON")
    if not isinstance(body, dict):
        raise MediaError(400, "request body must be a JSON object")
    check(body)
    from .media import take_provider_options

    extra = take_provider_options(body, RESERVED)
    tags: dict = {"provider_options": "1"} if extra else {}
    if team.screening.secrets != "off":  # a key in the text isn't spoken aloud to a provider either
        redacted, found = gw.redact_secrets({"input": body["input"]}, team)
        body["input"], tags = redacted["input"], {**tags, **found}
    chars = len(body["input"])
    requested = str(body.get("model") or "speech")

    def bounds() -> tuple[float, float, int]:
        """(the longest the audio can be, the same with the instructions said too, the characters of text in), read
        when they're needed: the model's defaults (a speed, instructions) are in the request by then. A model priced by
        token takes the instructions as text in, and Gemini's are part of what it's given to say."""
        speed = float(body.get("speed") or 1)
        instructions = body.get("instructions") or ""
        return seconds_bound(body["input"]) / speed, seconds_bound(body["input"] + instructions) / speed, chars + len(instructions)

    async def send(backend, route):
        d = dialect(backend)
        if d == "mistral":
            return await backend.post_media("audio/speech", with_options(extra, mistral_request(body, route.model)))
        if d == "gemini":
            return await backend.generate(route.model, with_options(extra, gemini_request(body)))
        return await backend.post_media("audio/speech", with_options(extra, {
            **{k: v for k, v in body.items() if k not in ("model", "_default_voice")}, "model": route.model}))

    def settle(backend, route, answer) -> Outcome:
        d = dialect(backend)
        fmt = body.get("response_format") or ("wav" if d == "gemini" else "mp3")
        price = route.cost_price()
        rate = 24000
        tokens_in = tokens_out = 0
        if d == "gemini":
            pcm, rate = gemini_audio(answer.body or {})
            audio = pcm if fmt == "pcm" else wav(pcm, rate)
            meta = (answer.body or {}).get("usageMetadata") or {}
            tokens_in, tokens_out = int(meta.get("promptTokenCount") or 0), int(meta.get("candidatesTokenCount") or 0)
        elif d == "mistral":
            data = (answer.body or {}).get("audio_data")
            if not isinstance(data, str):
                raise MediaError(502, "the reply had no audio")
            audio = base64.b64decode(data)
        else:
            if answer.raw is None:
                raise MediaError(502, "the reply wasn't audio")
            audio = answer.raw
        audio_price = price.audio_output if price.audio_output is not None else price.output
        said, said_with_instructions, prompt_chars = bounds()
        estimated = False
        if price.per_character is not None:
            cost = chars * price.per_character
        elif tokens_in or tokens_out:
            cost = (tokens_in * price.input + tokens_out * audio_price) / 1e6
        elif price.per_second is not None:
            cost = (seconds_of(audio, fmt, rate) or said) * price.per_second
        elif price.input or audio_price:
            # Priced by token, and the provider reported none (an OpenAI-shaped server answers the audio alone): never
            # free. The audio out from its length (the worst case's when it can't be read), the text in from its own.
            seconds = seconds_of(audio, fmt, rate)
            tokens_out = math.ceil(seconds * AUDIO_TOKENS_PER_SECOND if seconds else said_with_instructions * AUDIO_TOKENS_PER_SECOND_BOUND)
            tokens_in = math.ceil(prompt_chars / CHARS_PER_TOKEN)
            cost = (tokens_in * price.input + tokens_out * audio_price) / 1e6
            estimated = True
        else:
            cost = 0.0
        media_type = MEDIA_TYPES[fmt] if d != "openai" else answer.headers.get("content-type") or MEDIA_TYPES[fmt]
        cached = {"type": media_type, "audio": base64.b64encode(audio).decode()}
        return Outcome(reply=replay(cached), cost=cost, units=chars, input_tokens=tokens_in, output_tokens=tokens_out, cacheable=cached,
                       tags=dict(ESTIMATED) if estimated else {})

    def worst(route) -> float:
        p = route.cost_price()
        said, said_with_instructions, prompt_chars = bounds()
        if p.per_character is not None:
            return chars * p.per_character
        if p.per_second is not None:
            return said * p.per_second
        audio_price = p.audio_output if p.audio_output is not None else p.output
        return (prompt_chars / CHARS_PER_TOKEN * p.input + said_with_instructions * AUDIO_TOKENS_PER_SECOND_BOUND * audio_price) / 1e6

    def key_fields() -> dict:
        return {k: v for k, v in body.items() if k not in ("model", "input")}

    cache_body = {**key_fields(), "input_sha256": hashlib.sha256(body["input"].encode()).hexdigest(), "provider_options": extra}

    def on_model(model) -> None:
        for k, v in (model.defaults or {}).items():
            if k == "voice":
                body["_default_voice"] = v
            elif k in FIELDS and k not in body:
                body[k] = v
        cache_body.update(key_fields())  # the cache keys what's sent: a changed default (the voice) isn't an old answer

    from .capabilities import asked

    return Job(kind="speech", requested=requested, serves=serves, send=send, settle=settle, worst=worst, asks=asked("speech", body),
               cache_body=cache_body, replay=replay, tags=tags, on_model=on_model)


def replay(cached: dict) -> Response:
    return Response(base64.b64decode(cached["audio"]), media_type=cached["type"])

