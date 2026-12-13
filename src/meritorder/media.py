"""The media endpoints: speech to text, text to speech, images and rerank (docs/03-routing.md#media-endpoints).

Each speaks the API its clients already use (OpenAI's for audio and images, Cohere's for rerank), and each is routed the
way embeddings and OCR are: a model of the endpoint's kind is never swapped for another, so a request goes only to the
backends serving the model it names (or its kind's tier, the cheapest), the cheapest healthy one first, with fallback.
Around that, the same as any request: the caller's key and team, the team's models and backends, the caller's data
policy, budgets and rate limits, the per-request cost limit on the worst case before sending, the ledger, and the
opt-in response cache.

What differs per endpoint is a ``Job``: how to send the request to a backend, what it may cost at most before it's sent,
and what it did cost once the provider answers. The endpoints' own modules build one (transcription.py, ...), and
``serve`` does the rest.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi.responses import JSONResponse, Response

from . import datapolicy

# The unit each media kind is counted in, on the ledger (``units``) and in reports.
UNITS = {"transcription": "second", "speech": "character", "image": "image", "rerank": "document"}
CACHE_MAX_BYTES = 4 * 1024 * 1024  # a reply bigger than this isn't kept in the response cache


class MediaError(Exception):
    def __init__(self, status: int, message: str, kind: str = "invalid_request_error"):
        super().__init__(message)
        self.status, self.message, self.kind = status, message, kind


class Spent(MediaError):
    """The provider answered, and charged for it, but there's nothing to give the caller: every image declined, an OCR
    reply cut off at the model's output limit. The request is answered with this error and recorded with what it cost.
    It isn't a backend failure, and no other route is tried: the same request would be paid for again."""

    def __init__(self, status: int, message: str, cost: float = 0.0, input_tokens: int = 0, output_tokens: int = 0,
                 kind: str = "invalid_request_error"):
        super().__init__(status, message, kind)
        self.cost, self.input_tokens, self.output_tokens = cost, input_tokens, output_tokens


@dataclass
class Outcome:
    """What a provider's answer comes to: the reply for the caller, what it cost, and what goes on the ledger."""

    reply: Response
    cost: float
    units: float = 0.0  # in the kind's unit (UNITS)
    input_tokens: int = 0
    output_tokens: int = 0
    cacheable: Any = None  # what the response cache keeps to answer the same request again (JSON), or None
    keep: bool = True  # False: not for the response cache, though it could be replayed (fewer images than asked for)
    headers: dict[str, str] = field(default_factory=dict)
    ledger: dict[str, Any] = field(default_factory=dict)  # more ledger fields for this kind (OCR's pages)
    tags: dict[str, str] = field(default_factory=dict)  # more ledger tags, known once it's answered (usage: estimated)
    # A streamed reply (a transcription with stream=true): its SSE bytes, as the provider sends them; ``reply`` is unused.
    # What it cost is known at its end: ``finish()`` then gives the Outcome's ledger fields (cost, units, tokens, tags).
    stream: Any = None
    finish: Callable[[], dict] | None = None


@dataclass
class Job:
    kind: str  # the model kind: transcription, speech, image, rerank
    requested: str  # the model the caller asked for, or the kind's tier
    serves: Callable[[Any], bool]  # a backend that can take this job
    send: Callable[[Any, Any], Awaitable[Any]]  # (backend, route) -> the provider's answer (UpstreamResponse)
    settle: Callable[[Any, Any, Any], Outcome]  # (backend, route, answer) -> Outcome
    worst: Callable[[Any], float | None]  # route -> the most this request can cost there; None: can't be told
    cache_body: dict | None = None  # the request as the response cache keys it; None: never cached
    tags: dict[str, str] = field(default_factory=dict)
    replay: Callable[[Any], Response] | None = None  # a cached answer (``Outcome.cacheable``) as a reply
    why_worst_unknown: str = ""  # said when the per-request limit refuses for want of a bound
    # Called with the model once it's known (its kind's tier resolved): fields the request left out, from its `defaults`.
    on_model: Callable[[Any], None] | None = None
    # (model, backend, route) -> why this route can't take the request as asked (an option its provider doesn't have),
    # or None. Such a route is skipped; when every route is, the request is refused with the reasons, not served less.
    route_ok: Callable[[Any, Any, Any], str | None] | None = None
    # The standard options this request asks for that not every model can honor (capabilities.asked): routes that can't
    # are skipped (capabilities.why_not), unless route_ok decides instead.
    asks: set[str] = field(default_factory=set)


# What `generationConfig` in provider_options can't set on Gemini's API: the gateway sets these from the standard options.
GEMINI_CONFIG_RESERVED = {"responseModalities": "", "candidateCount": "n", "imageConfig": "size", "speechConfig": "voice"}
ESTIMATED = {"usage": "estimated"}  # the ledger tag of a row whose cost is the gateway's estimate, not the provider's count


def check_provider_options(opts: Any, reserved: dict[str, str]) -> dict:
    """``provider_options`` checked (decision 88): an object of the provider's own options, none of them a field the
    endpoint has a standard option for or the gateway sets itself (the model, the input, what's billed, how the reply
    comes). ``reserved``: each such name -> the standard field to use instead ("" when there's none). A list field's
    ``name[]`` counts as ``name``."""
    if opts is None:
        return {}
    if not isinstance(opts, dict):
        raise MediaError(400, "'provider_options' must be an object: the provider's own options, sent to it as they are")
    for key in opts:
        name = key[:-2] if key.endswith("[]") else key
        if name in reserved:
            use = reserved[name]
            raise MediaError(400, f"provider_options can't set '{key}': " + (
                f"it's a standard option of this endpoint, so send it as the request's own '{use}'" if use else
                "the gateway sets it itself") + ". provider_options takes only the provider's options beyond the standard ones")
    config = opts.get("generationConfig")
    if config is not None:
        if not isinstance(config, dict):
            raise MediaError(400, "provider_options 'generationConfig' must be an object")
        for key in config:
            if key in GEMINI_CONFIG_RESERVED:
                use = GEMINI_CONFIG_RESERVED[key]
                raise MediaError(400, f"provider_options can't set 'generationConfig.{key}': " + (
                    f"send it as the request's own '{use}'" if use else "the gateway sets it itself"))
    return opts


def reserved_fields(fields: set[str], **others: str) -> dict[str, str]:
    """An endpoint's reserved provider_options names: its standard fields (each used as itself), and the names a
    provider gives them or the gateway sets (``others``: name -> the standard field to use, "" for none)."""
    return {**{f: f for f in fields if f != "provider_options"}, **others}


def take_provider_options(body: dict, reserved: dict[str, str] | None = None) -> dict:
    """A request's ``provider_options`` (decision 88): the provider's own options beyond the standard ones, taken out of
    the request to be merged into what's sent, as they are, under the gateway's own fields (``with_options``). One that
    names a standard or gateway-set field (``reserved``) is refused. A request using them is tagged ``provider_options``."""
    return check_provider_options(body.pop("provider_options", None), reserved or {})


def with_options(extra: dict, request: dict) -> dict:
    """What's sent: the provider's own options first, the gateway's fields over them, so an option can add to a request
    and never replace what the gateway set. Gemini's ``generationConfig`` is merged the same way, one level down."""
    out = {**extra, **request}
    if isinstance(extra.get("generationConfig"), dict) and isinstance(request.get("generationConfig"), dict):
        out["generationConfig"] = {**extra["generationConfig"], **request["generationConfig"]}
    return out


def tier_or_model(gw, kind: str, requested: str | None):
    """The model a request names, or with none, its kind's tier (the cheapest priced model of the kind, unless the
    configuration names one): a model of another kind isn't one."""
    model = gw.cfg.model(requested or kind)
    return model if model is not None and model.kind == kind else None


async def serve(gw, request, build: Callable[..., Awaitable[Job]]) -> Response:
    """One media request, from the caller's key to the ledger. ``build(gw, request, headers, team)`` reads and checks the
    request and returns its Job (or raises MediaError, or GatewayError from the gateway's own checks)."""
    from .auth import AuthError
    from .proxy import GatewayError

    t0 = time.monotonic()
    headers = {k.lower(): v for k, v in request.headers.items()}
    try:
        principal = await gw.authn.authenticate(headers)
    except AuthError as e:
        return gw.reject("openai", e.status, e.message, "authentication_error")
    team = gw.cfg.team(principal.team)
    headers = datapolicy.effective_headers(team, headers)  # the team's data policy, and the caller's (decision 72)
    try:
        job = await build(gw, request, headers, team)
    except MediaError as e:
        return gw.reject("openai", e.status, e.message, e.kind)
    except GatewayError as e:
        return gw.reject("openai", e.status, e.message, e.kind, e.headers)
    return await run(gw, principal, headers, job, t0)


async def run(gw, principal, headers: dict, job: Job, t0: float, fmt: str = "openai") -> Response:
    """A media Job for a caller already signed in, from its model to the ledger (``serve``, and chat requests that ask
    for an image: chat_images.py). ``fmt``: the client format errors are written in."""
    from . import alerts
    from .backends import BackendError
    from .config import other_version
    from .proxy import NEXT_BACKEND_ON, GatewayError, error_response, kind_for_status, request_tags
    from .response_cache import cache_key, wanted
    from .store import SAVINGS_FIELDS

    team = gw.cfg.team(principal.team)
    headers = datapolicy.effective_headers(team, headers)
    model = tier_or_model(gw, job.kind, job.requested)
    noun = {"image": "image generation", "ocr": "OCR"}.get(job.kind, job.kind)
    try:
        if model is None:
            raise GatewayError(404, f"{noun} model '{job.requested}' is not configured", "not_found_error")
        if not team.allows_model(model.name):
            raise GatewayError(403, f"model '{model.name}' is not allowed for team '{team.name}'", "permission_error")
        if job.on_model is not None:
            job.on_model(model)
        await gw.admit(principal, team, 0)
    except GatewayError as e:
        return gw.reject(fmt, e.status, e.message, e.kind, e.headers)

    picked = eligible(gw, team, headers, job, model, fmt)
    if not isinstance(picked, tuple):
        return picked
    routes, _ = picked
    policy = datapolicy.policy_for(team, headers)

    requested = job.requested
    upgraded_from = requested if requested != job.kind and other_version(model, requested) else None
    out_headers = {"x-meritorder-model": model.name, **({"x-meritorder-upgraded-from": requested} if upgraded_from else {})}
    tags = {**request_tags(headers, principal), **job.tags}

    def row(**kw) -> dict:
        r = {f: 0 for f in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "actual_cost",
                            "served_api_cost", "baseline_cost", "list_cost", *SAVINGS_FIELDS)}
        r.update(id=uuid.uuid4(), ts=datetime.now(UTC), user_id=principal.user_id, team=principal.team, key_id=principal.key_id,
                 session_id=None, tags=tags, client_format=job.kind, requested_model=requested, floor=None, served_model=model.name,
                 status=200, error=None, stream=False, upgraded=False, proxy_cache=False, units=0.0,
                 latency_ms=int((time.monotonic() - t0) * 1000), ttft_ms=None)
        r.update(kw)
        return r

    rc_key = None
    if job.cache_body is not None and job.replay is not None and wanted(team.response_cache, headers):
        rc_key = cache_key(job.kind, {**job.cache_body, "model": model.name}, principal.team, principal.user_id, team.response_cache)
        if (hit := await gw.state.get_json(rc_key)):
            saved = float(hit.get("cost") or 0) if "eval" not in tags else 0.0
            r = row(backend="response-cache", backend_kind="cache", upstream_model=None, baseline_cost=saved, savings_response_cache=saved)
            gw.observe(r)
            gw.spawn(gw.ledger_queue.write(r))
            reply = job.replay(hit["response"])
            reply.headers.update({**out_headers, "x-meritorder-backend": "response-cache", "x-meritorder-request-id": str(r["id"]),
                                  "x-meritorder-cost-usd": "0.000000", "x-meritorder-savings-usd": f"{saved:.6f}"})
            return reply

    last: BackendError | None = None
    refused: MediaError | None = None  # a backend that can't take this request as asked: another may
    for route in routes[: gw.cfg.routing.max_attempts]:
        backend = gw.backends[route.backend]
        inflight = getattr(gw, "inflight", None)
        # A GPU's requests in flight are counted, so on_gpu sees it full and the next request goes to an API.
        release = inflight.acquire(backend.name, backend.cfg.timeout_seconds + 60) if inflight is not None and backend.kind == "self_hosted" else None
        try:
            try:
                answer = await job.send(backend, route)
            finally:
                if release is not None:
                    release()
        except MediaError as e:
            refused = e
            continue
        except BackendError as e:
            last = e
            if e.retryable or e.status in NEXT_BACKEND_ON:
                gw.backend_failed(backend, route.model, e, model, principal.user_id)
                continue
            break
        try:
            done = job.settle(backend, route, answer)
        except Spent as e:  # answered and charged, with nothing to return: on the ledger with its cost, and not a failure
            if backend.record_success(route.model):
                gw.spawn(alerts.recovered(gw.state, backend.name, None))
                gw.spawn(alerts.recovered(gw.state, backend.name, route.model))
            r = row(upstream_model=route.model, backend=backend.name, backend_kind=backend.kind, status=e.status,
                    error=(datapolicy.keepable(e.message, datapolicy.no_content_kept(policy), backend.cfg) or "")[:500],
                    input_tokens=e.input_tokens, output_tokens=e.output_tokens, actual_cost=e.cost, served_api_cost=e.cost,
                    baseline_cost=e.cost, list_cost=e.cost, latency_ms=int((time.monotonic() - t0) * 1000))
            gw.observe(r, spend_keys=gw.spend_keys(principal))
            gw.spawn(gw.ledger_queue.write(r))
            reply = error_response(fmt, e.status, e.message, e.kind)
            reply.headers.update({**out_headers, "x-meritorder-backend": backend.name, "x-meritorder-request-id": str(r["id"]),
                                  "x-meritorder-cost-usd": f"{e.cost:.8f}"})
            return reply
        except BackendError as e:
            last = e
            if e.retryable or e.status in NEXT_BACKEND_ON:
                gw.backend_failed(backend, route.model, e, model, principal.user_id)
                continue
            break
        except MediaError as e:  # the provider answered with something the gateway can't read
            last = BackendError(502, f"{backend.name}: {e.message}", retryable=True)
            gw.backend_failed(backend, route.model, last, model, principal.user_id)
            continue
        if backend.record_success(route.model):
            gw.spawn(alerts.recovered(gw.state, backend.name, None))
            gw.spawn(alerts.recovered(gw.state, backend.name, route.model))
        if done.stream is not None:
            return streamed(gw, principal, done, answer, row, tags, backend, route,
                            {**out_headers, **done.headers, "x-meritorder-backend": backend.name})
        cost = done.cost
        r = row(upstream_model=route.model, backend=backend.name, backend_kind=backend.kind, units=float(done.units),
                tags={**tags, **done.tags}, input_tokens=done.input_tokens, output_tokens=done.output_tokens, actual_cost=cost, served_api_cost=cost,
                baseline_cost=cost, list_cost=cost, latency_ms=int((time.monotonic() - t0) * 1000), **done.ledger)
        gw.observe(r, spend_keys=gw.spend_keys(principal))
        gw.spawn(gw.ledger_queue.write(r))
        if rc_key and done.keep and done.cacheable is not None and len(json.dumps(done.cacheable)) <= CACHE_MAX_BYTES:
            gw.spawn(gw.state.set_json(rc_key, {"response": done.cacheable, "cost": cost, "model": model.name}, team.response_cache.ttl_seconds))
        done.reply.headers.update({**out_headers, **done.headers, "x-meritorder-backend": backend.name,
                                   "x-meritorder-request-id": str(r["id"]), "x-meritorder-cost-usd": f"{cost:.8f}"})
        return done.reply
    if last is None and refused is not None:
        return gw.reject(fmt, refused.status, refused.message, refused.kind)
    if last is None:
        return gw.reject(fmt, 503, f"no healthy backend serves '{model.name}'", "overloaded_error")
    return error_response(fmt, last.status, last.message, kind_for_status(last.status))


def streamed(gw, principal, done: Outcome, answer, row, tags: dict, backend, route, headers: dict) -> Response:
    """A streamed media reply: the events as they come, and its ledger row once it has ended, however it ends (the
    client gone: 499, with what the provider will bill all the same)."""
    import asyncio

    from fastapi.responses import StreamingResponse

    async def body():
        status, error = 200, None
        try:
            async for chunk in done.stream:
                yield chunk
        except asyncio.CancelledError:
            status, error = 499, "client disconnected"
            raise
        except Exception as e:  # noqa: BLE001 (the provider's stream broke: the client has what came)
            status, error = 502, f"{backend.name}: the stream broke ({type(e).__name__})"
        finally:
            fin = done.finish() if done.finish is not None else {}
            cost = float(fin.get("cost") or 0.0)
            r = row(upstream_model=route.model, backend=backend.name, backend_kind=backend.kind, units=float(fin.get("units") or 0),
                    tags={**tags, **(fin.get("tags") or {})}, input_tokens=int(fin.get("input_tokens") or 0),
                    output_tokens=int(fin.get("output_tokens") or 0), actual_cost=cost, served_api_cost=cost, baseline_cost=cost,
                    list_cost=cost, stream=True, status=status, error=error)
            gw.observe(r, spend_keys=gw.spend_keys(principal))
            gw.spawn(gw.ledger_queue.write(r))
            await answer.aclose()

    return StreamingResponse(body(), media_type="text/event-stream", headers={**headers, "cache-control": "no-cache"})


def eligible(gw, team, headers: dict, job: Job, model, fmt: str = "openai", cost_limit: bool = True):
    """The routes a request may go to, best first, and the most it can cost on each: ``(routes, worst)`` keyed by
    ``id(route)``, or the refusal (a Response) when none may. The team's backends, the job's options (capabilities, its
    ``route_ok``), the team's and the caller's data policy (a HIPAA team's reach only ``hipaa: true`` backends), prices, and the per-request cost limit (unless ``cost_limit`` is False: a live
    session, which holds it as it goes, realtime.py), then health. Media requests (``run``) and live transcription
    sessions (realtime.py) both choose here, so a rule added to one applies to both."""
    from . import capabilities
    from .config import needs_price, unpriced_message

    now = time.time()
    usable = [r for r in model.routes if r.backend in gw.backends and job.serves(gw.backends[r.backend])
              and gw.backends[r.backend].available and gw.backends[r.backend].healthy(now) and team.allows_backend(r.backend)]
    route_ok = job.route_ok or (lambda m, b, r: capabilities.why_not(job.kind, m, b, r, job.asks)) if (job.route_ok or job.asks) else None
    if route_ok is not None:
        why_not = {r.backend: no for r in usable if (no := route_ok(model, gw.backends[r.backend], r))}
        usable = [r for r in usable if r.backend not in why_not]
        if why_not and not usable:
            # Each route with its reason: the option by the name the request uses, and whose API it is that lacks it.
            reasons = "; ".join(f"on backend '{b}', {no}" for b, no in why_not.items())
            hint = ""
            if job.asks:
                others = [n for n in capabilities.models_that_can(job.kind, gw.cfg, gw.backends, job.asks) if n != model.name]
                hint = f". Models that can: {', '.join(others)}" if others else ". No other model configured here can"
            return gw.reject(fmt, 400, f"'{model.name}' can't take this request as asked: {reasons}{hint}", "invalid_request_error")
    if (policy := datapolicy.policy_for(team, headers)) is not None:  # the team's and the caller's data policy (decision 72)
        why = {r.backend: no for r in usable if (no := policy.refuses(gw.backends[r.backend].cfg))}
        usable = [r for r in usable if r.backend not in why]
        if why and not usable:
            return gw.reject(fmt, 403, datapolicy.refusal(policy, why), "permission_error")
    unpriced = [r for r in usable if needs_price(r, gw.backends[r.backend].kind)]
    usable = [r for r in usable if r not in unpriced]
    if unpriced and not usable:
        return gw.reject(fmt, 503, unpriced_message(model.name, unpriced), "overloaded_error")
    worst = {id(r): job.worst(r) for r in usable}
    if cost_limit and (max_usd := gw.cfg.safeguards.max_request_usd) is not None and usable:
        within = [r for r in usable if (w := worst[id(r)]) is not None and w <= max_usd]
        if not within:
            known = [w for r in usable if (w := worst[id(r)]) is not None]
            if not known:
                return gw.reject(fmt, 400, f"this request's cost can't be bounded before it's sent ({job.why_worst_unknown}), and "
                                                f"there's a ${max_usd:,.2f} per-request limit", "invalid_request_error")
            hint = f"; {job.why_worst_unknown}" if job.why_worst_unknown else ""
            return gw.reject(fmt, 400, f"this request could cost ${min(known):,.4f}, above the ${max_usd:,.2f} per-request limit{hint}",
                             "invalid_request_error")
        usable = within
    # A model in its own cool-down on a backend (rate limited there, a Retry-After) is skipped like the backend's own; when
    # every route is over capacity, the one that frees up first is tried rather than refuse (the embeddings rule).
    def on_gpu(r) -> bool:
        """A self-hosted replica that's up (a backend is available only while its deployment is warm) and not full: the
        GPU is already paid for, so it goes first, and the APIs take the overflow (docs/05-gpu-autoscaling.md#overflow).
        Full: max_concurrency requests in flight per replica, counted by this gateway."""
        b = gw.backends[r.backend]
        if b.kind != "self_hosted":
            return False
        cap, inflight = b.cfg.max_concurrency, getattr(gw, "inflight", None)
        return not (cap and inflight is not None and inflight.count(b.name) >= cap * max(1, getattr(b, "replicas", 1) or 1))

    routes = sorted((r for r in usable if gw.backends[r.backend].healthy(now, r.model)),
                    key=lambda r: (not on_gpu(r), not r.priced, worst[id(r)] if worst[id(r)] is not None else float("inf")))
    if not routes:
        busy = [(o.until, r) for r in usable if (o := gw.backends[r.backend].skipped(now, r.model)) and o.capacity]
        routes = [r for _, r in sorted(busy, key=lambda x: x[0])]
    return routes, worst


def json_reply(data: Any) -> Response:
    return JSONResponse(data)
