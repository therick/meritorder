"""Speech to text: ``POST /v1/audio/transcriptions`` (decision 86, docs/guides/routing.md#speech-to-text).

OpenAI's transcription API (a multipart upload: ``file``, ``model``, ``language``, ``prompt``, ``response_format``, ...),
so OpenAI's SDKs, LiteLLM and anything else that speaks it work unchanged. Behind it, two kinds of provider:

* OpenAI's own API shape (OpenAI, Azure OpenAI, a self-hosted vLLM or Whisper server): the request goes as it came;
* Mistral's (Voxtral, on Mistral's API or in Microsoft Foundry), which answers JSON only and names some options its own
  way: the gateway asks it for segments when the reply needs them, and writes the reply in the format asked for
  (``json``, ``text``, ``verbose_json``, ``srt``, ``vtt``, ``diarized_json``). ``keywords`` become its ``context_bias``,
  ``known_speaker_names[]`` with ``known_speaker_references[]`` its ``speaker_references`` (and ``diarize``).

Priced by the second of audio heard, or by token where the provider bills tokens and reports them (GPT-4o Transcribe).
The audio's length is read from the file before it's sent (``tinytag``: WAV, MP3, M4A, FLAC, Ogg/Opus, ...), so the
per-request cost limit applies to it; what's charged is what the provider reports, else that length. A file whose length
can't be read (WebM, say) is taken as the longest it could be at 8 kbit/s, before sending and, when the provider reports
no length either (a ``text``, ``srt`` or ``vtt`` reply), for the charge: that row is tagged ``usage: estimated``.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
from typing import Any

from fastapi.responses import JSONResponse, Response

from .media import ESTIMATED, Job, MediaError, Outcome, reserved_fields, with_options

FORMATS = ("json", "text", "srt", "verbose_json", "vtt", "diarized_json")
STREAM_FORMATS = ("json", "text", "diarized_json")  # with stream=true: OpenAI streams these as transcript.text.* events
# OpenAI's fields, beside ``file``; a list field may come as ``name[]`` or ``name``.
FIELDS = {"model", "language", "prompt", "response_format", "temperature", "timestamp_granularities", "include", "chunking_strategy",
          "known_speaker_names", "known_speaker_references", "keywords", "languages", "stream", "provider_options"}
LISTS = {"timestamp_granularities", "include", "known_speaker_names", "known_speaker_references", "keywords", "languages"}
OBJECTS = {"chunking_strategy"}  # an object field: JSON in one part, or a part per key (``chunking_strategy[type]``), as OpenAI's SDKs send it
_KEYED = re.compile(r"^(\w+)\[(\w+)\]$")
# A form field may be this long, but a speaker's reference clip (a data URI of a few seconds of audio) this long.
MAX_FIELD_BYTES = 1024 * 1024
MAX_REFERENCE_BYTES = 8 * 1024 * 1024
# What provider_options can't set (decision 88): the standard fields, and what Mistral calls them.
RESERVED = reserved_fields(FIELDS, file="file", context_bias="keywords", speaker_references="known_speaker_references",
                           diarize="response_format")
# Mistral's transcription API takes these (after translation); any other option is refused for a Mistral model, not dropped.
MISTRAL_TAKES = {"model", "language", "temperature", "timestamp_granularities", "keywords", "known_speaker_names",
                 "known_speaker_references", "response_format"}
MIN_BYTES_PER_SECOND = 1000  # 8 kbit/s: the least an audio file plausibly holds per second, for a file whose length can't be read
AUDIO_TOKENS_PER_SECOND = 10  # OpenAI's audio input: about one token per 100 ms, for a token price with no tokens reported
TEXT_TOKENS_PER_SECOND = 4  # the most a transcript says per second of speech, near enough, for the worst case


def dialect(backend) -> str:
    """Whose transcription API a backend speaks: Mistral's (its own API, or its models in Foundry), else OpenAI's."""
    url = (getattr(backend.cfg, "base_url", None) or "").lower()
    return "mistral" if "api.mistral.ai" in url or "/providers/mistral" in url else "openai"


def serves(backend) -> bool:
    from .realtime_upstreams import live_only

    return hasattr(backend, "post_media") and backend.format == "openai" and backend.kind in ("api", "mock", "self_hosted") \
        and getattr(backend.cfg, "api", "chat") != "gemini" and not live_only(backend)


def duration(data: bytes) -> float | None:
    """The audio's length in seconds, from the file itself; None when its format isn't one tinytag reads."""
    from tinytag import TinyTag

    try:
        seconds = TinyTag.get(file_obj=io.BytesIO(data)).duration
    except Exception:  # an unknown or broken file: tinytag raises its own errors, and others from a truncated one
        return None
    return float(seconds) if seconds and seconds > 0 else None


async def read_form(request) -> tuple[dict, tuple[str, bytes, str]]:
    ctype = (request.headers.get("content-type") or "").lower()
    if not ctype.startswith("multipart/form-data"):
        raise MediaError(400, "send the audio as a multipart form, with the file as 'file' (curl -F file=@talk.mp3 -F model=transcription)")
    try:
        form = await request.form(max_files=1 + 4, max_fields=64, max_part_size=MAX_REFERENCE_BYTES)
    except Exception as e:  # a malformed form, or too many parts
        raise MediaError(400, f"couldn't read the form: {e}")
    fields: dict[str, Any] = {}
    upload = None
    for name, value in form.multi_items():
        if name == "file":
            upload = value
            continue
        key = name[:-2] if name.endswith("[]") else name
        sub = None
        if (m := _KEYED.match(name)) and m.group(1) in OBJECTS:  # chunking_strategy[type]=server_vad
            key, sub = m.group(1), m.group(2)
        if key not in FIELDS:
            raise MediaError(400, f"unknown field '{name}' (OpenAI's transcription API fields only)")
        if not isinstance(value, str):
            raise MediaError(400, f"'{name}' must be a form field, not a file (only 'file' is one)")
        if len(value) > (MAX_REFERENCE_BYTES if key == "known_speaker_references" else MAX_FIELD_BYTES):
            raise MediaError(400, f"'{name}' is too long")
        if sub is not None:
            held = fields.setdefault(key, {})
            if not isinstance(held, dict) or sub in held:
                raise MediaError(400, f"'{key}' is given twice")
            held[sub] = _scalar(value)
        elif key in LISTS:
            fields.setdefault(key, []).append(str(value))
        elif key in fields:
            raise MediaError(400, f"'{key}' is given twice")
        else:
            fields[key] = str(value)
    if upload is None or isinstance(upload, str):
        raise MediaError(400, "send the audio as the form field 'file' (curl -F file=@talk.mp3)")
    data = await upload.read()
    if not data:
        raise MediaError(400, "the uploaded file is empty")
    return fields, (getattr(upload, "filename", None) or "audio", data, getattr(upload, "content_type", None) or "application/octet-stream")


def _scalar(value: str) -> Any:
    """A form value inside an object field as JSON would have it: a number or a boolean where it reads as one."""
    try:
        return json.loads(value) if re.fullmatch(r"-?\d+(\.\d+)?|true|false|null", value) else value
    except json.JSONDecodeError:
        return value


def check(fields: dict) -> None:
    fmt = fields.get("response_format") or "json"
    if fmt not in FORMATS:
        raise MediaError(400, f"'response_format' must be one of {', '.join(FORMATS)}")
    if str(fields.pop("stream", None) or "").lower() in ("true", "1") and fmt not in STREAM_FORMATS:
        raise MediaError(400, f"stream=true gives the transcript as text events: response_format {', '.join(STREAM_FORMATS)}, not {fmt}")
    if "temperature" in fields:
        try:
            float(fields["temperature"])
        except ValueError:
            raise MediaError(400, "'temperature' must be a number")
    if fields.get("chunking_strategy") not in (None, "auto") and not isinstance(fields["chunking_strategy"], dict):
        try:
            fields["chunking_strategy"] = json.loads(fields["chunking_strategy"])
        except json.JSONDecodeError:
            fields["chunking_strategy"] = None
        if not isinstance(fields["chunking_strategy"], dict):
            raise MediaError(400, "'chunking_strategy' must be \"auto\" or a JSON object")
    if len(fields.get("known_speaker_names") or []) != len(fields.get("known_speaker_references") or []):
        raise MediaError(400, "give 'known_speaker_names[]' and 'known_speaker_references[]' in pairs")


# ------------------------------------------------------------------------------------------------ Mistral's dialect

def mistral_request(fields: dict) -> dict:
    """OpenAI's fields as Mistral's: the options it has under its own names, and segments when the reply needs them."""
    extra = sorted(k for k in fields if k not in MISTRAL_TAKES)
    if extra:
        raise MediaError(400, f"{', '.join(extra)}: not something this model's provider (Mistral) takes")
    fmt = fields.get("response_format") or "json"
    out: dict[str, Any] = {k: fields[k] for k in ("language", "temperature") if k in fields}
    grains = list(fields.get("timestamp_granularities") or [])
    if fmt in ("srt", "vtt", "verbose_json", "diarized_json") and "segment" not in grains:
        grains.append("segment")
    if grains:
        out["timestamp_granularities"] = grains
    if fields.get("keywords"):
        out["context_bias"] = list(fields["keywords"])
    names = fields.get("known_speaker_names") or []
    if names:
        out["speaker_references"] = dict(zip(names, fields.get("known_speaker_references") or []))
    if names or fmt == "diarized_json":
        out["diarize"] = True
    return out


def _stamp(seconds: float, sep: str) -> str:
    ms = int(round(max(0.0, seconds) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def subtitles(segments: list[dict], fmt: str) -> str:
    cues = [(float(s.get("start") or 0), float(s.get("end") or 0), str(s.get("text") or "").strip()) for s in segments]
    if fmt == "srt":
        return "".join(f"{i}\n{_stamp(a, ',')} --> {_stamp(b, ',')}\n{t}\n\n" for i, (a, b, t) in enumerate(cues, 1))
    return "WEBVTT\n\n" + "".join(f"{_stamp(a, '.')} --> {_stamp(b, '.')}\n{t}\n\n" for a, b, t in cues)


def from_mistral(body: dict, fmt: str) -> tuple[Any, str]:
    """Mistral's reply in the format asked for: (the reply, its media type)."""
    text = str(body.get("text") or "")
    segments = [s for s in body.get("segments") or [] if isinstance(s, dict)]
    seconds = (body.get("usage") or {}).get("prompt_audio_seconds")
    usage = {"type": "duration", "seconds": seconds} if seconds is not None else None
    if fmt == "text":
        return text, "text/plain; charset=utf-8"
    if fmt in ("srt", "vtt"):
        return subtitles(segments, fmt), "text/plain; charset=utf-8" if fmt == "srt" else "text/vtt; charset=utf-8"
    if fmt == "verbose_json":
        return {"task": "transcribe", "language": body.get("language"), "duration": seconds, "text": text,
                "segments": [{"id": i, "start": s.get("start"), "end": s.get("end"), "text": s.get("text")} for i, s in enumerate(segments)],
                **({"usage": usage} if usage else {})}, "application/json"
    if fmt == "diarized_json":
        return {"task": "transcribe", "duration": seconds, "text": text,
                "segments": [{"id": f"seg_{i}", "start": s.get("start"), "end": s.get("end"), "speaker": s.get("speaker_id"),
                              "text": s.get("text"), "type": "transcript.text.segment"} for i, s in enumerate(segments)],
                **({"usage": usage} if usage else {})}, "application/json"
    return {"text": text, **({"usage": usage} if usage else {})}, "application/json"


# ------------------------------------------------------------------------------------------------ cost

def cost_of(price, seconds: float | None, usage: dict | None) -> float:
    """What a transcription cost: by its tokens where the provider reports them and the price has a token price, else by
    the second (at the per-second price, or at the audio token price and about ten tokens a second)."""
    usage = usage or {}
    tokens_priced = price.audio_input is not None or price.input or price.output
    if usage.get("type") == "tokens" and tokens_priced:
        details = usage.get("input_token_details") or {}
        audio = int(details.get("audio_tokens") if details.get("audio_tokens") is not None else usage.get("input_tokens") or 0)
        text = int(details.get("text_tokens") or 0)
        audio_price = price.audio_input if price.audio_input is not None else price.input
        return (audio * audio_price + text * price.input + int(usage.get("output_tokens") or 0) * price.output) / 1e6
    if seconds is None:
        return 0.0
    if price.per_second is not None:
        return seconds * price.per_second
    audio_price = price.audio_input if price.audio_input is not None else price.input
    return seconds * (AUDIO_TOKENS_PER_SECOND * audio_price + TEXT_TOKENS_PER_SECOND * price.output) / 1e6


def reported_seconds(body: Any) -> float | None:
    if not isinstance(body, dict):
        return None
    usage = body.get("usage") or {}
    for v in (usage.get("seconds") if usage.get("type") == "duration" else None, usage.get("prompt_audio_seconds"), body.get("duration")):
        if isinstance(v, (int, float)) and v >= 0:
            return float(v)
    return None


def tokens_of(usage: dict | None) -> tuple[int, int]:
    if not usage or usage.get("type") != "tokens":
        return 0, 0
    return int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)


async def build(gw, request, headers: dict, team) -> Job:
    fields, (filename, data, mime) = await read_form(request)
    if "provider_options" in fields:  # a form field holding a JSON object
        try:
            fields["provider_options"] = json.loads(fields["provider_options"])
        except json.JSONDecodeError:
            raise MediaError(400, "'provider_options' must be a JSON object")
    from .media import take_provider_options

    extra = take_provider_options(fields, RESERVED)
    streaming = str(fields.get("stream") or "").lower() in ("true", "1")
    check(fields)
    fmt = fields.get("response_format") or "json"
    measured = await asyncio.to_thread(duration, data)
    bound = measured if measured is not None else len(data) / MIN_BYTES_PER_SECOND
    requested = fields.get("model") or "transcription"

    async def send(backend, route):
        if dialect(backend) == "mistral":
            upstream = mistral_request(fields)
        else:  # OpenAI's API names a list field with brackets (timestamp_granularities[]), as its SDKs send it
            upstream = {f"{k}[]" if k in LISTS else k: v for k, v in fields.items() if k != "model"}
        if streaming:
            return await backend.post_media("audio/transcriptions", with_options(extra, {**upstream, "model": route.model, "stream": True}),
                                            files={"file": (filename, data, mime)}, stream=True)
        return await backend.post_media("audio/transcriptions", with_options(extra, {**upstream, "model": route.model}),
                                        files={"file": (filename, data, mime)})

    def settle_stream(route, answer) -> Outcome:
        """stream=true: OpenAI's transcript.text.delta and transcript.text.done events as they come (a server that answers
        Chat Completions-style chunks has them written as those; one that answers the whole transcript, as one delta and
        done). Billed at the end, by what transcript.text.done reports, else the file's length."""
        seen: dict = {"usage": None, "done": False}

        async def events():
            from .formats.sse import event

            if answer.events is None:  # the server ignored stream: the whole transcript, as the two events
                body = answer.body if isinstance(answer.body, dict) else {"text": (answer.raw or b"").decode("utf-8", "replace")}
                seen["usage"], seen["done"] = body.get("usage"), True
                text = str(body.get("text") or "")
                yield event({"type": "transcript.text.delta", "delta": text}).encode()
                yield event({"type": "transcript.text.done", "text": text, **({"usage": body["usage"]} if body.get("usage") else {})}).encode()
                return
            words: list[str] = []  # only for a server that never sends transcript.text.done (to write one): this request's, in memory
            async for ev in answer.events:
                data = ev.json()
                if data is None:
                    continue
                if data.get("type") is None and isinstance(data.get("choices"), list):  # vLLM's transcription.chunk
                    delta = ((data["choices"][0] if data["choices"] else {}).get("delta") or {}).get("content")
                    if data.get("usage"):
                        seen["usage"] = {"type": "tokens", "input_tokens": data["usage"].get("prompt_tokens", 0),
                                         "output_tokens": data["usage"].get("completion_tokens", 0)}
                    if not delta:
                        continue
                    words.append(delta)
                    data = {"type": "transcript.text.delta", "delta": delta}
                elif data.get("type") == "transcript.text.delta":
                    words.append(str(data.get("delta") or ""))
                elif data.get("type") == "transcript.text.done":
                    seen["usage"], seen["done"] = data.get("usage") or seen["usage"], True
                    words = []
                yield event(data).encode()
            if not seen["done"]:
                yield event({"type": "transcript.text.done", "text": "".join(words),
                             **({"usage": seen["usage"]} if seen["usage"] else {})}).encode()

        def finish() -> dict:
            usage = seen["usage"] if isinstance(seen["usage"], dict) else None
            reported = reported_seconds({"usage": usage}) if usage else None
            seconds = reported if reported is not None else bound
            estimated = reported is None and measured is None and (usage or {}).get("type") != "tokens"
            tokens_in, tokens_out = tokens_of(usage)
            return {"cost": cost_of(route.cost_price(), seconds, usage), "units": seconds, "input_tokens": tokens_in,
                    "output_tokens": tokens_out, "tags": dict(ESTIMATED) if estimated else {}}

        return Outcome(reply=Response(), cost=0.0, stream=events(), finish=finish,
                       headers={"x-meritorder-audio-seconds": f"{bound:.1f}"} if measured is not None else {})

    def settle(backend, route, answer) -> Outcome:
        if streaming:
            return settle_stream(route, answer)
        if dialect(backend) == "mistral":
            if not isinstance(answer.body, dict):
                raise MediaError(502, "the transcription reply wasn't JSON")
            reported = reported_seconds(answer.body)
            usage = None
            reply, ctype = from_mistral(answer.body, fmt)
        else:
            reported = reported_seconds(answer.body)
            usage = (answer.body or {}).get("usage") if isinstance(answer.body, dict) else None
            if answer.body is not None:
                reply, ctype = answer.body, "application/json"
            else:
                reply, ctype = (answer.raw or b"").decode("utf-8", "replace"), answer.headers.get("content-type") or "text/plain; charset=utf-8"
        # The provider's length, else the file's, else the longest the file could be (the bound the per-request limit
        # used): a file tinytag can't read, answered as plain text, is never free.
        seconds = reported if reported is not None else bound
        estimated = reported is None and measured is None and (usage or {}).get("type") != "tokens"
        tokens_in, tokens_out = tokens_of(usage)
        cost = cost_of(route.cost_price(), seconds, usage)
        cached = {"type": ctype, "body": reply}
        return Outcome(reply=replay(cached), cost=cost, units=seconds, input_tokens=tokens_in, output_tokens=tokens_out,
                       cacheable=cached, headers={"x-meritorder-audio-seconds": f"{seconds:.1f}"}, tags=dict(ESTIMATED) if estimated else {})

    def worst(route) -> float | None:
        p = route.cost_price()
        if p.per_second is not None:
            return bound * p.per_second
        audio_price = p.audio_input if p.audio_input is not None else p.input
        return bound * (AUDIO_TOKENS_PER_SECOND * audio_price + TEXT_TOKENS_PER_SECOND * p.output) / 1e6

    from .capabilities import asked

    from .capabilities import language_refusal, why_not

    asks = asked("transcription", fields) | ({"stream"} if streaming else set())

    def route_ok(model, backend, route) -> str | None:
        return why_not("transcription", model, backend, route, asks) or language_refusal(model, fields.get("language"))

    return Job(kind="transcription", requested=requested, serves=serves, send=send, settle=settle, worst=worst, asks=asks,
               route_ok=route_ok, replay=replay, why_worst_unknown="", tags={"provider_options": "1"} if extra else {},
               # a streamed reply isn't kept for the response cache
               cache_body=None if streaming else {**{k: v for k, v in fields.items() if k != "model"},
                                                  "file_sha256": hashlib.sha256(data).hexdigest(), "provider_options": extra})


def replay(cached: dict) -> Response:
    body, ctype = cached["body"], cached["type"]
    if isinstance(body, (dict, list)):
        return JSONResponse(body)
    return Response(str(body), media_type=ctype)
