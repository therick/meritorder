from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import AsyncIterator, Awaitable, Callable

from ..config import BackendConfig, batch_api
from ..formats.sse import SSEEvent

RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
CAPACITY_STATUS = {429, 503, 529}  # this model is busy here; others on the same backend usually aren't
# Failures that say something about one model on a backend (its capacity, its deployment) rather than the
# backend as a whole (its credentials, its network). Only these skip just that model.
MODEL_SCOPED_STATUS = CAPACITY_STATUS | {404, 408, 409, 425, 500}
MAX_CAPACITY_WAIT = 300.0
# A 403 or 404 is often about one request (input the provider's moderation flagged, a file or previous response it
# doesn't know), so one of them must not stop everyone's traffic. Unless it plainly is about the key (403) or the model
# (404), it opens the shared breaker only after SOFT_FAILURES of them from at least SOFT_PRINCIPALS different callers
# within SOFT_WINDOW seconds, with no success in between. A caller nobody named isn't counted as one of them.
# Where there is one caller (a service key, one person's install) that never happens, so it also opens after
# SOFT_IN_A_ROW of them in a row with no success in between, whoever sent them (routing.breaker_soft_failures). An
# opening that only the in-a-row rule made (one caller's requests may be all it is) lasts SOFT_IN_A_ROW_WAIT seconds,
# every time, and the run starts again from nothing: one caller can't keep a backend away from the others for longer
# and longer.
SOFT_FAILURES = 3
SOFT_PRINCIPALS = 2
SOFT_WINDOW = 300.0
SOFT_IN_A_ROW = 10
SOFT_IN_A_ROW_WAIT = 60.0
_CREDENTIALS = re.compile(r"api[ _-]?key|credential|permission|authori[sz]|authenticat|access[ _]?denied|billing|subscription", re.IGNORECASE)
_MODEL_MISSING = re.compile(r"not available for this (account|model)|enable access to this model|\b(model|deployment|engine)\b.{0,80}(not found|not exist|no such|unknown|not deployed)|"
                            r"(not found|not exist|no such|unknown).{0,40}\b(model|deployment|engine)\b|model_not_found|deploymentnotfound",
                            re.IGNORECASE)


def about_the_backend(status: int, message: str = "", body: dict | None = None, model: str | None = None) -> bool:
    """Whether a 401, 403 or 404 says the backend (its key, its model) is broken for everyone, as opposed to refusing
    this one request. A 401 always does. A 403 does when it speaks of the key, permissions or the account; a 404 when
    it speaks of the model or deployment (or names the model sent). With no message at all, it's taken as the backend's."""
    if status == 401:
        return True
    error = body.get("error") if isinstance(body, dict) else None
    extra = json.dumps({k: error.get(k) for k in ("type", "code", "status")}, default=str) if isinstance(error, dict) else ""
    text = f"{message or ''} {extra}".strip()
    if not text:
        return True
    if status == 403:
        return bool(_CREDENTIALS.search(text))
    if status == 404:
        return bool(_MODEL_MISSING.search(text)) or bool(model and model.lower() in text.lower())
    return True


class BackendError(Exception):
    def __init__(self, status: int, message: str, body: dict | None = None, retryable: bool = False,
                 retry_after: float | None = None, unreachable: bool = False, said: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        # The provider's own words, without the backend's name or the gateway's filler ("" when it sent none); None when
        # the error isn't a provider's answer. What a 403 or 404 is about is read from these (about_the_backend).
        self.said = said
        self.body = body
        self.retryable = retryable
        self.retry_after = retry_after  # seconds, from the provider's Retry-After header
        self.unreachable = unreachable  # no connection could be made (nothing was sent)
        # What a stream read whole had sent before it failed (a UsageTracker): the provider bills it though no reply was
        # made of it, so the attempt gets a ledger row (http._collect sets it, the proxy's failure branch records it).
        self.partial = None


def describe(status: int) -> str:
    """A failure in words, for logs, alerts, and error messages."""
    return {429: "rate limited", 529: "overloaded", 503: "unavailable", 404: "model or deployment not found",
            401: "credentials rejected", 403: "access denied", 504: "timed out", 502: "unreachable or bad response",
            500: "server error", 408: "request timeout"}.get(status, f"HTTP {status}")


@dataclass
class Outage:
    """Why a backend, or one model on it, is being skipped and until when."""

    until: float
    status: int
    message: str
    capacity: bool  # busy rather than broken: still worth trying when nothing else can serve the request


@dataclass
class UpstreamResponse:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: dict | None = None
    events: AsyncIterator[SSEEvent] | None = None
    _close: Callable[[], Awaitable[None]] | None = None
    # A provider's Responses API asked to store the response (formats.responses_upstream.PROVIDER_CHAIN): the id it gave
    # it (known once a stream has started), and whether this turn went as the previous one's continuation there.
    provider_response_id: str | None = None
    provider_chained: bool = False
    # A stream's content has started (failover.start_stream). False: the gateway stopped waiting for it and gave the
    # stream to the client as it was (routing.stream_commit_seconds).
    content_started: bool = True
    # A reply that isn't JSON (audio, plain text, subtitles) from a media endpoint (media.py); its type is in ``headers``.
    raw: bytes | None = None

    async def aclose(self) -> None:
        if self._close is not None:
            await self._close()
            self._close = None


class Backend:
    """A place a model runs. Subclasses implement ``send``."""

    def __init__(self, cfg: BackendConfig):
        self.cfg = cfg
        # Its settings as they were given: the controller's records change ``cfg`` (base_url) while it runs.
        self.given = cfg.model_dump()
        self.name = cfg.name
        self.format = cfg.format
        self.kind = cfg.kind
        self._failures = 0
        self._open_until = 0.0
        self._model_failures: dict[str, int] = {}
        self._model_open: dict[str, Outage] = {}
        # 403s (key None) and 404s (key: the model) that may be about one request: (when, who) inside SOFT_WINDOW.
        self._soft: dict[str | None, list[tuple[float, str]]] = {}
        self._soft_run: dict[str | None, int] = {}  # and how many of them in a row, with no success between
        self.outage: Outage | None = None  # the whole backend's, while it's being skipped
        # Self-hosted deployments managed by the controller: set from published state.
        self.stopped: str | None = None  # an admin's kill switch (stops.py): why, or None
        self.available = not (cfg.kind == "self_hosted" and cfg.serve is not None)
        self.draining = False
        self.unavailable_reason = None  # shown when a request has nowhere else to go
        self.live_cost_per_hour: float | None = None  # per replica, from the controller (SkyPilot catalog) when known
        self.replicas: int | None = None  # running replicas, from the controller
        self.reported_waiting: int | None = None  # requests waiting in vLLM at the controller's last sample
        self.deploy: dict | None = None  # the controller's published record for this deployment
        # Its replicas (affinity.Replica), from that record, and the ones this process couldn't connect to lately
        # (replica id -> skip until). With serve.replica_affinity, the router picks among them per session.
        self.replica_set: list = []
        self.unreachable: dict[str, float] = {}
        self.reports_cached = False  # a reply here has said how many prompt tokens came from the cache
        # The provider's batch API (batches/providers.py), or None and why not: batches are routed only where there's one.
        self.batch_api, self.batch_why = batch_api(cfg)

    @property
    def available(self) -> bool:
        return self._available and not self.stopped

    @available.setter
    def available(self, value: bool) -> None:
        self._available = value

    @property
    def unavailable_reason(self) -> str | None:
        return self.stopped or self._unavailable_reason

    @unavailable_reason.setter
    def unavailable_reason(self, value: str | None) -> None:
        self._unavailable_reason = value

    def addressable(self, now: float) -> list:
        """Replicas a session can be sent to directly: replica affinity is on, and they're ready and reachable."""
        serve = self.cfg.serve
        if serve is None or not serve.replica_affinity:
            return []
        return [r for r in self.replica_set if r.ready and self.unreachable.get(r.id, 0.0) <= now]

    # Circuit breaker, per backend and per model on it.
    #   capacity (429/503/529): skip that model here for Retry-After, else 10 s doubling to 5 min
    #   model or deployment missing (404 that says so): skip that model here for 5 minutes, doubling to an hour while
    #     it stays missing
    #   credentials rejected (401, or a 403 that speaks of the key, permissions or the account): skip the backend for
    #     1 minute doubling to 10
    #   any other 403 or 404 (it may be about one request's content): the request goes to the next backend, and the
    #     breaker opens as above only after 3 of them from 2 or more callers in 5 minutes with no success in between,
    #     or after 10 of them in a row with no success in between, whoever sent them (then for 1 minute, never longer,
    #     and the next opening takes another 10)
    #   anything else (5xx, timeouts, network): after 3 in a row, skip the backend for 5 s doubling to 60 s
    def healthy(self, now: float, model: str | None = None) -> bool:
        if now < self._open_until:
            return False
        if model is None:
            return True
        o = self._model_open.get(model)
        return o is None or now >= o.until

    def skipped(self, now: float, model: str | None = None) -> Outage | None:
        """The outage this backend (or model on it) is being skipped for right now, if any."""
        if now < self._open_until:
            return self.outage or Outage(self._open_until, 0, "repeated failures", capacity=False)
        o = self._model_open.get(model) if model else None
        return o if o and now < o.until else None

    def cooling_models(self, now: float) -> dict[str, Outage]:
        return {m: o for m, o in self._model_open.items() if now < o.until}

    def record_failure(self, now: float, model: str | None = None, status: int = 0, retry_after: float | None = None,
                       message: str = "", body: dict | None = None, who: str | None = None, said: str | None = None,
                       in_a_row: int = SOFT_IN_A_ROW) -> Outage | None:
        """Count a failure. Returns the outage if this one started skipping the backend or model (for alerts).
        ``who``: the caller whose request failed (a 403 or 404 that may be about one request, see SOFT_FAILURES); a
        failure with no caller named counts, but not as another caller. ``said``: the provider's own words when they're
        known (BackendError.said), which is what says whose fault a 403 or 404 is; else ``message`` is read.
        ``in_a_row``: this many such 403s or 404s with no success between open the breaker whoever sent them (0: never)."""
        scoped = model is not None and status in MODEL_SCOPED_STATUS
        if status in (403, 404) and not about_the_backend(status, message if said is None else said, body, model):
            key = model if scoped else None
            seen = [(t, w) for t, w in self._soft.get(key, []) if now - t < SOFT_WINDOW] + [(now, who or "")]
            self._soft[key] = seen[-50:]
            run = self._soft_run[key] = self._soft_run.get(key, 0) + 1
            several = len(seen) >= SOFT_FAILURES and len({w for _, w in seen if w}) >= SOFT_PRINCIPALS
            if not several and not (in_a_row and run >= in_a_row):
                return None
            self._soft_run[key] = 0  # it opens: the next opening by this rule takes a whole run again
            if not several:
                # One caller may be all there is behind it: a short wait, the same every time, and no count kept that
                # would lengthen the next one.
                was_healthy = self.healthy(now, model if scoped else None)
                outage = Outage(now + SOFT_IN_A_ROW_WAIT, status, message, capacity=False)
                if scoped:
                    self._model_open[model] = outage
                else:
                    self._open_until, self.outage = outage.until, outage
                return outage if was_healthy else None
        n = (self._model_failures.get(model, 0) if scoped else self._failures) + 1
        if scoped:
            self._model_failures[model] = n
        else:
            self._failures = n
        if status in CAPACITY_STATUS or (retry_after and status in RETRYABLE_STATUS):
            wait = min(retry_after if retry_after else 10.0 * 2 ** (n - 1), MAX_CAPACITY_WAIT)
        elif scoped and status == 404:
            wait = min(300.0 * 2 ** (n - 1), 3600.0)  # not deployed there yet: check back less and less often
        elif status in (401, 403):
            wait = min(60.0 * 2 ** (n - 1), 600.0)
        elif n >= 3:
            wait = min(60.0, 5.0 * 2 ** (n - 3))
        else:
            return None
        was_healthy = self.healthy(now, model if scoped else None)
        outage = Outage(now + wait, status, message, capacity=status in CAPACITY_STATUS)
        if scoped:
            self._model_open[model] = outage
        else:
            self._open_until, self.outage = now + wait, outage
        return outage if was_healthy else None

    def record_success(self, model: str | None = None) -> bool:
        """A request worked. Returns True if the backend or model was being skipped (it has recovered)."""
        recovered = self._failures >= 3 or self.outage is not None or (model is not None and model in self._model_open)
        self._failures = 0
        self._open_until = 0.0
        self.outage = None
        self._soft.pop(None, None)
        self._soft_run.pop(None, None)
        if model is not None:
            self._soft.pop(model, None)
            self._soft_run.pop(model, None)
            self._model_failures.pop(model, None)
            self._model_open.pop(model, None)
        return recovered

    async def send(self, body: dict, stream: bool, headers: dict[str, str], base_url: str | None = None,
                   session_tag: str | None = None) -> UpstreamResponse:
        """``base_url``: one replica's address instead of the backend's (replica affinity). ``session_tag``: the
        session's id for the server (vLLM's ``X-Session-ID``, which it puts on its KV events)."""
        raise NotImplementedError

    async def count_tokens(self, body: dict, headers: dict[str, str]) -> dict | None:
        return None

    def open_requests(self) -> int:
        """Requests this object has open, streams included: one that was replaced is closed when it has none."""
        return 0

    async def close(self) -> None:
        return None
