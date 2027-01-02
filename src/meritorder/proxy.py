"""The request pipeline (docs/reference/request-flow.md).

auth -> budget -> session -> route -> shape/translate -> backend (with fallback)
-> stream back -> account (ledger, spend counters, session metadata).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import socket
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import trail
from .stops import Announcements, Stops, apply as apply_stops
from .trail import Refusals
from .auth import LOAD_TEST_TAG, Authenticator, AuthError, Principal
from . import alerts, spend
from .affinity import UNREACHABLE_SECONDS, kv_session_id, mark, replicas_of
from .backends import Backend, BackendError, UpstreamResponse, describe
from .backends.base import MODEL_SCOPED_STATUS
from .backends.mock import LOAD_TEST_BACKEND, LoadTestBackend
from .cache_shaping import HOUR, has_cache_control, marker_ttls, needs_cache_marker, shape_anthropic, shape_openai
from .compression import Result as CompressionResult
from .compression import ARM_TAG, HELD_OUT, SHARE_TAG, compress_tool_results, draw_arm, model_candidates
from .compression import OFF as NO_COMPRESSION
from .compressor import ModelCompressor
from .line_picker import PICK_KIND, LinePicker
from .config import (BATCH_DISCOUNT, EFFORT_ORDER, Config, ModelConfig, Price, TeamConfig, batch_api, effort_format, needs_price,
                     other_version, unpriced_message, uses_reported_cost)
from .config import _allowed as allowed_by
from .formats.shapes import bad_shape
from .response_cache import cache_key, cacheable, replay_stream, wanted
from .formats.responses import ChatToResponsesStream, ResponsesError, chat_to_responses, json_kind, request_echo, responses_to_chat
from .containers import LOOKUP_SECONDS, ContainerSizes, named_containers, reply_containers, valid_id
from .formats.responses_tools import (CONTAINER_TOOL, HOSTED_ITEMS_KEY, TOOLS_KEY, calls_cap, charged_hosted, container_price, context_price,
                                     dropped_tools, fit_upstream, hosted_calls, hosted_worst_case, reply_container_price, without_internal)
from .formats.thinking import fit_thinking
from .formats.responses_upstream import PROVIDER_CHAIN
from .formats.sse import SSEEvent, event
from .failover import CutOff, Reader, _started, check_body, error_in, start_stream
from .guards import server_cut
from .classifier import _recent_user_text, parse_floor
from .learned import KEY_ENV, KEY_SETTING, LearnedRouter, Model, key_seed, new_key
from .judged import JUDGED_TAG, JudgedLabels, Sample, reply_text
from .formats.assemble import anthropic_message, openai_completion
from .gpu import active_control
from .formats.translate import (
    AnthropicToOpenAIStream,
    OpenAIToAnthropicStream,
    TranslationError,
    UsageTracker,
    anthropic_to_openai_request,
    check_choices,
    check_file_ids,
    anthropic_to_openai_response,
    openai_to_anthropic_request,
    modern_output_format,
    openai_to_anthropic_response,
    server_tools,
    usage_from_anthropic,
    usage_from_chat,
)
from .metrics import Metrics, cost_kind
from .outages import RETRY_AFTER, unreachable
from .telemetry import record_span
from .pricing import Costs, Usage, attribute, chargeback, prompt_ceiling, removed_cost
from .capabilities import structured_asked
from .router import FIT_SHARE, Candidate, Decision, Router, RoutingError
from .sessions import (SESSION_HEADERS, SESSION_TTL, Session, is_task_boundary, prefix_hash, session_id, session_key, thread_suffix)
from .store import SAVINGS_FIELDS, month_start
from .tokens import SETTING as TOKENS_SETTING
from .pauses import SETTING as PAUSES_SETTING
from . import agenttools, datapolicy, moderation, outcomes, redact, screening
from .response_guard import Guard
from .audit import Audit
from . import work as worktypes
from .success import SETTING as SUCCESS_SETTING
from .success import VERSION_SETTING as SUCCESS_VERSION
from .success import Predictor, SuccessModel, TaskContext, project_hash, repo_hash, track, triage_buckets
from .tokens import Calibration, Estimate, count, estimate, reported_prompt_tokens, text_tokens

log = logging.getLogger("meritorder.proxy")


def _both(first, second):
    """One release for two in-flight slots (the deployment's and its replica's)."""

    def release() -> None:
        first()
        second()

    return release


def _then(close, release):
    """A stream's close callback that also releases its in-flight slot, exactly once."""
    async def wrapped() -> None:
        try:
            if close is not None:
                await close()
        finally:
            release()

    return wrapped


# Usually the backend's fault (its key, its credit, a model it doesn't have): this request tries the next one. Whether
# everyone else's requests skip it too is the breaker's decision (backends/base.py: one 403 or 404 that may be about
# this request's content doesn't open it).
NEXT_BACKEND_ON = {401, 402, 403, 404}
# How providers say a prompt doesn't fit the model's context window (Anthropic, OpenAI, Gemini, OpenRouter, vLLM).
_TOO_LONG = re.compile(r"prompt is too long|input is too long|context.length|context.window|maximum context|"
                       r"too many (input )?tokens|exceeds the (maximum|max)", re.IGNORECASE)


def too_long(e: "BackendError") -> bool:
    """The prompt doesn't fit the model: a model with a bigger window can take it; the same one can't."""
    return e.status in (400, 413) and bool(_TOO_LONG.search(e.message or ""))
PLACEMENT_PRUNE_SECONDS = 600  # how often a gateway prunes the placements of a GPU server the controller doesn't run
AFFORD_TRIES = 3  # retries of one route at what its account can afford (see _handle)
_AFFORD = re.compile(r"can only afford (\d+)")  # OpenRouter: "You requested up to 599400 tokens, but can only afford 538612"


def affordable(e: BackendError) -> int | None:
    """The output tokens a provider says its account can pay for, when it refuses a request for asking more (HTTP 402)."""
    m = _AFFORD.search(e.message or "") if e.status == 402 else None
    return int(m.group(1)) if m and int(m.group(1)) > 0 else None
_TAG_PAIR = re.compile(r"^\s*([A-Za-z0-9_.-]{1,64})\s*=\s*([^,]{0,200}?)\s*$")


REFUSED = "refused by the model; retried on another model"  # the error recorded for a refused attempt
MAX_CHOICES = 128  # OpenAI's own limit for ``n``
# ``service_tier`` values that cost the route's price or less. ``priority`` (OpenAI) costs more per token than any price
# the gateway holds, so it's refused rather than sent unpriced; ``flex`` costs less and is recorded at the route's price.
PRICED_SERVICE_TIERS = {"auto", "default", "standard", "standard_only", "flex"}


def one_reply(backend: Backend) -> bool:
    """A backend whose API writes one reply a request, whatever ``n`` asks for: Claude's, Gemini's, the Responses API."""
    return backend.format == "anthropic" or getattr(backend.cfg, "api", "chat") in ("gemini", "responses")


def is_openrouter(cfg) -> bool:
    """A backend at OpenRouter, which picks one of several providers for a model on each request: at its host, in either
    format (its Messages API takes ``provider`` too), or behind another host but priced from OpenRouter's list
    (``price_source: openrouter``), which is also where its capabilities come from."""
    host = (urlparse(cfg.base_url or "").hostname or "").lower()
    return host == "openrouter.ai" or host.endswith(".openrouter.ai") or getattr(cfg, "price_source", "auto") == "openrouter"


def choices(body: dict, strict: bool = True) -> int:
    """How many replies the request asks for (chat completions' ``n``): the provider writes, and bills, each one."""
    n = body.get("n")
    if n is None:
        return 1
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_CHOICES:
        if strict:
            raise GatewayError(400, f"'n' must be a whole number from 1 to {MAX_CHOICES}", "invalid_request_error")
        return 1
    return n


OBJECT_FIELDS = ("reasoning", "output_config")  # read as objects by routing, effort and the learned router


def not_objects(body: Any) -> str | None:
    """What to tell a client whose ``reasoning`` or ``output_config`` isn't an object, or None. Both are read as objects
    well past the door (effort, translation, the learned router's features): a string there was a 500."""
    if isinstance(body, dict):
        for name in OBJECT_FIELDS:
            if body.get(name) is not None and not isinstance(body[name], dict):
                return f"'{name}' must be an object, not {json_kind(body[name])}"
    return None


def check_service_tier(body: dict) -> None:
    """Refuse a service tier the gateway has no price for: it would be billed above what the ledger and the limits count."""
    tier = body.get("service_tier")
    if tier is not None and str(tier).lower() not in PRICED_SERVICE_TIERS:
        raise GatewayError(400, f"service_tier '{tier}' is billed above the route's price, and the gateway has no price for it: "
                                f"requests are counted and limited at the standard price. Use one of {', '.join(sorted(PRICED_SERVICE_TIERS))}, "
                                "or leave it out.", "invalid_request_error")


# Request fields that raise every token price at the provider, and the values of each that don't: Claude's US-only
# inference (``inference_geo: us``, 1.1 x) and fast mode (``speed: fast``). Like a priority tier they'd be billed above
# what the ledger and the limits count, so a request with one goes only to a route that says what it multiplies the
# price by (``price.option_multipliers``), and is refused where none does (docs/decisions/104-extra-billed-items-need-price.md).
PRICE_OPTIONS = {"inference_geo": {"global"}, "speed": {"standard"}}


def price_options(body: dict) -> list[tuple[str, str]]:
    """The request's options that raise the price: (field, value)."""
    return [(name, str(body[name]).lower()) for name, standard in PRICE_OPTIONS.items()
            if body.get(name) is not None and str(body[name]).lower() not in standard]


def price_factor(body: dict, cand: Candidate) -> float | None:
    """What the request's price-raising options multiply this route's token prices by: 1 without any (and on a backend that
    isn't Claude's API, which isn't sent them). None: the route has no price for one of them."""
    options = price_options(body)
    if not options or cand.backend.format != "anthropic":
        return 1.0
    declared = cand.route.cost_price().option_multipliers
    factor = 1.0
    for name, value in options:
        m = (declared.get(name) or {}).get(value)
        if m is None:
            return None
        factor *= m
    return factor


def check_price_options(body: dict, candidates: list[Candidate]) -> list[Candidate]:
    """The candidates that may take this request's price-raising options: every one without such an option, else the
    routes that price them. Refuses the request when it has candidates and none of them does."""
    options = price_options(body)
    if not options:
        return candidates
    priced = [c for c in candidates if price_factor(body, c) is not None]
    if candidates and not priced:
        said = ", ".join(f"{name} '{value}'" for name, value in options)
        raise GatewayError(400, f"{said} is billed above the route's price, and no route for this request says what it costs: "
                                "requests are counted and limited at the standard price. Leave it out, or have an admin declare "
                                "its multiplier on the route (price.option_multipliers).", "invalid_request_error")
    return priced


def policy_headers(headers: dict[str, str]) -> dict[str, str]:
    """The request's data policy (datapolicy.py: the team's and the caller's, once effective_headers wrote it in), to
    carry onto the gateway's own calls about this request."""
    return datapolicy.carried(headers)


# Tools a client runs itself: their calls come back to it, and only the model sees what's sent.
_CLIENT_TOOLS = {"function", "custom", "namespace", "local_shell", "tool_search"}
_PROVIDER_TOOLS = ("web_search", "web_fetch", "code_execution")  # Anthropic's server tools (its client ones: bash, text_editor...)


def provider_side_tool(body: Any, fmt: str, wire: str) -> str | None:
    """A tool in this request that the provider runs on its side (web search, code execution, remote MCP...), by name, or
    None. HIPAA (datapolicy.no_content_kept) refuses these: a provider's BAA covers named services, often not these."""
    if not isinstance(body, dict):
        return None
    for key in ("mcp_servers", "web_search_options", "container"):
        if body.get(key) is not None:
            return f"'{key}'"
    for tool in body.get("tools") or []:
        t = str(tool.get("type") or "") if isinstance(tool, dict) else ""
        if fmt == "anthropic":
            if t.startswith(_PROVIDER_TOOLS):
                return f"the {t} tool"
        elif t and t not in _CLIENT_TOOLS:
            return f"the {t} tool"
    return None


def stores_content(body: dict) -> str | None:
    """What in a /v1/responses request would have the gateway keep (or build on kept) content, in words, or None."""
    if body.get("store") is True:
        return "store: true keeps the response"
    if body.get("background"):
        return "background mode keeps the response until it's read"
    if body.get("previous_response_id"):
        return "previous_response_id chains from a stored response"
    if body.get("conversation"):
        return "a conversation keeps every turn"
    if isinstance(body.get("input"), list) and any(isinstance(i, dict) and i.get("type") == "item_reference" for i in body["input"]):
        return "item_reference reads stored items"
    return None


# On a 429 that a spending limit caused (a budget used up), unlike a rate limit: waiting won't clear it.
SPENDING_LIMIT = {"x-meritorder-limit": "budget"}


class GatewayError(Exception):
    def __init__(self, status: int, message: str, kind: str = "invalid_request_error", headers: dict | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.kind = kind
        self.headers = headers or {}


def error_body(fmt: str, status: int, message: str, kind: str) -> dict:
    if fmt == "anthropic":
        return {"type": "error", "error": {"type": kind, "message": message}}
    return {"error": {"message": message, "type": kind, "code": status}}


def error_response(fmt: str, status: int, message: str, kind: str = "api_error") -> JSONResponse:
    return JSONResponse(error_body(fmt, status, message, kind), status_code=status)




def fit_effort(effort: str | None, accepted: list[str]) -> str | None:
    """The client's effort if the model accepts it, else the highest accepted level below it (or the lowest)."""
    if not effort or not accepted or effort not in EFFORT_ORDER:
        return None
    if effort in accepted:
        return effort
    rank = EFFORT_ORDER.index(effort)
    known = sorted((e for e in accepted if e in EFFORT_ORDER), key=EFFORT_ORDER.index)
    below = [e for e in known if EFFORT_ORDER.index(e) <= rank]
    return (below[-1] if below else known[0]) if known else None


def route_reason(decision: Decision) -> str | None:
    """Why the request got its level and its model, as the ledger keeps it: rule names, levels, model names and windows,
    never prompt content (classifier.matched names the pattern, not the text)."""
    return (decision.reason or "")[:1000] or None


def kind_for_status(status: int) -> str:
    return {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error", 404: "not_found_error",
            413: "request_too_large", 429: "rate_limit_error", 529: "overloaded_error"}.get(status, "api_error")


MAX_TAGS = 32  # per request, from X-MeritOrder-Tags: enough for a pipeline's attribution (org, project, story, run, step...)


def parse_tags(value: str) -> dict[str, str]:
    tags: dict[str, str] = {}
    for part in (value or "").split(",")[:MAX_TAGS]:
        m = _TAG_PAIR.match(part)
        if m:
            tags[m.group(1)] = m.group(2)
    return tags


# Set by the gateway on the ledger row, never by a client or a key: how tool results were compressed (rules or model),
# which of the gateway's own requests for judged labels it was (replay or judge), and a summary it wrote for the Responses
# API's compaction (responses_compact.py), and the session's arm in the compression comparison (decision 116), and the
# exploration arm of a task start and the level it would have had
# (decision 59), and an escalation inside a task: how many so far and the model it left (decision 62).
# A load test's request (loadtest.py) chooses whether its team's rate limits apply to it with this header, read only on a
# load test's key: "apply" counts it against them, as anyone's; else it skips them, to measure capacity.
LOAD_TEST_LIMITS_HEADER = "x-meritorder-load-test-rate-limits"
REPLICA = os.environ.get("MERITORDER_REPLICA") or socket.gethostname()  # this gateway, on a load test's replies (a pod's name)

RESERVED_TAGS = ("compression", ARM_TAG, SHARE_TAG, "compaction", JUDGED_TAG, "explore", "explore_from", "escalation", "escalated_from", "usage",
                 "screen", "screen_untrusted", "budget_step_down", "agent_tools", "ocr_annotated", "provider_options", "image_edit", "chat_image", "screen_redacted", "screen_blocked", "screen_response",
                 "moderation", "untrusted_route", "data_policy", *worktypes.TAGS)


# Claude Code's own labels (its LLM-gateway headers; the last two with CLAUDE_CODE_GATEWAY_HINT_HEADERS=1, which `meritorder
# setup claude-code` sets), recorded as tags so reports split cost by agent, subagent type and kind of request.
CLAUDE_CODE_TAGS = {"x-claude-code-agent-id": "cc_agent", "x-claude-code-parent-agent-id": "cc_parent_agent",
                    "x-claude-code-agent-type": "cc_agent_type", "x-claude-code-request-class": "cc_request_class"}


def request_tags(headers: dict, principal: Principal) -> dict[str, str]:
    """A request's ledger tags: Claude Code's labels, then the client's X-MeritOrder-Tags, then its key's, without the ones
    the gateway sets; and on the gateway's own requests (judged labels' replays and judging), which they are, so reports
    can split them out."""
    labels = {} if principal.internal else {tag: str(headers[h]).strip()[:200] for h, tag in CLAUDE_CODE_TAGS.items()
                                            if str(headers.get(h) or "").strip()}
    tags = {**labels, **parse_tags(headers.get("x-meritorder-tags", "")), **principal.tags}
    for k in RESERVED_TAGS:
        tags.pop(k, None)
    if principal.internal:
        tags[JUDGED_TAG] = principal.internal
    return tags


def _month_key() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


GPU_IDLE_TTL = 60  # seconds a gateway keeps the month's unpaid GPU time before reading it again (Gateway.gpu_idle)
EXPLORE_UP_SHARE = 0.9  # exploration never goes a level up once any budget that applies is this far spent


def budget_caps(pre: dict, p: Principal, team: TeamConfig, cfg: Config) -> list[tuple[str, float | None, float]]:
    """Each budget that applies to the request: (which, its cap, what's spent), from admit's one round trip."""
    month = _month_key()
    spent = pre.get("spend") or {}
    org = spent.get(f"{month}:org:all")
    return [("organization", cfg.safeguards.org_budget_usd_month, (org or 0.0) + (pre.get("gpu_idle") or 0.0)),
            ("person", p.monthly_limit(team.user_budget_usd_month), spent.get(f"{month}:user:{p.user_id}") or 0.0),
            ("team", team.budget_usd_month, spent.get(f"{month}:team:{p.team}") or 0.0),
            ("session", team.max_session_usd, pre.get("session_spend") or 0.0)]


def step_down(pre: dict, p: Principal, team: TeamConfig, cfg: Config) -> tuple[int, str] | None:
    """The level new `auto` tasks are capped at, and why, once a budget that applies is ``budget_step_down.at`` spent."""
    s = team.budget_step_down
    if s is None:
        return None
    worst = max(((used / cap, which) for which, cap, used in budget_caps(pre, p, team, cfg) if cap), default=None)
    if worst is None or worst[0] < s.at:
        return None
    return s.level, f"the {worst[1]}'s budget is {worst[0]:.0%} spent"


def steps_down(cfg: Config, team: TeamConfig, requested: str) -> bool:
    """Whether the team steps down and this request is one it applies to: `auto`, or a tier with a level."""
    if team.budget_step_down is None:
        return False
    tier = cfg.tier(requested)
    return requested in ("", cfg.routing.auto_model) or (tier is not None and tier.level is not None)


def headroom(pre: dict, p: Principal, team: TeamConfig, cfg: Config) -> bool:
    """Whether every budget that applies to the request (the organization's, the person's, the team's, the session's)
    is under 90% spent: exploring a level up costs more, and must never be what uses a budget up."""
    month = _month_key()
    spent = pre.get("spend") or {}
    org = spent.get(f"{month}:org:all")
    caps = [(cfg.safeguards.org_budget_usd_month, None if org is None else org + (pre.get("gpu_idle") or 0.0)),
            (p.monthly_limit(team.user_budget_usd_month), spent.get(f"{month}:user:{p.user_id}")),
            (team.budget_usd_month, spent.get(f"{month}:team:{p.team}")),
            (team.max_session_usd, pre.get("session_spend"))]
    return all(cap is None or (used or 0.0) < EXPLORE_UP_SHARE * cap for cap, used in caps)


@dataclass
class Ctx:
    principal: Principal
    team: TeamConfig
    decision: Decision
    cand: Candidate
    client_fmt: str
    session: Session
    body: dict
    prompt_tokens: int  # the request's estimate, model-neutral (tokens.Estimate.tokens)
    proxy_cache: bool
    stream: bool
    include_usage: bool
    t0: float
    tags: dict = field(default_factory=dict)
    request_id: uuid.UUID = field(default_factory=uuid.uuid4)
    compression: CompressionResult = field(default_factory=CompressionResult)
    cache_key: str | None = None
    wire: str = ""  # "responses" when the client called /v1/responses (pipeline runs as "openai")
    kv_id: str = ""  # the conversation's id on GPU servers (affinity.kv_session_id)
    upstream_effort: str | None = None
    refused_by: list[str] = field(default_factory=list)
    trace_carrier: dict = field(default_factory=dict)  # W3C traceparent/tracestate from the client
    failed_over: list[str] = field(default_factory=list)  # "backend/model status" tried first and failed
    sent_at: float = 0.0  # monotonic time this route was called (t0 plus any failed attempts before it)
    output_limit: tuple[int, str] | None = None  # most output tokens allowed, and why (Gateway.output_allowance)
    estimate: Estimate | None = None  # the request's token estimate, before compression (for calibration)
    sample: Sample | None = None  # sampled for a judged label (judged.py): its prompt and answer, in memory only
    no_content: bool = False  # HIPAA (datapolicy.no_content_kept): nothing derived from the content is kept
    stored: Any = None  # stored.service.StoredTurn: a /v1/responses turn in its team's stored mode, saved when it's done
    echo: dict | None = None  # /v1/responses: what the response object repeats from the request (request_echo)
    # The provider was sent only what it didn't hold of the conversation (its own previous_response_id): its prompt count
    # includes what it kept (reasoning items) and isn't the gateway's estimate's to learn from.
    provider_chained: bool = False
    cache_ttls: list[int] = field(default_factory=list)  # each cache marker sent upstream, in seconds (cache_shaping.marker_ttls)
    # expected_cost (decision 62): what this request takes off its routing savings for the failed attempt it escalated from,
    # shared by its attempts (one item, or none): the answer's row takes it (never a refused attempt's), once.
    # And the conversation's spend counters as admitted ("task:", "task-base:"), None when its team doesn't route that way.
    charge: list[float] = field(default_factory=list)
    task_spent: dict | None = None
    work: Any = None  # work.Pending: a task start's embedding and label still to come (settled in update_session)
    moderation: Any = None  # shadow moderation's check, under way beside the model call (its result goes on the row)
    # The sizes of code-interpreter containers being found out: those the request names by id (beside the model call)
    # and those the reply ran in (after it). Each a task giving {id: "4g" or None}.
    containers: list = field(default_factory=list)
    ran_in: list[str] = field(default_factory=list)  # the containers the reply's code_interpreter_call items name

    @property
    def load_test(self) -> str | None:
        """The load test this request belongs to (its key's tag): it goes to a fake provider, costs nothing, and teaches the
        gateway nothing (loadtest.py)."""
        return self.principal.tags.get(LOAD_TEST_TAG)

    @property
    def sent_estimate(self) -> Estimate:
        """The estimate of what went upstream: compression took tokens out."""
        return (self.estimate or Estimate(text=self.prompt_tokens)).less_text(self.compression.removed_tokens)

    @property
    def label(self) -> str:
        return self.cand.model.name if self.decision.auto else (self.decision.requested or self.cand.model.name)


RETIRED_GRACE = 300.0  # seconds a backend replaced by a config change stays open at least
RETIRED_MAX = 4 * 3600.0  # and at most, however many streams it seems to have


class InFlight:
    """Requests this gateway process has open per backend. Entries older than the backend timeout are
    dropped, so a leaked release (a stream the client never started reading) can't pin a count."""

    def __init__(self) -> None:
        self._open: dict[str, dict[int, float]] = {}
        self._seq = 0

    def acquire(self, backend: str, ttl: float):
        self._seq += 1
        token, deadline = self._seq, time.monotonic() + ttl
        self._open.setdefault(backend, {})[token] = deadline

        def release() -> None:
            self._open.get(backend, {}).pop(token, None)

        return release

    def count(self, backend: str) -> int:
        open_ = self._open.get(backend)
        if not open_:
            return 0
        now = time.monotonic()
        for token in [t for t, deadline in open_.items() if deadline < now]:
            del open_[token]
        return len(open_)

    def counts(self) -> dict[str, int]:
        return {b: self.count(b) for b in list(self._open)}


class Gateway:
    def __init__(self, cfg: Config, store, state, backends: dict[str, Backend], router: Router, authn: Authenticator):
        self.cfg = cfg
        self.store = store
        self.state = state
        self.refusals = Refusals(state)
        self.backends = backends
        self.router = router
        self.stops, self.announcements = Stops(), Announcements()
        self.running: dict[Any, asyncio.Task] = {}  # each HTTP request under way (trail.Context) and its task
        self.authn = authn
        self.metrics = Metrics()
        self.containers = ContainerSizes()  # code-interpreter containers' sizes, as the provider said (containers.py)
        self.config_version: int | None = None
        self.config_error: str | None = None  # why the stored configuration couldn't be loaded at the start (app.py)
        self.file_cfg = cfg  # the YAML-file config, used until a version is saved in the database
        self._tasks: set[asyncio.Task] = set()
        self.stopping = False  # the server has cut the requests still open at shutdown (guards.Stopping)
        self._placements_pruned: dict[str, float] = {}  # GPU server without `serve` -> when this gateway last pruned it
        self._retired: dict[asyncio.Task, list[Backend]] = {}  # replaced backends, closed after a grace period
        self.gateway_id = f"{socket.gethostname()}-{os.getpid()}"
        self.inflight = InFlight()
        self._load_fakes: dict[str, LoadTestBackend] = {}  # load tests' fake provider, one per wire format
        self._batches = None
        self._mcp = None
        self._tools_noted: dict[tuple, float] = {}  # (team, kind, name) -> when the inventory last heard of it
        self._stored = None
        self._gpu_idle: tuple[str, float, float] | None = None  # (month, when read, amount): see gpu_idle
        self.metrics.gauges = self.gauges
        # Prompt-token calibration per model (tokens.py): shared with the router, kept across reloads, saved to the store.
        self.tokens = router.tokens if router is not None else Calibration()
        # The learned router's model and feature key (learned.py): kept across reloads, reloaded when a new one is trained.
        self.learned = router.learned if router is not None else LearnedRouter()
        self._content_key: bytes | None = None  # content_key(), made once
        self.judged = JudgedLabels(self)  # judged labels for the learned router: samples, replays and judging (judged.py)
        self.audit = Audit(self)  # a sample of untrusted content checked for injections afterwards (audit.py, decision 83)
        self.work = worktypes.WorkClassifier(self)  # what each task asks for, for reports (work.py, decision 78)
        self.compressor = self.build_compressor(cfg)
        self.line_picker = LinePicker(self)  # a cheap model picks the lines of long output to keep (decision 122)
        self.follow_reporting(cfg)

    def build_compressor(self, cfg: Config) -> ModelCompressor | None:
        """The client for model-based compression's service, when the configuration names one."""
        return ModelCompressor(cfg.compressor, self.state, self.metrics) if cfg.compressor.url else None

    async def compress(self, body: dict, fmt: str, team: TeamConfig, model: bool = True,
                       held_out: bool = False, picked: dict[tuple[str, str], str] | None = None) -> tuple[dict, CompressionResult]:
        """Tool-result compression for one request: the team's rules, then model-based compression of what's left
        (compressor.py), which looks up or makes each result's stored decision first. ``model``: False keeps the text
        away from the compressor service (HIPAA): the rules alone, which run here. ``held_out``: the session was drawn to
        go uncompressed (decision 116): no method touches it. ``picked``: what line picking made of some results
        (line_picker.py), which the rules then leave alone."""
        cfg = NO_COMPRESSION if held_out else team.compression
        compressed, outcomes = None, None
        items, rules = model_candidates(body, fmt, cfg)
        if items and model and self.compressor is not None:
            compressed, outcomes = await self.compressor.compress(team.name, cfg.model, items)
        send_body, result = compress_tool_results(body, fmt, cfg, compressed, rules, picked)
        for outcome, n in (outcomes or {}).items():
            self.metrics.inc("meritorder_compression_model_results_total", {"result": outcome}, n)
        return send_body, result

    def follow_reporting(self, cfg: Config) -> None:
        """Large reports read ClickHouse when `reporting.clickhouse` is set (clickhouse.py)."""
        if hasattr(self.store, "use_clickhouse"):
            self.store.use_clickhouse(cfg.reporting.clickhouse)

    @property
    def batches(self):
        """Batches through the providers' batch APIs (batches/service.py)."""
        if self._batches is None:
            from .batches.service import Batches

            self._batches = Batches(self)
        return self._batches

    @property
    def stored(self):
        """The Responses API's stored mode (stored/service.py): opt-in per team, where the gateway holds content."""
        if self._stored is None:
            from .stored.service import StoredResponses

            self._stored = StoredResponses(self)
        return self._stored

    @property
    def mcp(self):
        """The MCP gateway (mcp.py): its upstream client and the pinned tool definitions' cache."""
        if self._mcp is None:
            from .mcp import McpGateway

            self._mcp = McpGateway(self)
        return self._mcp

    def untrusted_tool_prefixes(self) -> tuple[str, ...]:
        """How agents name the tools of MCP servers registered with untrusted_content (Claude Code: mcp__<server>__<tool>).
        Agents write a character a tool name can't hold (the '.' of "my.docs") as '_', so both spellings are matched."""
        names = {n for s in self.cfg.mcp.servers if s.enabled and s.untrusted_content
                 for n in (s.name.lower(), re.sub(r"[^a-z0-9_-]", "_", s.name.lower()))}
        return tuple(f"mcp__{n}__" for n in sorted(names))

    async def prune_placements(self, backend: str, now: float) -> None:
        """Forget where sessions sat on a GPU server once the sessions themselves have expired."""
        try:
            placed = await self.state.hgetall_json(f"placements:{backend}")
            old = [sid for sid, p in placed.items() if (p or {}).get("at", 0) < now - SESSION_TTL]
            if old:
                await self.state.hdel(f"placements:{backend}", old)
        except Exception as e:  # noqa: BLE001 (Redis hiccup: tried again after the next turn there)
            self._placements_pruned.pop(backend, None)
            log.debug("couldn't prune placements:%s (%s)", backend, e)

    def load_test_backend(self, fmt: str) -> LoadTestBackend:
        """The fake provider a load test's request is sent to instead of its route's backend, in that backend's format."""
        fake = self._load_fakes.get(fmt)
        if fake is None:
            fake = self._load_fakes[fmt] = LoadTestBackend(fmt)
        return fake

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @property
    def authn(self) -> Authenticator:
        return self._authn

    @authn.setter
    def authn(self, authn: Authenticator) -> None:
        self._authn = authn
        if authn is not None:
            authn.stops, authn.announcements = self.stops, self.announcements

    async def apply_config(self, cfg: Config, version: int | None) -> None:
        """Swap in a new configuration. Backends whose settings didn't change are kept (build_backends); in-flight requests
        finish on the objects they started with."""
        from .backends import build_backends

        old = self.backends
        backends = build_backends(cfg, old)
        retired_compressor = None
        if cfg.compressor != self.cfg.compressor:
            retired_compressor, self.compressor = self.compressor, self.build_compressor(cfg)
        self.cfg, self.backends = cfg, backends
        # Measured speeds, token ratios and the learned router's model outlive it.
        self.router = Router(cfg, backends, self.router.speeds, self.tokens, self.learned, self.router.pauses, self.router.success)
        self.authn = Authenticator(cfg, self.store, self.state, known=self.authn.known)
        self.follow_reporting(cfg)
        apply_stops(self)
        self.config_version = version
        await self.refresh_deployments()

        retired = [b for name, b in old.items() if backends.get(name) is not b]
        if retired or retired_compressor is not None:
            task = asyncio.create_task(self._close_later(retired, retired_compressor))
            self._retired[task] = retired
            task.add_done_callback(lambda t: self._retired.pop(t, None))
        log.info("configuration version %s applied; backends: %s", version, ", ".join(sorted(backends)) or "(none)")

    async def _close_later(self, retired: list[Backend], compressor) -> None:
        """Close replaced backends once nothing uses them: a request routed to one may still be on its way there for the
        first RETIRED_GRACE seconds, and a generation can stream for a long time after. RETIRED_MAX ends the wait for a
        stream nobody closed."""
        started = time.monotonic()
        await asyncio.sleep(RETIRED_GRACE)
        if compressor is not None:
            await compressor.close()
        waiting = list(retired)
        while waiting:
            late = time.monotonic() - started >= RETIRED_MAX
            for b in [b for b in waiting if late or not b.open_requests()]:
                waiting.remove(b)
                await b.close()
            if waiting:
                await asyncio.sleep(min(5.0, RETIRED_GRACE))

    def observe(self, row: dict, trace_carrier: dict | None = None, spend_keys: list[str] | None = None,
                extra: dict[str, float] | None = None) -> None:
        """Telemetry: metrics, an OpenTelemetry span, and (in one Redis round trip) the console's shared
        request feed, backend health, and the spend counters."""
        self.metrics.record(row, cost_kind(self.cfg, row.get("backend")))
        try:
            record_span(row, trace_carrier)
        except Exception:
            log.exception("could not record a trace span")
        tokens = sum(row.get(f) or 0 for f in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"))
        savings = sum(row.get(f) or 0 for f in SAVINGS_FIELDS)
        event = {
            "ts": row["ts"].isoformat() if hasattr(row.get("ts"), "isoformat") else row.get("ts"),
            "user": row.get("user_id"), "team": row.get("team"), "kind": row.get("client_format"),
            "requested": row.get("requested_model"), "model": row.get("served_model"), "backend": row.get("backend"),
            "backend_kind": row.get("backend_kind"), "floor": row.get("floor"), "reason": row.get("route_reason"), "status": row.get("status"),
            "upgraded": row.get("upgraded"), "tokens": tokens, "cached": row.get("cache_read_tokens") or 0,
            "cost": round(row.get("actual_cost") or 0, 6), "saved": round(savings, 6),
            "latency_ms": row.get("latency_ms"), "error": row.get("error"),
            **({"pages": row["pages"]} if row.get("pages") else {}),
            **({"units": round(row["units"], 2)} if row.get("units") else {}),
        }
        health = None
        if row.get("backend") and row.get("backend_kind") != "cache" and row.get("backend") != LOAD_TEST_BACKEND:
            health = (row["backend"], (row.get("status") or 0) < 400, row.get("latency_ms"), row.get("ttft_ms"))
        amount = (row.get("actual_cost") or 0) if spend_keys else 0
        self.spawn(self.state.record_request(event, health, spend_keys or [], amount, extra))

    async def refresh_deployments(self) -> None:
        """Pick up endpoints and states the capacity controller published, and admin GPU controls."""
        await refresh_deployments(self.backends, self.state, self.store)

    async def gpu_utilization(self) -> dict[str, float]:
        """Utilization per GPU deployment as routing sees it now: the controller's sample and every gateway's live requests."""
        return self.load(await self.state.gpu_load())[0]

    async def load_token_calibration(self) -> None:
        """Start from the token ratios saved by earlier runs (and other gateways), and every gateway's session pauses."""
        self.tokens.load(await self.store.get_setting(TOKENS_SETTING))
        self.router.pauses.load(await self.store.get_setting(PAUSES_SETTING))

    async def save_token_calibration(self) -> None:
        """Save what this process learned since its last save, keeping other gateways' ratios for other models; and its
        session pause counts (pauses.py), reading every other gateway's back."""
        pauses = self.router.pauses
        doc = await self.store.get_setting(PAUSES_SETTING)
        pauses.load(doc)
        if pauses.dirty:
            pauses.dirty = False
            await self.store.set_setting(PAUSES_SETTING, pauses.merged(doc))
        if not self.tokens.dirty:
            return
        doc = self.tokens.merged(await self.store.get_setting(TOKENS_SETTING))
        self.tokens.dirty.clear()
        await self.store.set_setting(TOKENS_SETTING, doc)

    async def content_key(self) -> bytes:
        """The key HIPAA requests' content-derived hashes are made with (session fingerprints, prefix hashes): the learned
        router's feature key (MERITORDER_FEATURE_KEY, else the one kept in the store, made once), as keyed BLAKE2b."""
        if self._content_key is None:
            key = os.environ.get(KEY_ENV) or await self.store.get_setting(KEY_SETTING)
            if not key:
                await self.store.add_setting(KEY_SETTING, new_key())  # the first gateway to get here makes it; the rest read it
                key = await self.store.get_setting(KEY_SETTING)
            self._content_key = key_seed(key)[0]
        return self._content_key

    def set_learned(self, learned: LearnedRouter) -> None:
        self.learned = learned
        self.router.learned = learned

    async def load_learned(self, version: int | None) -> None:
        """Follow the stored learned-router model (``version``: the active one, None for none) while the learned router is
        on, with the key its features are hashed with: MERITORDER_FEATURE_KEY, else one kept in the store (made once)."""
        if self.cfg.routing.learned.mode == "off":
            return
        current = self.learned
        key = os.environ.get(KEY_ENV) or await self.store.get_setting(KEY_SETTING)
        if not key:
            await self.store.add_setting(KEY_SETTING, new_key())  # the first gateway to get here makes it; the rest read it
            key = await self.store.get_setting(KEY_SETTING)
        loaded = current.model.version if current.model else None
        if current.key_loaded and version == loaded and not current.error and current.seed == LearnedRouter(key=key).seed:
            return
        model, error = None, None
        if version is not None:
            row = await self.store.router_model(version)
            try:
                if row is None:
                    raise LookupError("it isn't in the store")
                model = Model(row["doc"], version, row.get("created_at"))
            except Exception as e:  # noqa: BLE001 (the rules decide meanwhile, and the routing reason says why)
                log.exception("could not load learned router model v%s", version)
                error = f"couldn't load model v{version} ({type(e).__name__})"
        self.set_learned(LearnedRouter(model, key, error))
        log.info("learned router: %s", f"model v{version}" if model else error or "no model yet")

    def success_current(self) -> tuple[str, Any, float | None]:
        """What the fitted layer has to match to be used (success.Predictor.stale): the feature key as loaded now, the
        level rules as configured now, and the learned router's age limit. Read at each use, so a reload or a new key
        counts from the next request."""
        return self.learned.fv, self.cfg.routing.levels, self.cfg.routing.learned.max_age_days

    async def load_success(self, version: int | None) -> None:
        """Follow the success predictor's fitted layer (success.py, decision 62) while routing.success.mode is on: its stored
        document when its version changes. Off, or none trained: the benchmark prior alone (the routing reason says so)."""
        current = self.router.success
        if self.cfg.routing.success.mode == "off" or version is None:
            if current.model is not None or current.error:
                self.router.success = Predictor()
            return
        if current.model is not None and current.model.version == version:
            return
        model, error = None, None
        try:
            doc = await self.store.get_setting(SUCCESS_SETTING)
            if not doc:
                raise LookupError("it isn't in the store")
            model = SuccessModel(doc, version)
        except Exception as e:  # noqa: BLE001 (the benchmark prior decides meanwhile)
            log.exception("could not load the success model v%s", version)
            error = f"couldn't load success model v{version} ({type(e).__name__})"
        self.router.success = Predictor(model, error, self.success_current)
        log.info("success predictor: %s", f"fitted layer v{version}" if model else error)

    def learn_tokens(self, model: str, sent: Estimate, reported: int) -> None:
        """A provider's prompt token count for a request: calibrates this model's estimates (tokens.Calibration)."""
        if self.tokens.record(model, sent, reported):
            self.metrics.inc("meritorder_token_calibration_samples_total", {"model": model})

    def gauges(self) -> list[tuple[str, str, dict, float]]:
        """Current values for /metrics. GPU figures come from the controller's published state, so every
        gateway reports the same numbers: aggregate them with max(), not sum()."""
        now = time.time()
        out = []
        for b in self.backends.values():
            lab = {"backend": b.name}
            out.append(("meritorder_inflight_requests", "Requests this gateway process has open to the backend.", lab,
                        self.inflight.count(b.name)))
            out.append(("meritorder_backend_available", "1 if the backend can take new requests (enabled, running, circuit closed).",
                        lab, 1.0 if b.available and b.healthy(now) and not b.draining else 0.0))
            rec = getattr(b, "deploy", None)
            if b.kind == "self_hosted" and rec is not None:
                running = rec.get("state") in ("provisioning", "warm", "draining")
                out.append(("meritorder_gpu_replicas", "Replicas the controller has running (billing) for the deployment.", lab,
                            float(rec.get("replicas") or 0) if running else 0.0))
                out.append(("meritorder_gpu_usd_per_hour", "What the deployment's running replicas cost per hour.", lab,
                            float(rec.get("burn_usd_per_hour") or 0) if running else 0.0))
                if rec.get("utilization") is not None:
                    out.append(("meritorder_gpu_utilization", "vLLM load at the controller's last sample (0-1).", lab, float(rec["utilization"])))
                if rec.get("waiting") is not None:
                    out.append(("meritorder_gpu_waiting_requests", "Requests queued in vLLM at the controller's last sample.", lab,
                                float(rec["waiting"])))
        out.append(("meritorder_ledger_rows_waiting", "Ledger rows this gateway process couldn't write yet and holds in memory "
                    "to write again (Postgres away).", {}, float(len(self.ledger_queue))))
        from .realtime import open_sessions

        out.append(("meritorder_transcription_sessions_open", "Live transcription sessions this gateway process has open "
                    "(/v1/realtime): each holds one client socket and one backend connection.", {}, float(open_sessions(self))))
        for m in self.cfg.models:
            if m.name in self.tokens.models:
                out.append(("meritorder_token_ratio", "Prompt tokens the model's replies report per token the gateway estimated "
                            "(the calibration applied to its estimates).", {"model": m.name}, self.tokens.ratio(m.name)))
        for team in self.router.pauses.teams():
            out.append(("meritorder_session_pause_share", "Share of sessions' later turns expected 5-60 minutes after the last "
                        "one, as routing uses it: the team's, counted on every gateway.", {"team": team},
                        self.router.pauses.share(team)))
        return out

    def load(self, pre: dict) -> tuple[dict[str, float], set[str]]:
        """Utilization per self-hosted backend for routing, and the saturated ones whose queue is full.

        The controller samples vLLM's metrics once per cycle; with ``max_concurrency`` set, every gateway
        also counts in-flight requests (its own live, other gateways' as published every couple of
        seconds), so a burst saturates the backend for routing at once."""
        util = dict(pre.get("util") or {})
        others = [counts for gw, counts in (pre.get("inflight") or {}).items() if gw != self.gateway_id]
        full: set[str] = set()
        for b in self.backends.values():
            if b.kind != "self_hosted":
                continue
            replicas = max(1, b.replicas or 1)
            n = self.inflight.count(b.name) + sum(c.get(b.name, 0) for c in others)
            if b.cfg.max_concurrency:
                slots = b.cfg.max_concurrency * replicas
                util[b.name] = max(util.get(b.name, 0.0), n / slots)
                waiting = max(0, n - slots)
                for r in b.replica_set:  # requests sent to one replica directly (affinity) fill that replica
                    key = f"{b.name}#{r.id}"
                    mine = self.inflight.count(key) + sum(c.get(key, 0) for c in others)
                    if mine:
                        util[key] = mine / b.cfg.max_concurrency
            else:
                # vLLM's waiting count from the controller's last sample. Without one from the last 5 minutes (the controller
                # stopped, say), every request the gateways have in flight there may be waiting: the bound holds, not lifts.
                waiting = b.reported_waiting if b.reported_waiting is not None else n
            if waiting >= b.cfg.max_waiting * replicas:
                full.add(b.name)
        return util, full

    @property
    def ledger_queue(self):
        """Ledger rows whose write failed, written again until they land (ledgerqueue.py)."""
        queue = self.__dict__.get("_ledger_queue")
        if queue is None:
            from .ledgerqueue import LedgerQueue

            queue = self.__dict__["_ledger_queue"] = LedgerQueue(self)
        return queue

    async def drain(self, streams: float = 0.0) -> None:
        """Finish background work (ledger writes, telemetry), and write the ledger rows that were waiting to be written
        again. Backends retired by a config change are closed now rather than after their grace period, so shutdown
        doesn't wait for it.

        ``streams``: at shutdown, how many seconds to wait first for streams that were just cut (the server cancels the
        ones still open after `serve --shutdown-seconds`, and goes on at once). Each closes its upstream connection and
        only then starts its ledger write: until it has, there's no task here to wait for, and the row would be lost."""
        deadline = time.monotonic() + streams
        # A stream gives its in-flight slot back when its upstream connection is closed, a moment before its ledger
        # write starts: it's counted as ending until then, so there's no gap in which neither shows.
        while streams and (any(self.inflight.counts().values()) or self.__dict__.get("_ending")) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        while self._tasks:  # a task may start another (a stream's row, then its replay)
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
            await asyncio.sleep(0)  # tasks already done leave the set in their callbacks, which run once this yields
        await self.ledger_queue.flush()
        for task, backends in list(self._retired.items()):
            task.cancel()
            for b in backends:
                await b.close()
        self._retired.clear()

    # ------------------------------------------------------------------ failures

    def backend_worked(self, backend: Backend, model: str) -> None:
        """Count a success for the backend and the model on it, and say so when it was being skipped."""
        if backend.record_success(model):
            self.spawn(alerts.recovered(self.state, backend.name, None))
            self.spawn(alerts.recovered(self.state, backend.name, model))

    def backend_failed(self, backend: Backend, model: str, e: BackendError, served: ModelConfig | None, who: str | None = None) -> None:
        """Count a failure against the backend (or the model on it), and alert when it starts being skipped.
        ``served`` is the model the request was for: the alert lists its other live routes, whatever this one
        request was limited to (a pinned backend, a team's allowed backends). ``who``: the caller, so that 403s and 404s
        that may be about one caller's requests don't stop everyone's (backends/base.py)."""
        now = time.time()
        self.metrics.inc("meritorder_failovers_total", {"backend": backend.name, "status": str(e.status)})
        # A HIPAA-eligible backend's own words may quote the request: kept, logged and alerted without them.
        message = datapolicy.keepable(e.message, False, backend.cfg) or ""
        out = backend.record_failure(now, model, e.status, e.retry_after, message, e.body, who, said=e.said,
                                     in_a_row=self.cfg.routing.breaker_soft_failures)
        if out is None:
            return
        scoped = e.status in MODEL_SCOPED_STATUS
        alternatives = list(dict.fromkeys(
            r.backend for r in (served.routes if served else [])
            if r.backend != backend.name and r.backend in self.backends and self.backends[r.backend].available
            and self.backends[r.backend].skipped(now, r.model) is None))
        log.warning("skipping %s for %.0fs: %s", f"{backend.name} ({model})" if scoped else backend.name, out.until - now, message)
        self.spawn(alerts.outage(self.state, backend.name, model if scoped else None, f"{describe(e.status)} ({message})",
                                 out.until - now, alternatives))

    # ------------------------------------------------------------------ budgets

    async def spend(self, kind: str, ident: str) -> float:
        """This month's spend for the organization, a person or a team, as budgets count it: the ledger, plus what running
        batches have reserved (batches/service.py). Redis keeps it; a missing counter is seeded from Postgres."""
        key = f"{_month_key()}:{kind}:{ident}"
        value = await self.state.get_spend(key)
        if value is None:
            # What requests add while the ledger is read is kept aside and added to the seed, so none is lost. The counter
            # is spend.budget_spend's ledger + reserved (admit() adds the GPU time no request paid for itself), and the
            # worker checks it against the same sum each cycle (counters.py), correcting one that drifted.
            await self.state.begin_seed(key)
            s = await spend.budget_spend(self.store, self.cfg, kind, None if kind == "org" else ident)
            value = await self.state.seed_spend(key, s["ledger"] + s["reserved"])
        return value

    async def gpu_idle(self) -> float:
        """This month's GPU time no request paid for (spend.py): the organization's budget counts it on top of the ledger,
        so a GPU left idle uses the budget up as its bill grows. Read at most once a minute in each gateway process: the
        controller adds GPU time once a cycle. If the store can't answer, the last amount read stands."""
        month, now = _month_key(), time.monotonic()
        cached = self._gpu_idle
        if cached is None or cached[0] != month or now - cached[1] >= GPU_IDLE_TTL:
            try:
                value = await spend.gpu_idle(self.store, self.cfg, month_start())
            except Exception:  # noqa: BLE001 (budgets go on with the last amount; the next minute tries again)
                log.exception("couldn't read GPU spend for the organization's budget")
                value = cached[2] if cached is not None and cached[0] == month else 0.0
            self._gpu_idle = cached = (month, now, value)
        return cached[2]

    async def admit(self, p: Principal, team: TeamConfig, prompt_tokens: int, *args, **kwargs) -> dict:
        """``_admit``, where Redis or Postgres not answering is a 503 that says to try again: budgets and rate limits live
        there, so nothing is let through without them (decision 128)."""
        try:
            return await self._admit(p, team, prompt_tokens, *args, **kwargs)
        except GatewayError:
            raise
        except Exception as e:
            if (refusal := self.unavailable(e)) is None:
                raise
            raise refusal from e

    @staticmethod
    def unavailable(e: Exception) -> GatewayError | None:
        """A 503 for an error that says Redis or Postgres can't be reached, else None."""
        if (what := unreachable(e)) is None:
            return None
        log.error("%s can't be reached, so a request is refused: %s: %s", what, type(e).__name__, e)
        return GatewayError(503, "the gateway can't check budgets and limits right now; try again in a few seconds", "api_error", RETRY_AFTER)

    async def _admit(self, p: Principal, team: TeamConfig, prompt_tokens: int, sid: str | None = None,
                     thread: str | None = None, kv_id: str | None = None, extra_keys: list[str] | None = None,
                     stepping: bool = False, rates: bool = True) -> dict:
        """Budgets, rate limits, and the session cap from one Redis round trip. Returns what it fetched
        (session, session spend, GPU utilization, KV-event notes) for routing. ``extra_keys``: other spend counters to read
        in the same trip (a conversation's own, for expected_cost's task costs). ``rates``: False checks budgets only and
        counts nothing against the rate limits (a live transcription session's periodic check: only its start counts)."""
        month = _month_key()
        keys = {"org": f"{month}:org:all", "user": f"{month}:user:{p.user_id}", "team": f"{month}:team:{p.team}"}
        rl = team.rate_limits
        checks = [
            (rl.user_rpm, f"rpm:user:{p.user_id}", 1, f"{p.user_id} is limited to {rl.user_rpm} requests per minute"),
            (rl.team_rpm, f"rpm:team:{p.team}", 1, f"team '{p.team}' is limited to {rl.team_rpm} requests per minute"),
            (rl.user_tpm, f"tpm:user:{p.user_id}", prompt_tokens, f"{p.user_id} is limited to {rl.user_tpm:,} tokens per minute" if rl.user_tpm else ""),
            (rl.team_tpm, f"tpm:team:{p.team}", prompt_tokens, f"team '{p.team}' is limited to {rl.team_tpm:,} tokens per minute" if rl.team_tpm else ""),
        ]
        checks = [c for c in checks if c[0] is not None and rates]
        pre = await self.state.admit(list(keys.values()) + list(extra_keys or []), [(key, 60, amount) for _, key, amount, _ in checks],
                                     sid, thread, kv_id)
        for kind, key in keys.items():
            if pre["spend"][key] is None:  # first request this month, or Redis was flushed: seed from the ledger
                pre["spend"][key] = await self.spend(kind, "all" if kind == "org" else (p.user_id if kind == "user" else p.team))
        spent = pre["spend"]
        cap = self.cfg.safeguards.org_budget_usd_month
        if cap is not None:
            # The organization's spend: the ledger's counter, and GPU time no request paid for (decision 64).
            pre["gpu_idle"] = idle = await self.gpu_idle()
            if spent[keys["org"]] + idle >= cap:
                raise GatewayError(429, f"the organization's monthly LLM budget of {spend.money(cap)} is used up (spent "
                                        f"{spend.money(spent[keys['org']] + idle)}, GPU time included); "
                                        "an admin can raise it on the console's Controls page", "rate_limit_error", SPENDING_LIMIT)
        # A team stepping down (decision 74) may let stepped-down requests go past its and its people's budgets by
        # grace_share; the organization's budget and the session limit stay hard.
        grace = 1 + (team.budget_step_down.grace_share if stepping and team.budget_step_down else 0.0)
        limit = p.monthly_limit(team.user_budget_usd_month)
        if limit is not None and spent[keys["user"]] >= limit * grace:
            raise GatewayError(429, f"monthly budget of {spend.money(limit)} reached for {p.user_id} "
                                    f"(spent {spend.money(spent[keys['user']])}); ask an admin to raise it", "rate_limit_error", SPENDING_LIMIT)
        if team.budget_usd_month is not None and spent[keys["team"]] >= team.budget_usd_month * grace:
            raise GatewayError(429, f"team '{p.team}' reached its monthly budget of {spend.money(team.budget_usd_month)}", "rate_limit_error",
                               SPENDING_LIMIT)
        for limit, key, _, message in checks:
            if pre["rates"].get(key, 0) > limit:
                retry = max(1, 60 - int(time.time()) % 60)
                raise GatewayError(429, f"rate limit: {message}; retry in {retry}s", "rate_limit_error", {"retry-after": str(retry)})
        if sid is not None and team.max_session_usd is not None:
            s_spent = pre["session_spend"] or 0.0
            if s_spent >= team.max_session_usd:
                raise GatewayError(429, f"this session has spent ${s_spent:,.2f}, reaching the ${team.max_session_usd:,.2f} per-session limit. "
                                        f"Start a new session, or ask an admin to raise max_session_usd.", "rate_limit_error", SPENDING_LIMIT)
        return pre

    @staticmethod
    def spend_keys(p: Principal, session_id: str | None = None, thread: str | None = None) -> list[str]:
        """The counters a request's cost adds to. ``thread``: the conversation's own (``task:``), from which a task's cost is
        its difference between the task's start and end (expected_cost, decision 62)."""
        month = _month_key()
        keys = [f"{month}:user:{p.user_id}", f"{month}:team:{p.team}", f"{month}:org:all"]
        return keys + ([f"session:{session_id}"] if session_id else []) + ([f"task:{thread}"] if thread else [])

    # ------------------------------------------------------------------ entry points

    def reject(self, fmt: str, status: int, message: str, kind: str, headers: dict | None = None) -> Response:
        """An error answered before any backend was called (auth, budget, rate limit, routing): it never reaches the
        ledger, so it's counted in /metrics (labels are status and error kind only, fixed sets), logged with who and why,
        and kept for the console's refused requests (trail.py)."""
        if status == 503 and kind == "authentication_error":  # the key couldn't be checked: nothing is wrong with it
            kind, headers = "api_error", {**RETRY_AFTER, **(headers or {})}
        self.metrics.inc("meritorder_rejected_requests_total", {"status": str(status), "reason": kind})
        resp = error_response(fmt, status, message, kind)
        resp.headers.update(headers or {})
        resp.headers["x-meritorder-request-id"] = self.refusals.add(status, kind, message, (headers or {}).get("x-meritorder-limit"))
        return resp

    async def handle(self, request: Request, client_fmt: str, wire: str = "") -> Response:
        t0 = time.monotonic()
        headers = {k.lower(): v for k, v in request.headers.items()}
        try:
            principal = await self.authn.authenticate(headers, load_test=not wire)
        except AuthError as e:
            return self.reject(client_fmt, e.status, e.message, "authentication_error")
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return self.reject(client_fmt, 400, "request body must be valid JSON", "invalid_request_error")
        # The gateway's own keys (``_meritorder_*``) are never a client's to set.
        return await self.respond(principal, without_internal(body), headers, client_fmt, t0, wire)

    async def respond(self, principal: Principal, body: Any, headers: dict, client_fmt: str, t0: float, wire: str = "",
                      tags: dict | None = None) -> Response:
        """A request read and authenticated, through the pipeline. HTTP, the Responses API's WebSocket transport
        (responses_ws.py) and compaction (responses_compact.py) all come here, so each is routed, admitted, metered and
        stored the same way. ``tags``: ledger tags the gateway sets (RESERVED_TAGS)."""
        turn, echo = None, None
        # The data policy the request is under, its team's included, written into its headers: routing, the response
        # cache, stored mode and every call the gateway makes about it read it there (datapolicy.py).
        headers = datapolicy.effective_headers(self.cfg.team(principal.team), headers)
        if (bad := not_objects(body)) is not None:
            return self.reject(client_fmt, 400, bad, "invalid_request_error")
        if datapolicy.no_content_kept(datapolicy.from_headers(headers)) and (tool := provider_side_tool(body, client_fmt, wire)):
            return self.reject(client_fmt, 403, f"data_policy: HIPAA is required for this request, and {tool} runs at the provider, a "
                                                "service a BAA often leaves out (Anthropic's leaves out code execution and web fetch). "
                                                "Leave it out, or send this request without HIPAA.", "permission_error")
        if wire == "responses":
            from .stored.service import StoredError

            if not isinstance(body, dict):
                return self.reject(client_fmt, 400, "request body must be a JSON object", "invalid_request_error")
            if datapolicy.no_content_kept(datapolicy.from_headers(headers)):
                # HIPAA: the gateway keeps no copy of the content, so nothing is stored and nothing chains from what is.
                if (kept := stores_content(body)) is not None:
                    return self.reject(client_fmt, 403, f"data_policy: HIPAA is required for this request, and {kept}: the gateway keeps "
                                                        "no copy of its content. Send the whole conversation with store: false.",
                                       "permission_error")
                body = {**body, "store": False}  # the Responses API's default is to store
            try:
                # A turn that chains or belongs to a conversation becomes the stateless request it amounts to: the stored
                # history and its own input (stored/service.py). Everything after this sees only that.
                turn = await self.stored.begin(principal, body)
                echo = request_echo(body)
                kept = {k: body[k] for k in ("image_config", "modalities") if k in body}  # for an image in a chat (chat_images.py)
                body = self.stored.rebuilt(turn, body) if turn is not None else responses_to_chat(body)
                body = {**body, **kept} if kept and isinstance(body, dict) else body
            except StoredError as e:
                return self.reject(client_fmt, e.status, e.message, e.kind)
            except ResponsesError as e:
                return self.reject(client_fmt, 400, str(e), "invalid_request_error")
            except (AttributeError, TypeError, KeyError, ValueError) as e:
                log.warning("a Responses request couldn't be read", exc_info=True)
                return self.reject(client_fmt, 400, "the request couldn't be read: a field isn't the shape the Responses API gives it "
                                                    f"({type(e).__name__}: {e})", "invalid_request_error")
            if turn is not None and turn.session_id and not any(headers.get(h) for h in SESSION_HEADERS):
                # The chain's or conversation's: it stays on its route. A copy: the caller's headers may serve other turns
                # (a WebSocket connection's), which have their own sessions.
                headers = {**headers, "x-meritorder-session": turn.session_id}
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            return self.reject(client_fmt, 400, "request body must be a JSON object with a 'messages' list", "invalid_request_error")
        if wire != "responses" and (bad := bad_shape(body, client_fmt)) is not None:
            return self.reject(client_fmt, 400, bad, "invalid_request_error")
        # A chat request asking for an image (an image model, or modalities with "image") is made by the images path and
        # answered in the client's format (chat_images.py, decision 89).
        from . import chat_images
        from .media import MediaError

        try:
            image_model = chat_images.target(self, body)
        except MediaError as e:
            return self.reject(client_fmt, e.status, e.message, e.kind)
        if image_model is not None and principal.tags.get(LOAD_TEST_TAG):
            return self.reject(client_fmt, 400, "a load test's requests are chat only: an image model has no fake", "invalid_request_error")
        if image_model is not None:
            return await chat_images.serve(self, principal, body, headers, client_fmt, wire, image_model, t0, turn)
        body = chat_images.without_images(body)

        async def run() -> Response:
            try:
                return await self._handle(principal, body, headers, client_fmt, t0, wire, turn, echo, tags)
            except (GatewayError, RoutingError) as e:
                return self.reject(client_fmt, e.status, e.message, e.kind, getattr(e, "headers", {}))
            except Exception as e:
                if (refusal := self.unavailable(e)) is None:
                    raise
                return self.reject(client_fmt, refusal.status, refusal.message, refusal.kind, refusal.headers)

        if turn is not None and turn.background:
            return JSONResponse(await self.stored.start_background(turn, run))
        return await run()

    async def count_tokens(self, request: Request) -> Response:
        headers = {k.lower(): v for k, v in request.headers.items()}
        try:
            principal = await self.authn.authenticate(headers)
            body = await request.json()
        except AuthError as e:
            return self.reject("anthropic", e.status, e.message, "authentication_error")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return self.reject("anthropic", 400, "request body must be valid JSON", "invalid_request_error")
        if not isinstance(body, dict):
            return self.reject("anthropic", 400, "request body must be a JSON object", "invalid_request_error")
        team = self.cfg.team(principal.team)
        headers = datapolicy.effective_headers(team, headers)
        if team.agent_tools.mode == "enforce":
            body, _ = self.agent_tools(body, "anthropic", team)  # counted as it would be sent
        if team.screening.secrets != "off":
            body, _ = self.redact_secrets(body, team, refuse=False)  # a count never refuses; the provider sees no secret
        requested = str(body.get("model") or "")
        model = self.cfg.model(requested)
        if model is None and requested not in ("", self.cfg.routing.auto_model) and self.cfg.tier(requested) is None:
            # As /v1/messages says (router.decide): a count for a model that can't serve the request would mislead.
            return self.reject("anthropic", 404, f"model '{requested}' is not configured", "not_found_error")
        if model is not None and not team.allows_model(model.name):
            return self.reject("anthropic", 403, team.model_refusal(model.name), "permission_error")
        try:
            await self.admit(principal, team, 0)  # budgets and request-rate limits; counting uses no tokens
        except GatewayError as e:
            return self.reject("anthropic", e.status, e.message, e.kind, e.headers)
        models = [model] if model else [m for m in self.cfg.models if team.allows_model(m.name)]
        est = estimate({k: body.get(k) for k in ("system", "messages", "tools")})
        now = time.time()
        policy = datapolicy.policy_for(team, headers)
        for m in models:
            for route in m.routes:
                backend = self.backends.get(route.backend)
                # The prompt goes to the backend, so the team's backend policy (e.g. data residency) and the caller's data
                # policy apply, as they do to the request being counted. With no route left, the count is made here.
                if (backend is None or backend.format != "anthropic" or backend.kind == "mock" or not team.allows_backend(route.backend)
                        or not backend.available or not backend.healthy(now, route.model)
                        or (policy is not None and policy.refuses(backend.cfg))):
                    continue
                try:
                    result = await backend.count_tokens({**body, "model": route.model}, headers)
                except BackendError:
                    continue
                if result:
                    if isinstance(result.get("input_tokens"), int):  # an exact count: calibrates the estimate for free
                        self.learn_tokens(m.name, est, result["input_tokens"])
                    return JSONResponse(result)
        return JSONResponse({"input_tokens": self.tokens.count(model.name, est) if model else est.tokens})

    async def embeddings(self, request: Request) -> Response:
        """/v1/embeddings: exact model only (vectors from different models aren't comparable);
        the cheapest healthy backend serving that model wins, with fallback."""
        t0 = time.monotonic()
        headers = {k.lower(): v for k, v in request.headers.items()}
        try:
            principal = await self.authn.authenticate(headers)
            body = await request.json()
        except AuthError as e:
            return self.reject("openai", e.status, e.message, "authentication_error")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return self.reject("openai", 400, "request body must be valid JSON", "invalid_request_error")
        if not isinstance(body, dict) or "input" not in body:
            return self.reject("openai", 400, "request body must include 'model' and 'input'", "invalid_request_error")
        team = self.cfg.team(principal.team)
        headers = datapolicy.effective_headers(team, headers)
        model = self.cfg.model(str(body.get("model") or ""))
        try:
            if model is None or model.kind != "embedding":
                raise GatewayError(404, f"embedding model '{body.get('model')}' is not configured", "not_found_error")
            if not team.allows_model(model.name):
                raise GatewayError(403, team.model_refusal(model.name), "permission_error")
            if team.screening.secrets != "off":
                body, _ = self.redact_secrets(body, team)
            await self.admit(principal, team, count(body.get("input")))
            routes = self.embedding_routes(model, team, headers)
            done = await self.embed_on(model, routes, body, principal.user_id)
        except GatewayError as e:
            return self.reject("openai", e.status, e.message, e.kind, e.headers)
        data, route, backend, tokens, cost = done
        self.record_embedding(principal.user_id, principal.team, principal.key_id, request_tags(headers, principal),
                              str(body.get("model")), model, route, backend, tokens, cost, t0)
        data["model"] = model.name
        return JSONResponse(data, headers={"x-meritorder-model": model.name, "x-meritorder-backend": backend.name,
                                           "x-meritorder-cost-usd": f"{cost:.8f}"})

    def embedding_routes(self, model: ModelConfig, team: TeamConfig, headers: dict[str, str] | None = None) -> list:
        """An embedding model's routes a request may use, in the order to try them: the team's, within the caller's data
        policy, priced, healthy, cheapest first (or, when every one is over capacity, the one that frees up first)."""
        now = time.time()
        usable = [r for r in model.routes
                  if r.backend in self.backends and self.backends[r.backend].format == "openai" and hasattr(self.backends[r.backend], "embed")
                  and self.backends[r.backend].healthy(now) and team.allows_backend(r.backend)]
        if (policy := datapolicy.policy_for(team, headers)) is not None:  # the team's and the caller's data policy (decision 72)
            why = {r.backend: no for r in usable if (no := policy.refuses(self.backends[r.backend].cfg))}
            usable = [r for r in usable if r.backend not in why]
            if why and not usable:
                raise GatewayError(403, datapolicy.refusal(policy, why), "permission_error")
        # An unknown price must never look free: a route with none isn't used (GPUs are charged by their time instead).
        unpriced = [r for r in usable if needs_price(r, self.backends[r.backend].kind)]
        usable = [r for r in usable if r not in unpriced]
        if unpriced and not usable:
            raise GatewayError(503, unpriced_message(model.name, unpriced), "overloaded_error")
        routes = sorted((r for r in usable if self.backends[r.backend].healthy(now, r.model)), key=lambda r: (not r.priced, r.cost_price().input))
        if not routes:  # every route is over capacity: try the one that frees up first rather than refuse
            busy = [(o.until, r) for r in usable if (o := self.backends[r.backend].skipped(now, r.model)) and o.capacity]
            routes = [r for _, r in sorted(busy, key=lambda x: x[0])]
        return routes

    async def embed_on(self, model: ModelConfig, routes: list, body: dict, who: str | None = None) -> tuple[dict, Any, Backend, int, float]:
        """Send an embeddings request down these routes until one answers: (response, route, backend, tokens, cost).
        A GPU's cost is its time (chargeback), as a chat request's is, whether or not its route has a price; a reply
        that reports no usage is counted here, never taken as free."""
        last: BackendError | None = None
        for route in routes[: self.cfg.routing.max_attempts]:
            backend = self.backends[route.backend]
            try:
                resp = await backend.embed({**body, "model": route.model})
                check_body(resp, "openai", backend.name)
            except BackendError as e:
                last = e
                if e.retryable or e.status in NEXT_BACKEND_ON:
                    self.backend_failed(backend, route.model, e, model, who)
                    continue
                break
            if backend.record_success(route.model):
                self.spawn(alerts.recovered(self.state, backend.name, None))
                self.spawn(alerts.recovered(self.state, backend.name, route.model))
            data = resp.body or {}
            tokens = int((data.get("usage") or {}).get("prompt_tokens") or (data.get("usage") or {}).get("total_tokens") or 0)
            if tokens <= 0:
                tokens = count(body.get("input"))  # the provider didn't say: the gateway's own count of what was sent
            if backend.kind == "self_hosted":
                cost = chargeback(getattr(backend, "live_cost_per_hour", None) or backend.cfg.gpu_cost_per_hour,
                                  backend.cfg.capacity_tokens_per_second, Usage(input_tokens=tokens))
            else:
                cost = tokens * route.cost_price().input / 1e6
            return data, route, backend, tokens, cost
        if last is None:
            raise GatewayError(503, f"no healthy backend serves '{model.name}'", "overloaded_error")
        raise GatewayError(last.status, last.message, kind_for_status(last.status))

    def record_embedding(self, user_id: str, team: str, key_id: str | None, tags: dict, requested: str, model: ModelConfig, route,
                         backend: Backend, tokens: int, cost: float, t0: float) -> None:
        row = {f: 0 for f in ("cache_read_tokens", "cache_write_tokens", "output_tokens", "list_cost", *SAVINGS_FIELDS)}
        row.update(id=uuid.uuid4(), ts=datetime.now(UTC), user_id=user_id, team=team, key_id=key_id,
                   session_id=None, tags=tags,
                   client_format="embeddings", requested_model=requested, floor=None, served_model=model.name,
                   upstream_model=route.model, backend=backend.name, backend_kind=backend.kind, status=200, error=None,
                   stream=False, upgraded=False, proxy_cache=False, input_tokens=tokens,
                   latency_ms=int((time.monotonic() - t0) * 1000), ttft_ms=None,
                   actual_cost=cost, served_api_cost=cost, baseline_cost=cost)
        row["list_cost"] = cost
        month = _month_key()
        self.observe(row, spend_keys=[f"{month}:user:{user_id}", f"{month}:team:{team}", f"{month}:org:all"])
        self.spawn(self.ledger_queue.write(row))

    async def embed_for(self, team: TeamConfig, model_name: str, texts: list[str], user_prefix: str,
                        headers: dict[str, str] | None = None) -> list[list[float]] | None:
        """The gateway's own embeddings (the work classifier's, work.py): the model's routes the team may use, in one
        request. Its cost goes on the ledger as ``<user_prefix>:<team>``'s, when there is one (a local model's is $0, and
        isn't recorded). None when the model isn't an embedding model, or no route answered. ``headers``: the data
        policy of the request the text came from (policy_headers): routes it refuses aren't used."""
        model = self.cfg.model(model_name)
        if model is None or model.kind != "embedding" or not texts:
            return None
        t0 = time.monotonic()
        try:
            data, route, backend, tokens, cost = await self.embed_on(model, self.embedding_routes(model, team, headers), {"input": texts})
        except GatewayError as e:
            log.info("the work classifier's embeddings on %s failed (HTTP %s)", model_name, e.status)
            return None
        items = sorted((d for d in data.get("data") or [] if isinstance(d, dict)), key=lambda d: int(d.get("index") or 0))
        vecs = [d.get("embedding") for d in items]
        if len(vecs) != len(texts) or not all(isinstance(v, list) and v for v in vecs):
            return None
        if cost > 0:
            user = f"{user_prefix}:{team.name}"
            self.record_embedding(user, team.name, None, {JUDGED_TAG: "work_embedding"}, model_name, model, route, backend, tokens, cost, t0)
        return [[float(x) for x in v] for v in vecs]

    async def ocr(self, request: Request) -> Response:
        """/v1/ocr (ocr.py): a document's text, from an OCR model's cheapest healthy backend."""
        from . import ocr

        return await ocr.serve(self, request)

    # ------------------------------------------------------------------ pipeline

    async def _handle(self, principal: Principal, body: dict, headers: dict, client_fmt: str, t0: float, wire: str = "",
                      turn=None, echo: dict | None = None, gateway_tags: dict | None = None) -> Response:
        """``turn``: a /v1/responses turn in stored mode (stored.service.StoredTurn), already rebuilt into ``body``;
        ``echo``: what a /v1/responses reply repeats from its request."""
        if principal.internal and (why := self.stops.refusal(principal)):  # the gateway's own requests carry no key to check
            raise GatewayError(403, why, "permission_error")
        team = self.cfg.team(principal.team)
        tool_tags: dict[str, str] = {}
        if team.agent_tools.mode != "off":
            # Before anything reads the request: what's left out is left out every turn, so routing, sessions and the
            # prompt cache all see the same request turn to turn.
            body, tool_tags = self.agent_tools(body, client_fmt, team)
        if team.screening.secrets != "off":
            # Before anything reads it too: the same secret becomes the same marker every turn (redact.py, decision 79).
            body, redacted = self.redact_secrets(body, team)
            tool_tags = {**tool_tags, **redacted}
        stream = bool(body.get("stream"))
        # HIPAA: nothing derived from the content is kept, and the hashes that must be (a session's fingerprint, its
        # prefix) are keyed, so a guessed text can't be checked against them.
        no_content = datapolicy.no_content_kept(datapolicy.from_headers(headers))
        hash_key = await self.content_key() if no_content else None
        sid, sid_source = session_id(headers, body, client_fmt, principal.user_id, hash_key)
        thread = sid + thread_suffix(headers)  # the conversation within the session (a subagent, a side request)
        est = estimate(body)  # once per request: each model then gets it in its own tokens (Router, tokens.Calibration)
        prompt_tokens = est.tokens
        kv_id = kv_session_id(session_key(principal.user_id, thread))
        cascade = self.router.cascades(team)  # this team's tasks may escalate (expected_cost, decision 62)
        tracked = self.router.model_choice(team)[0] == "expected_cost"  # its tasks' costs and tool results are followed
        task_keys = [f"task:{kv_id}", f"task-base:{kv_id}"] if tracked else []
        stepping = steps_down(self.cfg, team, str(body.get("model") or ""))
        # A load test (loadtest.py): the whole path runs, but its provider is a fake, and nothing it does is learned from,
        # charged, cached or counted against a real backend. Its team's rate limits apply only when the test asks.
        load_test = principal.tags.get(LOAD_TEST_TAG)
        rates = not load_test or headers.get(LOAD_TEST_LIMITS_HEADER, "").lower() == "apply"
        pre = await self.admit(principal, team, prompt_tokens, session_key(principal.user_id, sid),
                               session_key(principal.user_id, thread), kv_id, task_keys, stepping=stepping, rates=rates)
        spent = {k: (pre.get("spend") or {}).get(k) or 0.0 for k in task_keys}
        now = time.time()
        session = Session.from_dict(pre["session"], sid, thread)
        is_new = session.turns == 0
        if not is_new and session.last_seen and not load_test:
            self.router.pauses.observe(team.name, now - session.last_seen, now)  # how long people pause between turns
        compacted = session.compacted(body, hash_key)
        if compacted:
            session.warm_until, session.placement = {}, {}
            boundary = True
        else:
            boundary = is_new or is_task_boundary(body)
        utilization, queue_full = self.load(pre)
        learning = self.cfg.routing.learned.mode != "off" and bool(session.learn_row)
        if not is_new and (learning or tracked) and not load_test:
            self.follow_up(session, body, headers, compacted, boundary, prompt_tokens, spent if tracked else None)
        # A human message that carries on a task of a team routing by expected cost (a correction, or the code left failing
        # and a prompt no harder than the task's level) is the cascade's first chance to escalate: the task, its model and
        # its evidence go on (decisions 62 and 67).
        continuing = (boundary and cascade and not is_new and not compacted and bool(session.model) and session.task is not None
                      and self.router.carries_on(session, body, headers, prompt_tokens))
        if boundary and not continuing:
            session.learn_row = None  # a new task: what follows is about this one (set again if it gets a row)
            session.hint = (headers.get("x-route-hint") or "").lower() or None  # what it started with (follow_up compares)
            session.explore = session.outcome = session.task = None
        context = None
        if boundary and not continuing and tracked and self.learned.key_loaded:
            seed = self.learned.seed
            context = TaskContext(team.name, repo_hash(body, seed), project_hash(request_tags(headers, principal), seed),
                                  triage_buckets(_recent_user_text(body, 1), seed) if self.cfg.routing.success.mode != "off" else [])
        # Exploration (decision 59): only on live traffic people sent, never one pinned to a backend; never up when a budget
        # is nearly spent.
        explore = not (headers.get("x-meritorder-backend") or principal.internal or principal.tags.get("eval_run") or load_test)
        # Moderation (moderation.py, decision 82): started beside routing, whenever a person wrote something not read yet.
        mod = team.moderation
        mod_future: asyncio.Future | None = None
        mod_tags: dict[str, str] = {}
        mod_read = 0
        if compacted:
            session.moderated = 0  # the history was rewritten: what a person wrote in it is read again
        if mod.mode != "off" and not principal.internal and not principal.tags.get("eval_run") and not load_test:
            if boundary and not continuing:
                session.flagged = None  # a new task; one that carries on keeps what its earlier prompts were flagged for
            # Every message a person wrote that hasn't been checked yet, not only the last: a first request can arrive
            # with a history, and a flagged prompt in it is still the task's prompt. And on any request, not only one
            # that starts a task: a prompt can arrive beside a tool result, or before an assistant message the client
            # wrote, and neither is a task start (sessions.is_task_boundary).
            prompt_text, mod_read = moderation.unread(body, session.moderated, mod.read_chars)
            if not prompt_text.strip():
                session.moderated = mod_read  # tool results and the model's turns: nothing a person wrote to look at again
            elif skip := moderation.skipped(self, team, headers):
                # The prompt may not go to the moderation backend (the caller's data policy, or the team's backends), so
                # it isn't sent. A caller must not get past a team's moderation by sending a policy header: refuse
                # refuses, and route treats the task as flagged.
                self.metrics.inc("meritorder_moderation_total", {"outcome": "skipped", "team": team.name})
                mod_tags = {"moderation": "skipped"}
                if mod.mode == "refuse":
                    raise GatewayError(403, f"data_policy: team '{team.name}' refuses requests that moderation flags, and this one "
                                            f"can't be checked ({skip})", "permission_error")
                if mod.mode == "route":
                    session.flagged = sorted({*(session.flagged or []), moderation.UNCHECKED})
            else:
                mod_future = asyncio.ensure_future(moderation.check(self, team, prompt_text))
                if mod.mode == "shadow":
                    session.moderated = mod_read  # route and refuse: once the result is in (below)
        # Screening before routing: whether the session has now read untrusted content decides where it may go.
        screen_tags = (self.screen(session, body, team.name, policy_headers(headers), audit=not load_test)
                       if team.screening.screens() or team.audit.enabled else {})
        route_team = self.untrusted_team(team, session, principal, str(body.get("model") or ""))
        stepped = step_down(pre, principal, team, self.cfg) if stepping else None  # budget_step_down (decision 74)
        # What every routing decision of this request is made with: the first, and any made again further down (the
        # per-request cost limit, a prompt too long for the model). Each is then narrowed the same way (self.narrow).
        route_args: dict[str, Any] = dict(
            level_cap=stepped[0] if stepped else None,
            requested=str(body.get("model") or ""),
            team=route_team,
            body=body,
            headers=headers,
            session=None if is_new else session,
            prompt_tokens=est,
            boundary=boundary and not continuing,
            utilization=utilization,
            now=now,
            queue_full=queue_full,
            kv=pre.get("kv"),
            client=wire or client_fmt,
            context=context,
        )
        decision = self.router.decide(
            **route_args,
            explore=explore and team.exploration.enabled,
            explore_up=headroom(pre, principal, team, self.cfg),
            cascade=("human" if continuing else "now" if cascade and not boundary else None),
        )
        if decision.learned is not None:
            self.metrics.inc("meritorder_learned_router_total", {"mode": decision.learned.mode, "outcome": decision.learned.outcome})
        if mod_future is not None and mod.mode in ("route", "refuse"):
            try:
                cats = await asyncio.wait_for(asyncio.shield(mod_future), mod.wait_ms / 1000)
                mod_tags = moderation.tag(cats)
                session.flagged = sorted({*(session.flagged or []), *(cats or [])}) or None
                if cats is not None:
                    session.moderated = mod_read  # read; a check that failed or was late is made again at the next prompt
            except TimeoutError:
                mod_tags = moderation.tag(None, late=True)
            mod_future = None
        what = ", ".join(session.flagged or [])
        if mod.mode == "refuse" and session.flagged:
            raise GatewayError(400, f"this request was flagged by moderation ({what}), and team '{team.name}' refuses flagged requests",
                               "invalid_request_error")
        pinned = headers.get("x-meritorder-backend")
        # An eval run's key may pin too: a run measures each model on one route (its own provider's API).
        if pinned and not (principal.at_least("admin") or principal.tags.get("eval_run")):
            raise GatewayError(403, "only admins can pin a backend with X-MeritOrder-Backend", "permission_error")
        # Several replies in one request (chat completions' n): only a Chat Completions backend writes them.
        replies = choices(body, strict=False) if client_fmt == "openai" and not wire else 1
        narrowed = self.narrow(decision, team, session, principal, pinned, replies)
        if (narrowed.get("flagged") is False or narrowed.get("replies") is False) and decision.auto and not route_args["boundary"]:
            # Flagged in the middle of a task (a prompt beside a tool result), with the session kept on a model that isn't
            # one of the safe ones: decided again as a task start, so it can move to one. The same for several replies
            # asked of a session kept on a model that writes one.
            decision = self.router.decide(**{**route_args, "boundary": True})
            narrowed = self.narrow(decision, team, session, principal, pinned, replies)
        if narrowed.get("flagged") is False:
            raise GatewayError(400, f"this request was flagged by moderation ({what}), and none of the models team '{team.name}' "
                                    "sends flagged requests to (moderation.safe_models) can take it", "invalid_request_error")
        if "flagged" in narrowed:
            mod_tags = mod_tags or moderation.tag(session.flagged)
        if "untrusted" in narrowed:
            screen_tags["untrusted_route"] = narrowed["untrusted"]
            self.metrics.inc("meritorder_untrusted_routes_total", {"team": team.name, "outcome": narrowed["untrusted"]})
        if pinned:
            if not decision.candidates:
                live = self.backends.get(pinned)
                out = live.skipped(now) if live else None
                if out is None and live is not None:
                    out = next(iter(live.cooling_models(now).values()), None)
                if out is not None:
                    wait = max(1, int(out.until - now))
                    raise GatewayError(503, f"backend '{pinned}' is being skipped for {wait}s more after it failed "
                                            f"({describe(out.status) if out.status else 'repeated errors'}): {out.message}",
                                       "overloaded_error", {"retry-after": str(wait)})
                state = (getattr(live, "deploy", None) or {}).get("state") or "api_only"
                named = self.cfg.model(str(body.get("model") or ""))  # None for auto or a tier
                serves = named is not None and any(r.backend == pinned for r in named.routes)
                if live is not None and live.cfg.serve is not None and serves and state not in ("warm", "draining"):
                    # A GPU deployment that's starting or stopped: wait, rather than a request that's wrong. Gateways see
                    # the controller's states within 5 seconds.
                    what = "it's starting" if state == "provisioning" else "it isn't running; it starts when demand pays for it"
                    raise GatewayError(503, f"backend '{pinned}' isn't serving now: {what}", "overloaded_error", {"retry-after": "5"})
                if named is None:
                    raise GatewayError(400, f"backend '{pinned}' (X-MeritOrder-Backend) serves none of the models this request can "
                                            f"go to ({decision.requested or self.cfg.routing.auto_model}); name a model it serves, "
                                            "or leave the header out", "invalid_request_error")
                raise GatewayError(400, f"backend '{pinned}' does not serve this model", "invalid_request_error")
        max_usd = self.cfg.safeguards.max_request_usd
        n_choices = choices(body)  # refuses an n that isn't a whole number from 1 to MAX_CHOICES
        check_service_tier(body)
        decision.candidates = check_price_options(body, decision.candidates)

        def tokens(c: Candidate) -> int:
            """The prompt in this candidate's model's tokens (the router counted it; the estimate if not)."""
            return c.prompt_tokens or self.tokens.count(c.model.name, est)

        def worst(c) -> float:
            if c.backend.kind == "self_hosted":
                return 0.0  # paid for by the hour, not per request
            # ``n`` choices are n replies, each as long as the allowance: the provider bills every one.
            return self.worst_case(body, c, tokens(c), n_choices * self.output_allowance(body, c, tokens(c))[0])

        if max_usd is not None:
            # A client's own max_tokens is a promise: refuse what could cost more than the limit. Without one, the
            # reply may be as long as the model allows, less whatever wouldn't fit under the limit (output_allowance).
            within = [c for c in decision.candidates if worst(c) <= max_usd and self.output_allowance(body, c, tokens(c))[0] > 0]
            if not within and ((decision.explore and decision.explore.get("arm") != "served") or decision.escalation):
                # Exploring or escalating must never be why a request is refused: route it as it would have gone.
                decision = self.router.decide(**route_args)
                self.narrow(decision, team, session, principal, pinned, replies)
                decision.candidates = check_price_options(body, decision.candidates)
                within = [c for c in decision.candidates if worst(c) <= max_usd and self.output_allowance(body, c, tokens(c))[0] > 0]
            if not within and decision.candidates:
                cheapest = min(decision.candidates, key=worst)
                lowest = worst(cheapest)
                asked = body.get("max_tokens") or body.get("max_completion_tokens")
                what = f"up to {int(asked):,} output" if asked else "before any output"
                if asked and n_choices > 1:
                    what += f" for each of {n_choices} choices (n)"
                raise GatewayError(400, f"this request could cost ${lowest:,.2f} ({tokens(cheapest):,} input tokens, {what}), "
                                        f"above the ${max_usd:,.2f} per-request limit. Lower max_tokens, shorten the context, or use a cheaper model.",
                                   "invalid_request_error")
            decision.candidates = within
        if not decision.candidates:
            # A decision made again (above) and then narrowed to nothing: the router refuses a request nothing can serve,
            # but what's narrowed afterwards can leave none. An answer that says so, not a failed assertion further down.
            raise GatewayError(503, "no backend is available for this request once the team's rules (moderation, screening, a pinned "
                                    "backend) and the per-request cost limit are applied; try again later, or ask for another model",
                               "overloaded_error")
        tags = {**request_tags(headers, principal), **(gateway_tags or {})}
        if decision.floor is not None and "capped at" in decision.floor.reason and "budget_step_down" in decision.floor.reason:
            tags["budget_step_down"] = str(decision.floor.level)  # this task went to cheaper models to save the budget
        tags.update(tool_tags)
        tags.update(mod_tags)
        tags.update(screen_tags)
        # Compression's comparison (decision 116): every request of a session the client named gets its arm, whether or not
        # there's anything to compress. The whole session draws once, its subagents too. Not the gateway's own requests, evals
        # or load tests, nor a session guessed from the first prompt: calls that share a template would share one.
        trial = team.compression
        if (trial.holdout and trial.on and sid_source != "fingerprint"
                and not (principal.internal or principal.tags.get("eval_run") or "eval" in tags or load_test)):
            tags[ARM_TAG] = draw_arm(principal.team, session_key(principal.user_id, sid), trial.holdout)
            tags[SHARE_TAG] = f"{trial.holdout:g}"
        work_tags, work_pending = self.work.start(session, body, headers, team, boundary and not continuing,
                                                  bool(principal.internal or principal.tags.get("eval_run") or "eval" in tags or load_test))
        tags.update(work_tags)
        arm = decision.explore if boundary or decision.explore else session.explore
        if arm and arm.get("arm") != "served" and decision.floor is not None:
            tags["explore"], tags["explore_from"] = arm["arm"], f"{decision.floor.task}:{arm['from']}"  # every turn of the task
        charge = 0.0
        if decision.escalation is not None:
            # The escalation's first request carries what the failed attempt would have cost on the baseline model, taken off
            # its routing savings and its baseline: without Merit Order that attempt wouldn't have been made (decision 62).
            task = session.task or {}
            charge = max(spent.get(f"task-base:{kv_id}", 0.0) - float(task.get("base0") or 0.0), 0.0)
            session.task = {**task, "escalations": decision.escalation["n"], "from": [*task.get("from", []), decision.escalation["from"]],
                            "reasons": [*task.get("reasons", []), decision.escalation["reason"]],
                            "charged": round(float(task.get("charged") or 0.0) + charge, 6),
                            "base0": spent.get(f"task-base:{kv_id}", 0.0)}  # a later escalation charges only what came after
        if session.task and session.task.get("escalations"):
            tags["escalation"], tags["escalated_from"] = str(session.task["escalations"]), session.task["from"][-1]
        charge_once = [charge] if charge else []  # every attempt's Ctx shares it; the answer's row takes it
        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))

        rc_key = None
        if wanted(team.response_cache, headers) and wire != "responses" and not load_test:  # a fake answer never reaches a person
            rc_key = cache_key(client_fmt, body, principal.team, principal.user_id, team.response_cache, headers)
            hit = await self.state.get_json(rc_key)
            if hit:
                return self.cached_response(hit, principal, decision, client_fmt, session, stream, tags, t0, include_usage)

        # Judged labels (opt-in per team): sampled now, while the prompt is in memory; replayed after the answer, in the
        # background. The body isn't changed by what follows (translations and cache markers make copies).
        # HIPAA: no judged-label sample (a replay and a judge are two more recipients) and no model compression (its
        # service isn't a backend the policy can check).
        sample = (await self.judged.pick(principal, team, decision, est, headers, tags, client_fmt, body)
                  if decision.learned and not no_content and not load_test else None)

        # The same history every turn (cache-safe): the rules are deterministic, and the model's decisions are stored.
        held_out = tags.get(ARM_TAG) == HELD_OUT
        picked = None
        if (team.compression.lines.enabled and not held_out and not no_content
                and not (principal.internal or principal.tags.get("eval_run") or load_test)):
            first = decision.candidates[0]
            picked = await self.line_picker.pick(body, client_fmt, team, headers, sid,
                                                 None if first.backend.kind == "self_hosted" else first.route.cost_price().input)
        send_body, compression = await self.compress(body, client_fmt, team, model=not no_content, held_out=held_out, picked=picked)

        last_error: BackendError | None = None
        failed: set[str] = set()
        failed_routes: set[tuple[str, str]] = set()
        failed_over: list[str] = []
        refused: list[str] = []
        attempts = 0
        queue = list(decision.candidates)
        # A provider that reserves credit for the whole output (OpenRouter) refuses a request whose maximum its account
        # can't cover, and says what it can: the same route is tried again with that, a real limit, not a guess. Up to
        # AFFORD_TRIES times, since other requests in flight reserve credit too and what's affordable can shrink meanwhile.
        afford: dict[int, int] = {}
        afford_tries: dict[int, int] = {}
        # The last failed attempt, when its provider had written part of a reply the gateway was assembling (it bills
        # that): recorded as an attempt's row once another attempt follows, or on the request's own row if none does.
        cut: tuple[Ctx, Usage, bool, BackendError] | None = None
        while queue:
            cand = queue.pop(0)
            if cand.backend.name in failed or (cand.backend.name, cand.route.model) in failed_routes:
                continue  # same credentials and endpoint (or the same busy model): it would fail the same way
            if cand.model.name in refused:
                continue  # the same model would refuse again
            if attempts >= self.cfg.routing.max_attempts:
                break
            attempts += 1
            upstream_body, proxy_cache = self.build_upstream(send_body, client_fmt, cand, thread, decision, session, tokens(cand),
                                                             stored=turn)
            output_limit = self.output_allowance(body, cand, tokens(cand))
            if id(cand) in afford:
                upstream_body.pop("max_completion_tokens", None)
                upstream_body["max_tokens"] = afford[id(cand)]
                output_limit = (afford[id(cand)], "provider credit")
            ctx = Ctx(principal, team, decision, cand, client_fmt, session, body, prompt_tokens, proxy_cache, stream,
                      include_usage, t0, tags, compression=compression, cache_key=rc_key, wire=wire, kv_id=kv_id,
                      charge=charge_once, task_spent=spent if tracked else None,
                      output_limit=output_limit, estimate=est, stored=turn, echo=echo, sample=sample,
                      upstream_effort=((upstream_body.get("output_config") or {}).get("effort") or upstream_body.get("reasoning_effort")
                             or (upstream_body.get("reasoning") or {}).get("effort")),
                      cache_ttls=marker_ttls(upstream_body), work=work_pending, moderation=mod_future,
                      trace_carrier={k: headers[k] for k in ("traceparent", "tracestate") if k in headers}, no_content=no_content)
            ttl = cand.backend.cfg.timeout_seconds + 60
            if load_test:  # the fake answers: the real backend is never called, nor counted busy
                release, target, sender = (lambda: None), {}, self.load_test_backend(cand.backend.format)
            else:
                release = self.inflight.acquire(cand.backend.name, ttl)
                if cand.replica is not None:
                    release = _both(release, self.inflight.acquire(f"{cand.backend.name}#{cand.replica.id}", ttl))
                # A GPU gets the replica chosen for the session (else its endpoint picks) and the session's id, which vLLM
                # puts on its KV events.
                target = {"base_url": cand.replica.url if cand.replica else None, "session_tag": kv_id} if cand.self_hosted else {}
                sender = cand.backend
                self.look_up_containers(ctx, upstream_body)
            sent_at = ctx.sent_at = time.monotonic()
            try:
                resp = await sender.send(upstream_body, stream, headers, **target)
                # Errors after a 200 (Anthropic's in-stream overload, OpenRouter's error chunks) and streams that
                # never start are failures too: nothing has reached the client yet, so the next source can take it.
                if resp.events is not None:
                    limit = cand.backend.cfg.first_byte_timeout()
                    resp = await start_stream(resp, cand.backend.format, cand.backend.name,
                                              max(1.0, limit - (time.monotonic() - sent_at)) if limit else None,
                                              self.cfg.routing.stream_commit_seconds)
                else:
                    check_body(resp, cand.backend.format, cand.backend.name)
            except BackendError as e:
                release()
                last_error = e
                log.warning("backend %s (%s) failed (%s): %s", cand.backend.name, cand.route.model, e.status,
                            datapolicy.keepable(e.message, no_content, cand.backend.cfg))
                if cut is not None:
                    self.failed_attempt(*cut)
                cut = (ctx, *self.broken_off_usage(ctx, e.partial, e.status), e) if e.partial is not None else None
                if e.unreachable and cand.replica is not None:
                    # This gateway can't reach the replica directly (a private address, a firewall): skip it for a
                    # while and send this request to the deployment's endpoint, which picks a replica itself.
                    self.metrics.inc("meritorder_gpu_replica_unreachable_total", {"backend": cand.backend.name})
                    cand.backend.unreachable[cand.replica.id] = time.time() + UNREACHABLE_SECONDS
                    cand.replica = None
                    queue.insert(0, cand)
                    attempts -= 1
                    continue
                n = affordable(e)
                if n and afford_tries.get(id(cand), 0) < AFFORD_TRIES and output_limit[1] != "client" and n < output_limit[0]:
                    afford[id(cand)] = n
                    afford_tries[id(cand)] = afford_tries.get(id(cand), 0) + 1
                    queue.insert(0, cand)
                    attempts -= 1  # the same attempt, asking for what the account can pay for
                    continue
                if too_long(e):
                    # The request's size, not the backend: only a model with a bigger window can take it. For auto,
                    # try one (re-deciding if the session was pinned to this model); a named model can't move.
                    window = cand.model.context_window
                    reported = reported_prompt_tokens(e.message)
                    if reported:  # the provider said how big the prompt really is: the next estimate for this model learns
                        self.learn_tokens(cand.model.name, ctx.sent_estimate, reported)

                    def roomier(c, window=window, name=cand.model.name) -> bool:
                        return c.model.name != name and (window is None or (c.model.context_window or math.inf) > window)

                    bigger = [c for c in queue if roomier(c)]
                    if decision.auto and not bigger and window and not pinned:
                        # Count the prompt as at least too big for this window, whatever the estimate says.
                        need = int(window / FIT_SHARE) + 1
                        bigger_est = est if est.tokens >= need else Estimate(text=need - est.media[0], media=est.media)
                        # As a task start (boundary), so a session kept on this model can move; all else as the first time.
                        again = self.router.decide(**{**route_args, "requested": decision.requested, "prompt_tokens": bigger_est,
                                                      "boundary": True})
                        self.narrow(again, team, session, principal, pinned, choices(body, strict=False) if client_fmt == "openai" and not wire else 1)
                        bigger = [c for c in again.candidates if roomier(c) and (max_usd is None or worst(c) <= max_usd)]
                    if decision.auto and bigger:
                        failed_over.append(f"{cand.backend.name}/{cand.route.model} prompt too long")
                        queue = bigger
                        continue
                    break
                if not load_test:
                    self.spawn(self.state.record_backend(cand.backend.name, False, int((time.monotonic() - t0) * 1000), None))
                if e.retryable or e.status in NEXT_BACKEND_ON:
                    if not load_test:
                        self.backend_failed(cand.backend, cand.route.model, e, cand.model, principal.user_id)
                    if e.status in MODEL_SCOPED_STATUS:
                        failed_routes.add((cand.backend.name, cand.route.model))
                    else:
                        failed.add(cand.backend.name)
                    failed_over.append(f"{cand.backend.name}/{cand.route.model} {e.status}")
                    continue
                break
            except BaseException:
                release()
                raise
            if resp.events is None:
                release()
            else:
                resp._close = _then(resp._close, release)  # streams count until they finish
            if cut is not None:
                self.failed_attempt(*cut)
                cut = None
            ctx.provider_chained = resp.provider_chained
            # A stream hasn't worked until it has ended as a reply does: its success is counted then, and a failure before
            # that (an error in it, a cut-off) is counted against the backend (stream_response). Counted here, at the
            # hand-over, a backend that broke every stream after its first words was cleared by each one and never skipped.
            if resp.events is None and not load_test:
                self.backend_worked(cand.backend, cand.route.model)
            ctx.refused_by = list(refused)
            ctx.failed_over = failed_over
            # Another model still to be tried: one tried already (and failed) would only bring back its error.
            others = [c for c in queue if c.model.name not in refused and c.model.name != cand.model.name
                      and c.backend.name not in failed and (c.backend.name, c.route.model) not in failed_routes]
            if decision.auto and team.refusal_fallback and others and attempts < self.cfg.routing.max_attempts:
                was_refused, resp, usage = await self.detect_refusal(resp, cand.backend.format, stream)
                if was_refused:
                    if stream and not load_test:  # a refusal is an answer: the backend worked (a reply read whole was counted above)
                        self.backend_worked(cand.backend, cand.route.model)
                    log.info("%s refused an auto request; retrying on another model", cand.model.name)
                    refused.append(cand.model.name)
                    # Its cost with no baseline of its own: the answer's row carries the one baseline the request has.
                    if not stream and cand.backend.format == "openai":
                        self.note_reply(ctx, (((resp.body or {}).get("choices") or [{}])[0].get("message") or {}).get(HOSTED_ITEMS_KEY))
                    self.spawn(self.settled_persist(ctx, usage, 200, REFUSED, None, False, extra_attempt=True))
                    continue
            # Update session metadata before responding: a harness may send its next turn
            # the instant the last byte arrives, and it must see this turn's routing.
            try:
                await self.update_session(ctx)
            except Exception:
                log.exception("failed to update session %s", thread)
            if stream:
                return self.stream_response(resp, ctx)
            return await self.json_response(resp, ctx)

        assert last_error is not None
        if cut is not None and cut[0] is ctx and cut[1].total_tokens:
            # The last attempt was cut off after its provider had written something: the request's row carries that cost.
            self.spawn(self.settled_persist(ctx, cut[1], last_error.status, last_error.message, None, cut[2]))
        else:
            if cut is not None:
                self.failed_attempt(*cut)
            self.spawn(self.persist(ctx, Usage(), Costs(0, 0, 0, 0, 0, 0, 0), last_error.status, last_error.message, None))
        message = last_error.message
        if too_long(last_error) and not re.search(r"prompt is too long", message, re.IGNORECASE):
            # Say it the way Anthropic's API does, whichever provider refused: Claude Code compacts the conversation
            # when it sees "prompt is too long", and only then.
            message = f"prompt is too long: {message}"
        resp = error_response(client_fmt, last_error.status, message, kind_for_status(last_error.status))
        if last_error.retry_after:  # pass the provider's advice on to the client (Claude Code and the SDKs honor it)
            resp.headers["retry-after"] = str(max(1, round(last_error.retry_after)))
        return resp

    def failed_attempt(self, ctx: Ctx, usage: Usage, estimated: bool, e: BackendError) -> None:
        """A ledger row for an attempt that failed after its provider had written part of a reply (a non-streamed reply
        assembled from a stream that broke off): the provider bills the prompt and what it wrote, and the request went
        on to another route. Costed like a stream that broke off (broken_off_usage), with no baseline of its own, as a
        refused attempt's row is."""
        if usage.total_tokens:
            self.spawn(self.settled_persist(ctx, usage, e.status, e.message, None, estimated, extra_attempt=True))

    def follow_up(self, session: Session, body: dict, headers: dict, compacted: bool, boundary: bool = False,
                  prompt_tokens: int = 0, spent: dict | None = None) -> None:
        """What the client does after an answer, counted against the task it followed (the learned router's labels): the
        same request sent again (every message unchanged: a regenerated answer), or a higher X-Route-Floor (or
        X-Route-Hint: smart) than the task got. Only the session's hashes and counts are compared, never the text.
        ``spent``: the conversation's spend counters, for a team routing by expected cost (its tasks' costs)."""
        msgs = body.get("messages") or []
        retried = bool(session.prefix_hash) and len(msgs) == session.msg_count and not compacted
        before = parse_floor(session.floor or "")
        asked = parse_floor(headers.get("x-route-floor", ""))
        hint = (headers.get("x-route-hint") or "").lower()
        raised = None
        if asked and before and asked.level > before.level:
            raised = asked.level
        elif before and hint == "smart" and session.hint != "smart":
            # Only a hint the task didn't start with: a client that sends it on every request raised nothing (the task's
            # level already has it, or an explicit floor or a named model left it unused).
            raised = min(5, before.level + 1)
        if (retried or raised) and session.learn_row:
            self.spawn(self.store.mark_route_outcome(session.learn_row, retried=retried, floor_raised=raised))
        if not compacted and not retried:
            self.coding_outcome(session, body, boundary, prompt_tokens, spent, headers)

    def agent_tools(self, body: dict, fmt: str, team: TeamConfig) -> tuple[dict, dict[str, str]]:
        """The team's agent_tools policy on one request (agenttools.py): the body to send (in enforce mode, without what
        isn't allowed) and its ledger tag. What agents offer is kept for the console's inventory; a failure in any of it
        is logged and the request goes on as it came."""
        try:
            gateway = {s.name for s in self.cfg.mcp.servers if s.enabled and team.mcp.allows_server(s.name)}
            enforce = team.agent_tools.mode == "enforce"
            out, found = agenttools.apply(body, fmt, agenttools.Policy(team.agent_tools, gateway), enforce)
        except Exception as e:  # noqa: BLE001
            log.warning("agent tools policy failed: %s", e)
            return body, {}
        for kind, n in found.counts().items():
            self.metrics.inc("meritorder_agent_tools_removed_total", {"team": team.name, "kind": kind, "mode": team.agent_tools.mode}, n)
        self.note_agent_tools(team.name, found)
        if not found.removed:
            return out, {}
        return out, {"agent_tools": f"{'removed' if enforce else 'would_remove'}:{len(found.removed)}"}

    def note_agent_tools(self, team: str, found) -> None:
        """What agents offered (MCP servers, tools, skills), for the console's inventory: written at most every ten
        minutes per team and name, from each gateway."""
        now = time.time()
        fresh = []
        removed = set(found.removed)
        for item in sorted(found.seen):
            if len(item[1]) > agenttools.SEEN_NAME_MAX:
                continue  # no harness or provider has names this long: not the inventory's to keep
            key = (team, *item)
            if self._tools_noted.get(key, 0) > now - 600:
                continue
            self._tools_noted[key] = now
            fresh.append((f"{item[0]}:{item[1]}", {"at": now, "kind": item[0], "name": item[1], "left_out": item in removed}))
        if len(self._tools_noted) > 50_000:
            self._tools_noted.clear()
        if fresh:  # bounded per team, and entries not seen for a month go (agenttools.note_seen)
            self.spawn(agenttools.note_seen(self.state, team, fresh, now))

    def redact_secrets(self, body: dict, team: TeamConfig, refuse: bool = True) -> tuple[dict, dict[str, str]]:
        """The request with its secrets replaced by markers, and its ledger tag (``screen_redacted``: the kinds). With the
        team on ``block`` (and ``refuse``), a secret in the new messages refuses the request with a 400 that says what
        kind it was and where, never the secret. A failure in the scan sends the request as it was, and is logged."""
        t0 = time.perf_counter()
        try:
            out, found, new = redact.redact_body(body)
        except Exception as e:  # noqa: BLE001
            log.warning("secret scanning failed: %s", e)
            return body, {}
        self.metrics.observe("meritorder_secret_scan_seconds", {}, time.perf_counter() - t0)
        if refuse and team.screening.secrets == "block" and new:
            self.metrics.inc("meritorder_secrets_blocked_total", {"team": team.name})
            what = "; ".join(f"{', '.join(sorted(kinds))} in a {where.replace('_', ' ')}" for where, kinds in sorted(new.items()))
            raise GatewayError(400, f"this request carries a secret ({what}), and team '{team.name}' refuses requests that do. "
                                    "Take it out of the conversation (or rewind past it) and send it again.", "invalid_request_error")
        for kind, n in found.items():
            self.metrics.inc("meritorder_secrets_redacted_total", {"kind": kind, "team": team.name}, n)
        return out, ({"screen_redacted": "+".join(sorted(found))} if found else {})

    def untrusted_team(self, team: TeamConfig, session: Session, principal: Principal, requested: str) -> TeamConfig:
        """The team as routing sees it: once its session has read untrusted content, with only the models of
        screening.untrusted_models that it may use (decision 84), so `auto` and tiers pick among them, mid-task too (the
        session's model is kept only if it's one). A request for one named model, or a list none of the team's models
        is on, leaves the team as it is."""
        only = team.screening.untrusted_models
        if not only or not session.untrusted or principal.internal or self.cfg.model(requested) is not None:
            return team
        names = [m.name for m in self.cfg.models if m.kind == "chat" and team.allows_model(m.name) and allowed_by(m.name, only)]
        return team.model_copy(update={"allowed_models": names}) if names else team

    def screen(self, session: Session, body: dict, team: str, policy: dict[str, str] | None = None, audit: bool = True) -> dict[str, str]:
        """Request screening in shadow mode (screening.py): what's new since the session's last turn, as ledger tags and
        metrics. Never changes or refuses the request; a failure in it is logged and ignored. ``audit``: False sends no
        sample to the security audit, whose check is a model call (a load test's requests)."""
        t0 = time.perf_counter()
        try:
            msgs = body.get("messages") or []
            since = session.msg_count if session.msg_count <= len(msgs) else 0  # a rewritten history is read again
            results: list = []
            found, session.untrusted = screening.scan(body, since, session.untrusted, self.untrusted_tool_prefixes(), results)
        except Exception as e:  # noqa: BLE001
            log.warning("request screening failed: %s", e)
            return {}
        if results and audit:
            self.audit.sample(self.cfg.team(team), results, screening.tags(found, session.untrusted), policy)
        for kind, n in found.items():
            self.metrics.inc("meritorder_screening_findings_total", {"kind": kind, "team": team}, n)
        self.metrics.observe("meritorder_screening_seconds", {}, time.perf_counter() - t0)
        return screening.tags(found, session.untrusted)

    def coding_outcome(self, session: Session, body: dict, boundary: bool, prompt_tokens: int, spent: dict | None = None,
                       headers: dict | None = None) -> None:
        """What the task's tool results show (outcomes.py): read from what's new since its last turn, kept in the session's
        state, and written to the task's row when a test or build result (or a fix loop) changes it, and when the task
        ends: then with its turns and tokens, and whether the person's next prompt says the answer was wrong. For a team
        routing by expected cost, the task's end also records what it cost and its escalations (decision 62)."""
        t0 = time.perf_counter()
        if boundary:
            had = session.outcome is not None
            state = dict(session.outcome or outcomes.new_state())
            state["correction"] = outcomes.correction(body)
            session.outcome = state  # a message that carries on the task keeps it (Router.carries_on)
            if session.learn_row and (had or state["correction"]):
                summary = outcomes.summary(state)
                task = session.task or {}
                if spent is not None and task and not self.router.carries_on(session, body, headers or {}, prompt_tokens):
                    key = next((k for k in spent if k.startswith("task:")), None)
                    summary.update(ended=True, cost=round(max((spent.get(key) or 0.0) - float(task.get("spend0") or 0.0), 0.0), 6),
                                   escalations=int(task.get("escalations") or 0), escalation_reasons=list(task.get("reasons") or []),
                                   escalation_cost=float(task.get("charged") or 0.0))
                self.spawn(self.store.mark_coding(session.learn_row, summary))
        else:
            state, changed = outcomes.update(session.outcome, body, session.msg_count, prompt_tokens)
            session.outcome = state
            if changed and session.learn_row:
                self.spawn(self.store.mark_coding(session.learn_row, outcomes.summary(state)))
        self.metrics.observe("meritorder_outcome_seconds", {}, time.perf_counter() - t0)

    def route_features(self, ctx: Ctx, status: int) -> dict | None:
        """The learned router's row for this request: its features, the rules' level, the model that served it and that
        model's score, and what the learned router said (learned.py). No content: hashed buckets and named tags."""
        call = ctx.decision.learned
        if call is None or "eval" in ctx.tags or ctx.principal.tags.get("eval_run"):
            return None  # eval runs repeat the same prompts in new sessions: they'd look like people giving up
        if ctx.principal.internal or ctx.load_test:
            return None  # judged labels' replays and judging, and load tests: the learned router never trains on its own requests
        cap = self.cfg.routing.request_class_levels.get(next((t[6:] for t in call.features.tags if t.startswith("class:")), ""))
        if cap is not None and cap <= 1:
            return None  # Claude Code side requests capped at 1: whatever their level, they go to level-1 models
        task = call.features.task
        refused = [m.q(task) for name in ctx.refused_by if (m := self.cfg.model(name)) is not None]
        uid = ctx.principal.user_id
        return {"request_id": ctx.request_id, "ts": datetime.now(UTC), "team": ctx.principal.team, "user_id": uid,
                "session_id": ctx.session.id, "thread": hashlib.sha256(session_key(uid, ctx.session.state_id).encode()).hexdigest()[:16],
                "fv": call.fv, "task": task, "rules_level": call.features.rules,
                # HIPAA: no hashed buckets of the prompt's words, or of the working directory it names.
                "text_features": [] if ctx.no_content else call.features.text,
                "tags": call.features.tags, "auto": ctx.decision.auto, "served_model": ctx.cand.model.name,
                "served_score": ctx.cand.model.q(task) or None, "refused_scores": refused, "status": status,
                "learned": call.record() if call.outcome != "named" else None,
                "level": ctx.decision.floor.level if ctx.decision.auto and ctx.decision.floor else None,
                "arm": x.get("arm") if (x := ctx.decision.explore) else None, "arm_from": x.get("from") if x else None,
                "propensity": x.get("p") if x else None, "predicted": ctx.decision.predicted,
                "context": ctx.decision.context.record() if ctx.decision.context and not ctx.no_content else None,
                "triage_features": ctx.decision.context.triage if ctx.decision.context and not ctx.no_content else []}

    async def detect_refusal(self, resp: UpstreamResponse, fmt: str, stream: bool) -> tuple[bool, UpstreamResponse, Usage]:
        """Did the model decline (Claude `stop_reason: refusal`, OpenAI `content_filter`) before producing content?

        Streams are buffered only until the first content arrives; a refusal after content has started
        streams through unchanged.
        """
        if not stream:
            d = resp.body or {}
            if fmt == "anthropic":
                return d.get("stop_reason") == "refusal", resp, usage_from_anthropic(d.get("usage"))
            choice = (d.get("choices") or [{}])[0]
            return choice.get("finish_reason") == "content_filter", resp, usage_from_chat(d.get("usage"))
        assert resp.events is not None
        if not resp.content_started:
            # The stream is the client's already (it waited long enough for content, routing.stream_commit_seconds):
            # reading on for a refusal would keep it waiting.
            return False, resp, Usage()
        it = resp.events.__aiter__()
        buffered: list[SSEEvent] = []
        tracker = UsageTracker(fmt)
        was_refused = False
        broke: Exception | None = None
        try:
            while len(buffered) < 200:
                ev = await it.__anext__()
                buffered.append(ev)
                tracker.feed(ev)
                d = ev.json() or {}
                if fmt == "anthropic":
                    kind, delta = d.get("type"), d.get("delta") or {}
                    if kind == "content_block_delta" and (delta.get("text") or delta.get("partial_json")):
                        break
                    if kind == "message_delta" and delta.get("stop_reason") == "refusal":
                        was_refused = True
                        break
                    if kind == "message_stop":
                        break
                else:
                    choice = (d.get("choices") or [{}])[0] if d.get("choices") else {}
                    delta = choice.get("delta") or {}
                    if delta.get("content") or delta.get("tool_calls"):
                        break
                    if choice.get("finish_reason") == "content_filter":
                        was_refused = True
                        break
                    if ev.data.strip() == "[DONE]":
                        break
        except StopAsyncIteration:
            pass
        except Exception as e:  # noqa: BLE001 (the stream broke while we looked: it breaks where the client reads it)
            broke = e
        if was_refused:
            if fmt != "anthropic":
                # OpenAI-style streams send their usage in a chunk after the finish reason: the prompt was billed.
                try:
                    for _ in range(5):
                        ev = await it.__anext__()
                        tracker.feed(ev)
                        if ev.data.strip() == "[DONE]" or (ev.json() or {}).get("usage"):
                            break
                except Exception:  # noqa: BLE001 (the stream ended or broke: what was read is all there is)
                    pass
            await resp.aclose()
            return True, resp, tracker.usage

        async def replay():
            for ev in buffered:
                yield ev
            if broke is not None:
                raise broke  # stream_response tells the client, records the request and closes the stream
            async for ev in it:
                yield ev

        resp.events = replay()
        return False, resp, tracker.usage

    def narrow(self, decision: Decision, team: TeamConfig, session: Session, principal: Principal, pinned: str | None,
               replies: int = 1) -> dict[str, Any]:
        """Narrow a routing decision's candidates by what the router doesn't know, in place. Every decision of a request
        goes through here, the first and any made again, so a second decision can't reach a model the first couldn't:

        - a task moderation flagged (mode ``route``) goes only to ``moderation.safe_models``;
        - a session that has read untrusted content goes only to ``screening.untrusted_models``, when one can take it;
        - a pinned backend (X-MeritOrder-Backend) is the only one;
        - an ``auto`` request for several replies (``replies``: chat completions' ``n`` above 1) goes only to backends
          that write several: not Claude's API, Gemini's or the Responses API, which write one a request. When no other
          can take it the candidates stay, and the request is refused by name as one for a named model is.

        Returns what the caller reports: ``flagged`` (False when no safe model is left: the request is refused),
        ``untrusted`` ("routed" or "unavailable") and ``replies`` (False when only one-reply backends are left)."""
        out: dict[str, Any] = {}
        mod = team.moderation
        if mod.mode == "route" and session.flagged:
            decision.candidates = [c for c in decision.candidates if allowed_by(c.model.name, mod.safe_models)]
            out["flagged"] = bool(decision.candidates)
        if team.screening.untrusted_models and session.untrusted and not principal.internal:
            # After untrusted content, only the models that resist prompt injection best (decision 84).
            safer = [c for c in decision.candidates if allowed_by(c.model.name, team.screening.untrusted_models)]
            if safer:
                decision.candidates = safer
            out["untrusted"] = "routed" if safer else "unavailable"
        if pinned:
            decision.candidates = [c for c in decision.candidates if c.backend.name == pinned]
        if replies > 1 and decision.auto and decision.candidates:
            many = [c for c in decision.candidates if not one_reply(c.backend)]
            if many:
                decision.candidates = many
            out["replies"] = bool(many)
        return out

    def output_allowance(self, body: dict, cand: Candidate, prompt_tokens: int = 0, price: Price | None = None) -> tuple[int, str]:
        """The most output tokens this request may produce on this candidate (``prompt_tokens``: the prompt in its
        model's tokens), and what set it:

        - ``client``: the request's own max_tokens;
        - ``model-capped``: the request asked for more than the model can write, so the model's maximum;
        - ``model``: no max_tokens, so as much as the model can write (its max_output_tokens);
        - ``context``: no max_tokens, and the model's maximum doesn't fit in what's left of its context window;
        - ``cost limit``: no max_tokens, and the model's maximum would cost more than the per-request limit;
        - ``default``: no max_tokens and the model's maximum isn't known (default_max_tokens).

        (``provider credit``, set in the request loop: the provider's account can pay for no more than this.)

        ``price``: what the route costs (default its live price; a batch request's is its batch price).
        """
        asked = body.get("max_tokens") or body.get("max_completion_tokens")
        most = cand.model.max_output_tokens
        if asked:
            n = int(asked)
            return (most, "model-capped") if most and n > most else (n, "client")
        n, source = (most, "model") if most else (self.cfg.default_max_tokens, "default")
        if cand.model.context_window:
            # Providers refuse a prompt plus max_tokens over the context window. The prompt count is an estimate, so
            # allow for it running low: by a third until the model's replies have calibrated it, then by their spread.
            room = cand.model.context_window - int(prompt_tokens * (1 + self.tokens.margin(cand.model.name)))
            if room < n:
                n, source = max(room, 1), "context"
        max_usd = self.cfg.safeguards.max_request_usd
        batch = price is not None
        price = self.request_price(body, cand, price).at(prompt_tokens)
        if max_usd is not None and cand.backend.kind != "self_hosted" and price.output > 0:
            # What the prompt and the hosted tools can cost at most comes first (worst_case). The rest is shared by the
            # request's choices (``n``): each may write this much.
            before = self.worst_case(body, cand, prompt_tokens, 0, price, batch)
            room = int((max_usd - before) * 1e6 / price.output / choices(body, strict=False))
            if room < n:
                return max(room, 0), "cost limit"
        return n, source

    def request_price(self, body: dict, cand: Candidate, price: Price | None = None, box: float | None = None) -> Price:
        """What this request pays on this candidate's route: the route's price (``price``: its batch price, for a batch
        request), times what the request's price-raising options multiply it by (price_factor). A reply counts its
        code-interpreter containers under ``code_interpreter`` whatever their size: here that name takes the price of
        the size the request asked for (container_price; for a container it names by id, the dearest), or ``box``,
        what the reply's containers cost each, at their own sizes (container_box)."""
        price = (price or cand.route.cost_price()).times(price_factor(body, cand) or 1.0)
        registry = body.get(TOOLS_KEY)
        if box is None and registry and price.hosted_tool_per_1k:
            box = container_price(registry, price.hosted_tool_per_1k)
        if box is not None and price.hosted_tool_per_1k:
            price = price.model_copy(update={"hosted_tool_per_1k": {**price.hosted_tool_per_1k, CONTAINER_TOOL: box}})
        return price

    def hour_marked(self, body: dict, cand: Candidate, batch: bool = False) -> bool:
        """Whether this request's prompt can be billed as a 1-hour cache write on this candidate: the client marked part of
        it for an hour, or the gateway will (a backend set to an hour, on a request with no markers of its own; not in a
        batch, where it adds none)."""
        backend = cand.backend
        if backend.format != "anthropic" and not needs_cache_marker(backend.cfg, cand.route.model):
            return False  # the markers aren't sent there
        last = self.__dict__.get("_marks")
        if last is None or last[0] is not body:  # read once per request body, not once per candidate
            last = self._marks = (body, HOUR in marker_ttls(body), has_cache_control(body))
        return last[1] or (not batch and not last[2] and backend.cfg.cache_ttl_seconds >= HOUR)

    def worst_case(self, body: dict, cand: Candidate, prompt_tokens: int, output_tokens: int, price: Price | None = None,
                   batch: bool = False) -> float:
        """The most this request can be charged on this candidate with this much output, for the per-request limit.
        The prompt counts at the highest price a prompt token can have: a cold prompt is written to the cache, at the
        cache-write price, or the 1-hour one when an hour marker is or will be sent (hour_marked). Hosted tools a
        Responses backend is sent count at their cap of calls (HOSTED_CALLS_CAP, or the request's own max_tool_calls
        when that's lower), each at the dearest tool's price, and each code interpreter as one container of the size
        asked for, or, in auto mode, of the dearest container an earlier call in the conversation ran in, which it may
        reuse: at its size where the gateway knows it, else the dearest size (hosted_worst_case, context_price).
        ``price``: the request's price at this prompt length, when the caller has it."""
        if price is None:
            price = self.request_price(body, cand).at(prompt_tokens)
        cost = (prompt_tokens * prompt_ceiling(price, self.hour_marked(body, cand, batch)) + output_tokens * price.output) / 1e6
        if cand.backend.format == "openai" and cand.backend.cfg.api == "responses":
            registry = body.get(TOOLS_KEY)
            if charged_hosted(registry, price.hosted_tool_per_1k):
                name = cand.backend.name
                reused = context_price(registry, cand.route.cost_price().hosted_tool_per_1k, lambda c: self.containers.known(name, c))
                cost += hosted_worst_case(registry, price.hosted_tool_per_1k, calls_cap(registry, True) or 0, reused)
        return cost

    def build_upstream(self, body: dict, client_fmt: str, cand: Candidate, sid: str, decision: Decision | None = None,
                       session: Session | None = None, prompt_tokens: int = 0, batch: bool = False, stored=None) -> tuple[dict, bool]:
        """The request as this candidate's backend takes it. ``batch``: one request of a batch, sent through the provider's
        batch API: no cache markers added (there's no next turn to read them), and the cost limit counts its batch price.
        ``stored``: a stored-mode turn (stored.service.StoredTurn), which a backend with ``responses_store`` stores too, and
        gets as the continuation of the response it stored for the turn before, when that was on the same model there."""
        backend = cand.backend
        model = (cand.route.batch_model or cand.route.model) if batch else cand.route.model
        try:
            if client_fmt == backend.format:
                up = dict(body)
            elif backend.format == "anthropic":
                up = openai_to_anthropic_request(body, self.cfg.default_max_tokens, model)
            else:
                # Claude through OpenRouter reads the client's own cache markers where they were put (decision 04's rule:
                # the client's caching is left to the client); elsewhere they'd be unknown fields.
                up = anthropic_to_openai_request(body, backend.cfg.max_tokens_field, needs_cache_marker(backend.cfg, model))
            check_file_ids(up, backend.format, backend.cfg.api)
            if client_fmt == "openai":
                check_choices(body, backend.cfg.api)
        except TranslationError as e:
            raise GatewayError(400, f"{backend.name}/{model}: {e}") from e
        except (AttributeError, TypeError, KeyError, ValueError) as e:
            # A field of a shape the door's check (formats/shapes.py) doesn't know and a converter couldn't read: the
            # client's mistake, said as one, with the log line that finds it.
            log.warning("a request couldn't be translated for %s/%s", backend.name, model, exc_info=True)
            raise GatewayError(400, f"the request couldn't be read: a field isn't the shape its API gives it ({type(e).__name__}: {e})",
                               "invalid_request_error") from e
        up["model"] = model
        if backend.format == "anthropic":
            up = modern_output_format(up)  # the deprecated output_format, where every Claude platform takes it
        if structured_asked(up) and is_openrouter(backend.cfg):
            # OpenRouter's list says some provider of the model gives structured output, not that each does: only those
            # that take every parameter sent may answer, or one could ignore the schema. A client's own choice stands.
            prefs = up.get("provider") if isinstance(up.get("provider"), dict) else {}
            up["provider"] = {"require_parameters": True, **prefs}
        # With require_parameters, every parameter sent narrows the providers, so the gateway adds none of its own that
        # it can leave out (a reasoning effort it chose or carried over): only the client's own may rule a provider out.
        # max_tokens isn't one: OpenRouter doesn't count it there.
        required = isinstance(up.get("provider"), dict) and up["provider"].get("require_parameters") is True
        dropped = fit_upstream(up, body, backend.format, backend.cfg.api, backend.cfg.base_url,  # a Responses turn's tools
                               cand.route.cost_price().hosted_tool_per_1k)
        if client_fmt == "anthropic" and backend.format != "anthropic":
            dropped += [(name, "an Anthropic server tool") for name in server_tools(body)]
        if dropped:
            log.info("%s/%s goes without %s", backend.name, cand.route.model, "; ".join(f"{n} ({why})" for n, why in dropped))
        limit, source = self.output_allowance(body, cand, prompt_tokens, cand.route.batch_price(backend.cfg) if batch else None)
        if backend.format == "anthropic" or source in ("model-capped", "context", "cost limit") or (source == "model" and backend.kind == "api"):
            # Anthropic requires a limit. Elsewhere one is sent only to change what the client asked for: the model's
            # maximum instead of more than it allows or when unset (some providers default lower, e.g. 4,096), or
            # what fits in the context window or under the per-request cost limit. A self-hosted server already
            # defaults to the rest of the context window.
            up.pop("max_completion_tokens", None)
            up["max_tokens"] = limit
        # A 1-hour cache only once a session has come back, and where the router found it the cheaper lifetime (decision 120).
        later_turn = session is not None and session.turns > 0 and bool(cand.cache_hour)
        if batch:
            proxy_cache = False
        elif backend.format == "anthropic":
            proxy_cache = shape_anthropic(up, backend.cfg, later_turn)
        else:
            proxy_cache = shape_openai(up, backend.cfg, sid, later_turn) and not has_cache_control(body)
        if cand.upgraded and backend.kind == "self_hosted":
            up["priority"] = 10  # vLLM priority scheduling: paid traffic goes first
        effort = self.choose_effort(body, client_fmt, cand, decision, session) if decision and session and not required else None
        if not effort and not required and client_fmt == "anthropic" and backend.format != "anthropic":
            # The client's own effort (Claude Code sends one) has no field in Chat Completions: carry it over, at the
            # nearest level this model accepts. Unknown levels aren't sent: some models reject the field.
            effort = fit_effort((body.get("output_config") or {}).get("effort"), cand.model.effort_levels)
        style = effort_format(backend.cfg)
        if effort and style == "anthropic":
            up["output_config"] = {**(up.get("output_config") or {}), "effort": effort}
        elif effort and style == "openai":
            up["reasoning_effort"] = effort
        elif effort and style == "openrouter":
            up.pop("reasoning_effort", None)
            up["reasoning"] = {**(up.get("reasoning") or {}), "effort": effort}
        if backend.format == "anthropic":
            # Older clients' thinking settings (a budget, or thinking off) that this Claude model refuses (formats/thinking.py).
            if (why := fit_thinking(up, model, cand.model.effort_levels)) is not None:
                log.debug("%s/%s: %s", backend.name, model, why)
        if stored is not None and stored.store and backend.cfg.responses_store and backend.cfg.api == "responses" and backend.format == client_fmt:
            prev = stored.provider_previous
            same = prev is not None and prev["backend"] == backend.name and prev["model"] == cand.route.model and stored.held
            up[PROVIDER_CHAIN] = {"previous_response_id": prev["id"] if same else None, "held": stored.held if same else 0}
        return up, proxy_cache

    def choose_effort(self, body: dict, client_fmt: str, cand: Candidate, decision: Decision, session: Session) -> str | None:
        """Lower reasoning effort for simple `auto` tasks; never overrides the client; stable per session."""
        if not decision.auto or not cand.model.effort_levels or effort_format(cand.backend.cfg) == "none":
            return None
        if client_fmt == "anthropic":
            client_set = (body.get("output_config") or {}).get("effort")
        else:
            client_set = body.get("reasoning_effort") or (body.get("reasoning") or {}).get("effort")
        if client_set:
            return None
        if session.effort and session.model == cand.model.name:
            return session.effort if session.effort in cand.model.effort_levels else None
        level = decision.floor.level if decision.floor else None
        effort = self.cfg.routing.effort_by_floor.get(level) if level else None
        return effort if effort in cand.model.effort_levels else None

    def response_headers(self, ctx: Ctx, costs: Costs | None) -> dict[str, str]:
        h = {
            "x-meritorder-model": ctx.cand.model.name,
            "x-meritorder-backend": ctx.cand.backend.name,
            "x-meritorder-session": ctx.session.id,
            "x-meritorder-request-id": str(ctx.request_id),
        }
        if ctx.decision.floor:
            h["x-meritorder-floor"] = str(ctx.decision.floor)
        if ctx.refused_by:
            h["x-meritorder-refused-by"] = ",".join(ctx.refused_by)
        if ctx.failed_over:
            h["x-meritorder-failed-over"] = ", ".join(ctx.failed_over)
        if ctx.decision.substituted_for:
            h["x-meritorder-substituted-for"] = ctx.decision.substituted_for
        elif not ctx.decision.auto and ctx.decision.requested and other_version(ctx.cand.model, ctx.decision.requested):
            h["x-meritorder-upgraded-from"] = ctx.decision.requested  # routing.upgrade_versions: the current version answered
        if ctx.cand.queued:
            h["x-meritorder-queued"] = "1"
        cfg = ctx.cand.backend.cfg
        dropped = dropped_tools(ctx.body, ctx.cand.backend.format, cfg.api, cfg.base_url, ctx.cand.route.cost_price().hosted_tool_per_1k)
        if ctx.client_fmt == "anthropic" and ctx.cand.backend.format != "anthropic":
            dropped += [(name, "") for name in server_tools(ctx.body)]
        if dropped:
            h["x-meritorder-dropped-tools"] = ", ".join(dict.fromkeys(name for name, _ in dropped))
        if ctx.output_limit:
            h["x-meritorder-max-tokens"] = str(ctx.output_limit[0])
            h["x-meritorder-max-tokens-source"] = ctx.output_limit[1]
        if ctx.load_test:
            # What the load generator measures the gateway by: its own time before the (fake) provider was called, and
            # which replica answered, to see how the load balancer spread the load.
            h["x-meritorder-gateway-ms"] = str(round((ctx.sent_at - ctx.t0) * 1000, 2)) if ctx.sent_at else "0"
            h["x-meritorder-replica"] = REPLICA
        if costs is not None:
            h["x-meritorder-cost-usd"] = f"{costs.actual:.6f}"
            h["x-meritorder-baseline-usd"] = f"{costs.baseline:.6f}"
            h["x-meritorder-savings-usd"] = f"{costs.savings_total:.6f}"
        return h

    def responses_extra(self, ctx: Ctx) -> tuple[str | None, dict]:
        """A /v1/responses reply's id (a stored turn's own) and what its object carries from the request."""
        if ctx.stored is not None:
            return ctx.stored.rid, ctx.stored.extra
        return None, {**(ctx.echo or {}), "store": False}

    def response_guard(self, ctx: Ctx) -> Guard | None:
        """The answer's guard (response_guard.py), for a team that screens or blocks tool calls; None otherwise."""
        s = ctx.team.screening
        if s.tool_calls == "off" and s.mode == "off":
            return None
        return Guard(ctx.cand.backend.format, s.tool_calls, bool(ctx.session.untrusted))

    def guarded(self, guard: Guard | None, ctx: Ctx) -> None:
        """What the answer's guard found, onto the request's tags and the metrics, before its row is written."""
        if guard is None:
            return
        found = guard.tags()
        ctx.tags.update(found)
        for kind in guard.blocked:
            self.metrics.inc("meritorder_tool_calls_blocked_total", {"kind": kind, "team": ctx.team.name})
        for kind, n in guard.secrets.items():
            self.metrics.inc("meritorder_screening_findings_total", {"kind": f"secret_in_response:{kind}", "team": ctx.team.name}, n)

    async def json_response(self, resp: UpstreamResponse, ctx: Ctx) -> Response:
        data = resp.body or {}
        backend_fmt = ctx.cand.backend.format
        guard = self.response_guard(ctx)
        if guard is not None:
            data = guard.answer(data)
            self.guarded(guard, ctx)
        usage = usage_from_anthropic(data.get("usage")) if backend_fmt == "anthropic" else usage_from_chat(data.get("usage"))
        estimated = False
        if not usage.prompt_tokens:
            # A finished reply that says nothing of what it used (a provider that sends no usage object) is billed all the
            # same: it's counted as a broken-off stream is, not recorded as free.
            usage, estimated = self.estimated_usage(ctx, usage, reply_text(data, backend_fmt), bool(usage.output_tokens))
        if ctx.client_fmt == backend_fmt:
            out = data
        elif ctx.client_fmt == "openai":
            out = anthropic_to_openai_response(data, ctx.label)
        else:
            out = openai_to_anthropic_response(data, ctx.label)
        if ctx.wire == "responses":
            rid, extra = self.responses_extra(ctx)
            out = chat_to_responses(out, ctx.label, rid, extra, ctx.body.get(TOOLS_KEY))
            if ctx.stored is not None and not await self.stored.save(ctx.stored, out, ctx, resp.provider_response_id):
                out["store"] = False  # couldn't be kept: the client mustn't count on chaining from it
        if ctx.sample is not None:
            ctx.sample.answer = reply_text(data, backend_fmt)  # in memory, for the judge (judged.py)
        if backend_fmt == "openai" and not ctx.load_test:
            self.note_reply(ctx, ((data.get("choices") or [{}])[0].get("message") or {}).get(HOSTED_ITEMS_KEY))
        # The reply isn't held for a container's size still being found out: its cost header says what's known now (a
        # container whose size isn't, at the dearest size, or the size asked for when the reply made it), and its
        # ledger row and cache entry wait for the lookup on their own, as a stream's row does.
        costs = self.costs(ctx, usage, 200)
        # Kept only as the model finished it, and as it wrote it: not a reply cut off (max_tokens, a content filter), nor
        # one the guard changed (a blocked tool call, for a session that had read untrusted content).
        keep = ctx.cache_key and cacheable(ctx.client_fmt, out) and not (guard is not None and guard.blocked)
        if self.looking_up(ctx):
            self.spawn(self.settled_reply(ctx, usage, estimated, out if keep else None))
        else:
            self.spawn(self.persist(ctx, usage, costs, 200, None, None, estimated=estimated))
            if keep:
                self.spawn(self.cache_reply(ctx, out, costs))
        return JSONResponse(out, headers=self.response_headers(ctx, costs))

    async def cache_reply(self, ctx: Ctx, out: dict, costs: Costs) -> None:
        ttl = ctx.team.response_cache.ttl_seconds
        await self.state.set_json(ctx.cache_key, {"response": out, "cost": costs.actual, "model": ctx.cand.model.name}, ttl)

    async def settled_reply(self, ctx: Ctx, usage: Usage, estimated: bool, out: dict | None) -> None:
        """A non-streamed reply's row (and cache entry), once its containers' sizes are known (settled_persist)."""
        await self.settle_containers(ctx)
        costs = self.costs(ctx, usage, 200)
        if out is not None:
            self.spawn(self.cache_reply(ctx, out, costs))
        await self.persist(ctx, usage, costs, 200, None, None, estimated=estimated)

    def cached_response(self, hit: dict, principal: Principal, decision: Decision, client_fmt: str, session: Session,
                        stream: bool, tags: dict, t0: float, include_usage: bool = False) -> Response:
        """Serve an exact-match cache hit: no backend call, cost 0, savings = what it cost the first time. Eval traffic and
        judged labels' replays get no savings from it, as from routing and caching (``costs``)."""
        rid = uuid.uuid4()
        saved = 0.0 if "eval" in tags or JUDGED_TAG in tags else float(hit.get("cost") or 0)
        row = {f: 0 for f in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "actual_cost",
                              "served_api_cost", "list_cost", *SAVINGS_FIELDS)}
        row.update(id=rid, ts=datetime.now(UTC), user_id=principal.user_id, team=principal.team, key_id=principal.key_id,
                   session_id=session.id, tags=tags, client_format=client_fmt, requested_model=decision.requested,
                   floor=str(decision.floor) if decision.floor else None, route_reason=route_reason(decision),
                   served_model=hit.get("model"), upstream_model=None,
                   backend="response-cache", backend_kind="cache", status=200, error=None, stream=stream, upgraded=False,
                   proxy_cache=False, latency_ms=int((time.monotonic() - t0) * 1000), ttft_ms=None,
                   baseline_cost=saved, savings_response_cache=saved)
        self.observe(row)
        self.spawn(self.ledger_queue.write(row))
        headers = {"x-meritorder-backend": "response-cache", "x-meritorder-model": str(hit.get("model")),
                   "x-meritorder-request-id": str(rid), "x-meritorder-cost-usd": "0.000000",
                   "x-meritorder-savings-usd": f"{saved:.6f}"}
        if not stream:
            return JSONResponse(hit["response"], headers=headers)

        async def gen():
            for ev in replay_stream(client_fmt, hit["response"], include_usage):
                yield ev.encode()

        return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)

    def stream_response(self, resp: UpstreamResponse, ctx: Ctx) -> Response:
        backend_fmt = ctx.cand.backend.format
        tracker = UsageTracker(backend_fmt)
        if ctx.client_fmt == backend_fmt:
            converter = None
        elif ctx.client_fmt == "openai":
            converter = AnthropicToOpenAIStream(ctx.label, ctx.include_usage)
        else:
            converter = OpenAIToAnthropicStream(ctx.label)
        to_responses = (ChatToResponsesStream(ctx.label, *self.responses_extra(ctx), tools=ctx.body.get(TOOLS_KEY))
                        if ctx.wire == "responses" else None)

        def emit(events: list[SSEEvent], status: int = 200, error: str | None = None) -> list[SSEEvent]:
            if to_responses is None:
                return events
            out = []
            for e in events:
                if status >= 400 and e.data.strip() == "[DONE]":
                    # The provider reported an error in the stream: the response ends failed, not completed.
                    out += to_responses.fail_events(error or "upstream error")
                else:
                    out += to_responses.feed(e)
            return out

        kept: list[bool] = []

        async def keep() -> None:
            """A stored turn is kept before the client sees it end (it may send the next turn at once), once."""
            if ctx.stored is not None and to_responses is not None and to_responses.final is not None and not kept:
                kept.append(True)
                await self.stored.save(ctx.stored, to_responses.final, ctx, resp.provider_response_id)

        sample = ctx.sample
        if sample is not None:
            sample.events = []  # a sampled answer's events, assembled when it ends (judged.py); memory only
        guard = self.response_guard(ctx)

        state = {"status": 200, "error": None}

        async def relay(ev: SSEEvent) -> list[SSEEvent]:
            """One backend event as the client gets it: translated, and as the Responses API when that's the wire."""
            if converter is None:
                if ctx.client_fmt == "openai" and not ctx.include_usage and _usage_only(ev):
                    return []
                out: list[SSEEvent] = [ev]
            else:
                out = converter.feed(ev)
            out = emit(out, state["status"], state["error"])
            await keep()  # when that was the end of the response
            return out

        assert resp.events is not None
        src = Reader(resp.events)
        keepalive = self.cfg.routing.stream_keepalive_seconds or None
        counted: list[bool] = []

        def failed_in_stream(e: BackendError) -> None:
            """A failure after the client got the stream: nothing can go elsewhere now, and the backend's breaker
            hears of it as of one before (the same statuses as in the fallback loop). Once per stream: an error event
            and then the connection breaking is one failed request."""
            if counted or ctx.load_test:
                return
            counted.append(True)
            if e.retryable or e.status in NEXT_BACKEND_ON:
                self.backend_failed(ctx.cand.backend, ctx.cand.route.model, e, ctx.cand.model, ctx.principal.user_id)

        async def gen():
            ttft: int | None = None
            status, error = 200, None
            begun = resp.content_started  # the reply's content has started: the time to the first token is counted from it
            sent = False
            # Keepalives are timed from the last bytes the client got, not the backend's last event: events the client's
            # API has nothing for (reasoning on the Responses API) or that are held back (a tool call the response guard
            # is reading) leave the client with silence all the same.
            last = time.monotonic()

            def quiet() -> bytes | None:
                """A keepalive, when the client has had nothing for routing.stream_keepalive_seconds."""
                nonlocal last
                if keepalive is None or time.monotonic() - last < keepalive:
                    return None
                last = time.monotonic()
                return ANTHROPIC_PING if sent and ctx.client_fmt == "anthropic" and not ctx.wire else KEEPALIVE

            try:
                if not begun and keepalive is not None:
                    # Committed to before any content (routing.stream_commit_seconds): bytes now, so the client and
                    # whatever is between it and the gateway see a live connection while the model reasons. Not when
                    # keepalives are turned off (routing.stream_keepalive_seconds: null).
                    yield KEEPALIVE
                    last = time.monotonic()
                while True:
                    try:
                        ev = await src.next(max(0.001, last + keepalive - time.monotonic()) if keepalive else None)
                    except StopAsyncIteration:
                        break
                    if ev is None:  # the client has had nothing for a while: say the stream is alive
                        if (ping := quiet()) is not None:
                            yield ping
                        continue
                    first = not begun and _started(ev, backend_fmt)
                    begun = begun or first
                    tracker.feed(ev)
                    if status < 400 and '"error"' in ev.data and (found := error_in(ev.json(), backend_fmt)):
                        # The provider failed after the stream started: the client gets its error as it came, the
                        # ledger records a failure, not a 200, and the backend is counted as failing as it would have
                        # been had the error come before the client got the stream.
                        status, error = found[0], f"{ctx.cand.backend.name}: {found[1]}"
                        state.update(status=status, error=error)
                        failed_in_stream(BackendError(status, error, retryable=status >= 500 or status in (408, 429), said=found[1]))
                    if sample is not None and sample.events is not None and (d := ev.json()) is not None:
                        sample.events.append(d)
                    # The guard may hold a tool call until it's complete, and replace it (response_guard.py).
                    for g in (guard.feed(ev) if guard is not None else [ev]):
                        for o in await relay(g):
                            if ttft is None and begun:
                                ttft = int((time.monotonic() - ctx.t0) * 1000)
                            sent = True
                            yield o.encode()
                            last = time.monotonic()
                    if (ping := quiet()) is not None:  # events came, and none of them reached the client
                        yield ping
                for g in (guard.finish() if guard is not None else []):
                    for o in await relay(g):
                        yield o.encode()
                if status < 400 and not tracker.ended:
                    # The stream stopped without the event that ends a reply (a finish or stop reason, [DONE]): the
                    # provider or the connection cut it off. The client is told, and the ledger records a failure.
                    raise CutOff("the stream ended before the reply was finished")
                if status < 400 and not ctx.load_test:
                    # The reply ended as one does: only now has the backend worked (its breaker's count starts again).
                    self.backend_worked(ctx.cand.backend, ctx.cand.route.model)
                # After an error in the stream there is no normal finish: each API's stream ends with its error.
                tail = converter.finish_events() if converter is not None and status < 400 else []
                if to_responses is not None:
                    tail = emit(tail, status, error)
                    tail += to_responses.fail_events(error or "upstream error") if status >= 400 else to_responses.finish_events()
                    await keep()
                for o in tail:
                    yield o.encode()
            except (asyncio.CancelledError, GeneratorExit) as e:
                # The client went away (HTTP) or stopped reading (WebSocket); or the gateway is stopping, and the server
                # cut the streams still open when its time was over (guards.Stopping sees that first and says so).
                status, error = 499, ("stopped by an admin" if (c := trail.current()) is not None and c.cut else
                                      "gateway stopping" if self.stopping or server_cut(e) else "client disconnected")
                raise
            except Exception as e:  # upstream broke mid-stream
                if status >= 400:
                    # The provider's error was in the stream already, and the client has it: the connection breaking
                    # after it is the same failure, not a second one to count or to tell the client of.
                    log.warning("stream from %s ended after its error: %s: %s", ctx.cand.backend.name, type(e).__name__, e)
                    if to_responses is not None:
                        tail = to_responses.fail_events(error or "upstream error")
                        await keep()
                        for o in tail:
                            yield o.encode()
                    return
                if isinstance(e, BackendError):  # a stream committed to before it sent anything, which then never did
                    status, error = e.status, e.message
                    failed_in_stream(e)
                elif isinstance(e, CutOff):
                    status, error = 502, f"{ctx.cand.backend.name}: {e}"
                    failed_in_stream(BackendError(status, error, retryable=True))
                else:
                    status, error = 502, f"{type(e).__name__}: {e}"
                    if isinstance(e, httpx.HTTPError):  # the connection broke; anything else may be the gateway's own
                        failed_in_stream(BackendError(status, f"{ctx.cand.backend.name}: {error}", retryable=True))
                log.warning("stream from %s failed: %s", ctx.cand.backend.name, error)
                if to_responses is not None:  # the Responses API's own way of saying so, kept as failed when stored
                    tail = to_responses.fail_events(f"upstream stream failed: {error}")
                    await keep()
                    for o in tail:
                        yield o.encode()
                else:
                    body = error_body(ctx.client_fmt, 502, f"upstream stream failed: {error}", "api_error")
                    yield event(body, "error" if ctx.client_fmt == "anthropic" else None).encode()
            finally:
                self._ending = self.__dict__.get("_ending", 0) + 1  # until its ledger write has started (drain waits)
                try:
                    try:
                        await resp.aclose()
                    finally:  # a client that went away cancels every wait here: the read under way is given up all the same
                        await src.stop()
                except Exception as e:  # noqa: BLE001 (closing a broken upstream mustn't lose the request's ledger row)
                    log.warning("closing the stream from %s failed: %s", ctx.cand.backend.name, e)
                finally:  # runs on a cancellation during the close too
                    self._ending -= 1
                    if sample is not None and sample.events is not None:
                        events, sample.events = sample.events, None
                        if status == 200:
                            whole = anthropic_message(events) if backend_fmt == "anthropic" else openai_completion(events)
                            sample.answer = reply_text(whole, backend_fmt)
                    self.guarded(guard, ctx)
                    usage, estimated = self.broken_off_usage(ctx, tracker, status)
                    if self.looking_up(ctx):
                        # Not awaited here (this may be a cancellation): the row waits for the containers' sizes on its own.
                        self.spawn(self.settled_persist(ctx, usage, status, error, ttft, estimated))
                    else:
                        costs = self.costs(ctx, usage, status)
                        self.spawn(self.persist(ctx, usage, costs, status, error, ttft, estimated=estimated))

        headers = {**self.response_headers(ctx, None), "cache-control": "no-cache", "x-accel-buffering": "no"}
        return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)

    # ------------------------------------------------------------------ accounting

    def broken_off_usage(self, ctx: Ctx, tracker: UsageTracker, status: int) -> tuple[Usage, bool]:
        """What a stream used where the provider didn't say, and whether that's an estimate. The provider bills the whole
        prompt and what it wrote before it noticed, but OpenAI-style backends report usage only in the last chunk (and
        Claude's message_start says 1 output token), so a client that went away (499), a stream that broke or was cut off
        (502), or a provider's error in the stream after it had written something (its 500, 429 or 529) would be recorded
        as nearly free. So would a stream that finished without ever reporting usage (a provider that ignores
        ``stream_options.include_usage``). Where the provider didn't say, the prompt is the request's calibrated
        estimate, all of it as uncached input (what the cache held isn't known), and the output is what streamed,
        counted. The estimate stands in for a count the provider didn't send, never on top of one it did: Claude's prompt
        count from message_start stands, and only its output (the 1 token of that first event) is replaced.
        The same for calls the provider ran and bills on top of tokens (a Responses backend's code_interpreter_call,
        web_search_call..., Claude's web searches): they're counted in the usage that ends the stream, so where it
        didn't come, those that streamed are charged, each code interpreter's container at its own size (note_reply)."""
        usage = tracker.usage
        self.note_reply(ctx, tracker.hosted_items)
        if status < 400 and usage.prompt_tokens and (tracker.output_reported or not tracker.streamed):
            return usage, False  # a finished reply with the provider's own counts
        ran = tracker.hosted_items or tracker.server_searches
        if 400 <= status and status not in (499, 502) and not tracker.streamed and not ran:
            # The provider's own error before it wrote or ran anything: nothing is known to be billed.
            return usage, False
        usage, estimated = self.estimated_usage(ctx, usage, tracker.streamed, tracker.output_reported)
        if not usage.hosted_calls and (calls := hosted_calls(tracker.hosted_items)):
            usage.hosted_calls, estimated = calls, True
        if tracker.server_searches > usage.web_search_requests:
            usage.web_search_requests, estimated = tracker.server_searches, True
        return usage, estimated

    def estimated_usage(self, ctx: Ctx, usage: Usage, written: str, output_reported: bool) -> tuple[Usage, bool]:
        """``usage`` with what the provider left out filled in by estimate (see broken_off_usage), and whether anything was.
        ``written``: what the model wrote, as far as it's known."""
        usage, estimated = replace(usage), False
        name = ctx.cand.model.name
        if not usage.prompt_tokens:
            usage.input_tokens = self.tokens.count(name, ctx.sent_estimate)
            estimated = True
        out = round(text_tokens(written) * self.tokens.ratio(name)) if written and not output_reported else 0
        if out > usage.output_tokens:
            usage.output_tokens = out
            estimated = True
        return usage, estimated

    def api_price(self, model: ModelConfig) -> Price:
        """What this model costs per token through an API (used for counterfactuals)."""
        return api_price(self.cfg, model)

    def look_up_containers(self, ctx: Ctx, upstream_body: dict) -> None:
        """Start finding out the size of each container the request's code interpreters name by id (containers.py),
        beside the model call: the reply's containers are charged by it. The per-request limit doesn't wait for it: it
        has already counted such a container at the dearest size (hosted_worst_case)."""
        backend = ctx.cand.backend
        if not self.sizes_containers(backend):
            return
        ids = named_containers(upstream_body.get(TOOLS_KEY))
        if ids:
            task = asyncio.ensure_future(self.containers.sizes(backend, ids))
            task.ids = ids  # type: ignore[attr-defined]
            ctx.containers.append(task)

    @staticmethod
    def sizes_containers(backend) -> bool:
        """Whether this backend runs OpenAI's code interpreter and can say how big a container is."""
        return backend.format == "openai" and backend.cfg.api == "responses" and hasattr(backend, "retrieve_container")

    def note_reply(self, ctx: Ctx, items: list | None) -> None:
        """The containers the reply's code_interpreter_call items ran in: each is charged at its own size (auto mode may
        have reused a bigger one an earlier turn made). Those whose size isn't known yet are looked up now, after the
        reply: its ledger row waits for them, the reply doesn't."""
        ids = reply_containers(items)
        if not ids or ids == ctx.ran_in:
            return
        ctx.ran_in = ids
        backend = ctx.cand.backend
        if not self.sizes_containers(backend):
            return
        asked = {c for task in ctx.containers for c in getattr(task, "ids", ())}  # once per request, found out or not
        missing = [c for c in ids if valid_id(c) and c not in asked and self.containers.known(backend.name, c) is None]
        if missing:
            task = asyncio.ensure_future(self.containers.sizes(backend, missing))
            task.ids = missing  # type: ignore[attr-defined]
            ctx.containers.append(task)

    def looking_up(self, ctx: Ctx) -> bool:
        """Whether a container's size is still being found out for this request."""
        return any(not task.done() for task in ctx.containers)

    async def settle_containers(self, ctx: Ctx) -> None:
        """Wait for the container sizes being found out (each lookup stops itself after LOOKUP_SECONDS)."""
        pending = [task for task in ctx.containers if not task.done()]
        if pending:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(asyncio.gather(*pending, return_exceptions=True)), LOOKUP_SECONDS + 1)

    async def settled_persist(self, ctx: Ctx, usage: Usage, status: int, error: str | None, ttft: int | None,
                              estimated: bool, extra_attempt: bool = False) -> None:
        """The row, once the sizes of the containers the request named or the reply ran in are known (or couldn't be
        found out). Spawned, never awaited by a reply: a lookup doesn't hold up the client or a fallback.
        ``extra_attempt``: an attempt the client got no answer from (a refusal, a reply cut off and sent elsewhere)."""
        await self.settle_containers(ctx)
        costs = self.costs(ctx, usage, status)
        await self.persist(ctx, usage, costs.extra_attempt() if extra_attempt else costs, status, error, ttft,
                           estimated=estimated, attempt=extra_attempt)

    def container_sizes(self, ctx: Ctx) -> dict:
        """The sizes known for the containers the request names by id and the reply ran in: {id: "4g" or None}, as the
        lookups found them, or as found before (the remembered sizes). Missing while still looking."""
        out: dict = {}
        for task in ctx.containers:
            if task.done() and not task.cancelled() and task.exception() is None:
                out.update(task.result())
        backend = ctx.cand.backend.name
        for c in ctx.ran_in:
            if not out.get(c) and (size := self.containers.known(backend, c)):
                out[c] = size
        return out

    def container_box(self, ctx: Ctx, usage: Usage, priced: dict | None) -> tuple[float | None, bool]:
        """What one of the reply's containers costs on average, per 1,000 (each at its own size), and whether one was
        charged at a size the gateway couldn't find out (reply_container_price)."""
        return reply_container_price(ctx.body.get(TOOLS_KEY), priced, self.container_sizes(ctx), ctx.ran_in,
                                     usage.hosted_calls.get(CONTAINER_TOOL, 0))

    def costs(self, ctx: Ctx, usage: Usage, status: int) -> Costs:
        if usage.total_tokens == 0 or ctx.load_test:  # a load test's fake provider costs nothing, and saves nothing
            return Costs(0, 0, 0, 0, 0, 0, 0)
            return Costs(0, 0, 0, 0, 0, 0, 0)
        backend = ctx.cand.backend
        served_price = (self.api_price(ctx.cand.model) if backend.kind == "self_hosted"
                        else self.request_price(ctx.body, ctx.cand, box=self.container_box(
                            ctx, usage, ctx.cand.route.cost_price().hosted_tool_per_1k)[0]))
        self_cost = None
        if backend.kind == "self_hosted":
            self_cost = chargeback(getattr(backend, "live_cost_per_hour", None) or backend.cfg.gpu_cost_per_hour, backend.cfg.capacity_tokens_per_second, usage)
        baseline_model = self.cfg.model(ctx.team.baseline_model or self.cfg.baseline_model)
        # Eval traffic would have run on the same models without Merit Order, and judged labels' replays and judging are
        # the gateway's own: no routing or caching savings (or losses) for either. Without Merit Order they wouldn't
        # have run at all, so the caching the gateway added to them saved nobody anything.
        own = "eval" in ctx.tags or JUDGED_TAG in ctx.tags
        # A baseline with no known price makes no routing savings claim (rather than one against $0).
        baseline_price = known_api_price(self.cfg, baseline_model) if baseline_model and not own else None
        if usage.cache_write_tokens and usage.cache_write_1h_tokens is None and ctx.cache_ttls and all(t >= HOUR for t in ctx.cache_ttls):
            # The backend didn't split its cache writes by lifetime, but every marker asked for an hour: all of them were.
            usage = replace(usage, cache_write_1h_tokens=usage.cache_write_tokens)
        billed = usage.billed_usd * backend.cfg.fee_factor if usage.billed_usd is not None and uses_reported_cost(backend.cfg) else None
        costs = attribute(usage, served_price, baseline_price, ctx.proxy_cache and not own, self_cost, billed)
        c = ctx.compression
        if c.removed_tokens:
            # Tokens we removed would have been billed: new ones as input, older ones mostly as cache reads, at the price for
            # the prompt they'd have made (a long-prompt tier). The same for both methods, each its own cause: the rules',
            # then what the model took out of what they left.
            costs.savings_compression_model = removed_cost(served_price, usage, c.model_tokens_new, c.model_tokens_history)
            costs.savings_compression = removed_cost(served_price, usage, c.model_tokens_new + c.removed_tokens_new,
                                                     c.model_tokens_history + c.removed_tokens_history) - costs.savings_compression_model
            costs.baseline += costs.savings_compression + costs.savings_compression_model
        if ctx.principal.internal == PICK_KIND:
            # Without Merit Order nobody would have asked which lines to keep: what it costs comes off what that saves.
            costs.savings_compression_model -= costs.baseline
            costs.baseline = 0.0
        return costs

    def record_speed(self, ctx: Ctx, usage: Usage, ttft_ms: int | None) -> None:
        """Time a successful reply from when its route was called, for routing by speed."""
        if not ctx.sent_at:
            return
        before = ctx.sent_at - ctx.t0  # gateway work and failed attempts before this route
        self.router.speeds.record(ctx.cand.backend.name, ctx.cand.route.model, time.monotonic() - ctx.sent_at,
                                  None if ttft_ms is None else ttft_ms / 1000 - before, usage.output_tokens, time.time())

    def check_warmth(self, ctx: Ctx, usage: Usage) -> None:
        """Count whether a GPU turn found the cache where it was expected, so the warm-cache estimates can be checked
        against what vLLM reports (``--enable-prompt-tokens-details``). Until a deployment has reported a cache hit
        once, its misses aren't counted: it may not report cached tokens at all."""
        cand = ctx.cand
        if not cand.self_hosted or cand.warmth is None or usage.prompt_tokens < 1024:
            return
        hit = usage.cache_read_tokens * 2 >= usage.prompt_tokens
        cand.backend.reports_cached = cand.backend.reports_cached or usage.cache_read_tokens > 0
        if cand.backend.reports_cached:
            self.metrics.inc("meritorder_gpu_cache_turns_total", {"backend": cand.backend.name, "expected": "warm" if cand.warmth.warm else "cold",
                                                                  "result": "hit" if hit else "miss"})

    async def persist(self, ctx: Ctx, usage: Usage, costs: Costs, status: int, error: str | None, ttft: int | None,
                      estimated: bool = False, attempt: bool = False) -> None:
        """``estimated``: the usage is the gateway's estimate, not the provider's count (broken_off_usage); the row is
        tagged ``usage: estimated``. ``attempt``: an attempt the client never got an answer from (a refusal, a reply cut
        off and sent elsewhere): its cost only, no escalation charge and no row for the learned router."""
        attempt = attempt or error == REFUSED
        cand = ctx.cand
        load_test = ctx.load_test
        if status < 400 and not error and usage.output_tokens and not load_test:
            self.record_speed(ctx, usage, ttft)
            self.check_warmth(ctx, usage)
        # The provider's own prompt count calibrates the estimate. Not from mocks (theirs is made up), nor when a
        # server-side tool (web search) added content the request didn't carry.
        # Nor from a provider that continued its own stored response: its count includes what it kept (reasoning items).
        if (status < 400 and not error and usage.prompt_tokens and cand.backend.kind != "mock" and not load_test and not usage.web_search_requests
                and not ctx.provider_chained and not estimated and not usage.hosted_calls):
            self.learn_tokens(cand.model.name, ctx.sent_estimate, usage.prompt_tokens)
        if ctx.moderation is not None:
            try:  # shadow: the check ran beside the answer; by now it's nearly always done
                ctx.tags.update(moderation.tag(await asyncio.wait_for(asyncio.shield(ctx.moderation), 5)))
            except TimeoutError:
                ctx.tags.update(moderation.tag(None, late=True))
        method = ctx.compression.method
        tags = {**ctx.tags, "compression": method} if method else ctx.tags
        # A container named by id whose size couldn't be found out was charged as the dearest size: an estimate too.
        if estimated or (usage.hosted_calls.get(CONTAINER_TOOL) and self.container_box(ctx, usage, cand.route.cost_price().hosted_tool_per_1k)[1]):
            tags = {**tags, "usage": "estimated"}
        row = {
            "id": ctx.request_id,
            "ts": datetime.now(UTC),
            "user_id": ctx.principal.user_id,
            "team": ctx.principal.team,
            "key_id": ctx.principal.key_id,
            "session_id": ctx.session.id,
            # How tool results were compressed (rules, or model when it cut anything), to filter reports by (decision 46).
            "tags": tags,
            "client_format": ctx.client_fmt,
            "requested_model": ctx.decision.requested,
            "floor": str(ctx.decision.floor) if ctx.decision.floor else None,
            "route_reason": route_reason(ctx.decision),
            "served_model": cand.model.name,
            "upstream_model": cand.route.model,
            # A load test's rows name the fake that answered, not the route's real backend (reports show it apart, at $0).
            "backend": LOAD_TEST_BACKEND if load_test else cand.backend.name,
            "backend_kind": "mock" if load_test else cand.backend.kind,
            "status": status,
            "error": (datapolicy.keepable(error, ctx.no_content, cand.backend.cfg) or "")[:500] or None,
            # The routes tried first that failed ("backend/model status"), as the x-meritorder-failed-over header says.
            "failed_over": ", ".join(ctx.failed_over)[:1000] or None,
            "stream": ctx.stream,
            "upgraded": cand.upgraded,
            "proxy_cache": ctx.proxy_cache,
            "input_tokens": usage.input_tokens,
            "cache_read_tokens": usage.cache_read_tokens,
            "cache_write_tokens": usage.cache_write_tokens,
            "output_tokens": usage.output_tokens,
            "latency_ms": int((time.monotonic() - ctx.t0) * 1000),
            "ttft_ms": ttft,
            "actual_cost": costs.actual,
            "served_api_cost": costs.served_api,
            "baseline_cost": costs.baseline,
            "list_cost": costs.list_price,
            "savings_routing": costs.savings_routing,
            "savings_caching": costs.savings_caching,
            "savings_self_hosting": costs.savings_self_hosting,
            "savings_compression": costs.savings_compression,
            "savings_compression_model": costs.savings_compression_model,
            "savings_response_cache": costs.savings_response_cache,
        }
        if ctx.charge and not attempt:
            # An escalation's first request: the failed attempt it replaces is charged against routing (decision 62), once,
            # on the answer's row (never a refused attempt's; the attempts share one charge, so it can't be taken twice).
            charged = ctx.charge.pop()
            row["savings_routing"] -= charged
            row["baseline_cost"] -= charged
        thread = ctx.kv_id if ctx.task_spent is not None and not load_test else None
        extra = {f"task-base:{thread}": costs.baseline} if thread else None
        # Spend counters were seeded from the ledger when the request was admitted; one round trip adds to them. A load
        # test's add nothing: budgets and alerts never see it.
        keys = [] if load_test else self.spend_keys(ctx.principal, session_key(ctx.principal.user_id, ctx.session.id), thread)
        self.observe(row, ctx.trace_carrier, spend_keys=keys, extra=extra)
        # A write that fails is kept and tried again (ledgerqueue.py): the row's cost is in the counters already.
        await self.ledger_queue.write(row)
        features = self.route_features(ctx, status) if not attempt else None
        replay = None
        if features is not None and ctx.sample is not None:
            # What the row records about its judged label (pending, or why there's none), and the replay to run once it's
            # written, in the background.
            features["judged"], replay = self.judged.settle(ctx.sample, ctx.request_id, cand.model, status, error)
        if features is not None:
            try:
                await self.store.record_route_features(features)
            except Exception:
                log.exception("failed to write the learned router's row for %s", ctx.request_id)
        if replay is not None:
            self.spawn(replay)

    async def update_session(self, ctx: Ctx) -> None:
        s = ctx.session
        now = time.time()
        backend = ctx.cand.backend
        msgs = ctx.body.get("messages") or []
        if s.model != ctx.cand.model.name:
            s.effort = None
        s.model = ctx.cand.model.name
        s.backend = backend.name
        sent = ctx.upstream_effort
        if sent and not s.effort:
            s.effort = sent
        if ctx.decision.floor:
            s.floor = str(ctx.decision.floor)
            s.floor_reason = ctx.decision.floor.reason
            s.floor_explicit = ctx.decision.floor.explicit
        if ctx.decision.learned is not None and not ctx.load_test:
            s.learn_row = str(ctx.request_id)  # the task's row: what follows the answer is counted against it
        if ctx.decision.explore is not None:
            s.explore = {k: ctx.decision.explore.get(k) for k in ("arm", "from", "level", "p")}
        pred = ctx.decision.predicted
        if (ctx.task_spent is not None and s.task is None and ctx.decision.auto) or (ctx.decision.escalation is not None and s.task is not None):
            # A new task of a team routing by expected cost: its model's chance and expected cost, and the conversation's
            # spend so far, which its cost at the end is counted from; an escalation: the new model's chance, and its
            # evidence from here (decision 62). The simulator keeps them with the same function (routing_eval.RouterCascade).
            spent = ctx.task_spent or {}
            s.task, s.outcome = track(s.task, s.outcome, ctx.cand.model.name, ctx.cand.chance, pred, ctx.decision.escalation is not None,
                                      spend0=next((v for k, v in spent.items() if k.startswith("task:")), 0.0),
                                      base0=next((v for k, v in spent.items() if k.startswith("task-base:")), 0.0))
        if ctx.work is not None:
            pending, ctx.work = ctx.work, None  # once: a refused answer's retry comes back here
            try:
                await self.work.settle(pending, s, ctx.tags, ctx.decision.floor.level if ctx.decision.floor else None)
            except Exception:
                log.exception("could not settle the work type of task %s", pending.task)
        s.turns += 1
        s.last_seen = now
        s.msg_count = len(msgs)
        s.prefix_hash = prefix_hash(ctx.body, len(msgs), self._content_key if ctx.no_content else None)
        s.prefix_tokens = ctx.prompt_tokens
        caches = backend.format == "openai" or ctx.proxy_cache or has_cache_control(ctx.body)
        if caches:
            # Claude keeps what the last marker covers (most of the conversation) as long as that marker asked: a client's
            # own 5-minute markers stay 5 minutes on a backend set to an hour. Elsewhere, the backend's lifetime.
            ttl = ctx.cache_ttls[-1] if ctx.cache_ttls and backend.kind != "self_hosted" else backend.cfg.cache_ttl_seconds
            s.cached(backend.name, ctx.cand.route.model, now, ttl, bool(ctx.cache_ttls) and ctx.cache_ttls[-1] >= HOUR)  # that model's
        s.warm_until = {k: v for k, v in s.warm_until.items() if v > now}
        if backend.kind == "self_hosted" and not ctx.load_test:  # a load test's turns ran on no GPU: no placement
            # Where this turn ran, so the next can go back there and tell how much of its cache is left.
            s.placement[backend.name] = mark(ctx.cand.replica, now, ctx.prompt_tokens)
            self.spawn(self.state.hset_json(f"placements:{backend.name}", ctx.kv_id, {
                **s.placement[backend.name], "session": s.id[:12], "thread": (s.thread or "")[len(s.id):][:40] or None,
                "user": ctx.principal.user_id, "team": ctx.principal.team, "model": ctx.cand.model.name,
                "expected": round(ctx.cand.warmth.share, 3) if ctx.cand.warmth else None,
                "source": ctx.cand.warmth.source if ctx.cand.warmth else None}))
            if backend.cfg.serve is None and now - self._placements_pruned.get(backend.name, 0.0) >= PLACEMENT_PRUNE_SECONDS:
                # The controller forgets expired entries of the deployments it runs. A GPU server without a `serve:`
                # section isn't one of them, so the gateway does it, now and then.
                self._placements_pruned[backend.name] = now
                self.spawn(self.prune_placements(backend.name, now))
        s.placement = {k: v for k, v in s.placement.items() if v.get("at", 0) > now - SESSION_TTL}
        await self.state.put_session(session_key(ctx.principal.user_id, s.state_id), s.to_dict(), SESSION_TTL)


async def refresh_deployments(backends: dict[str, Backend], state, store=None) -> None:
    """Pick up endpoints and states the capacity controller published, and admin GPU controls (gateways, and the worker
    for batch work on GPUs). With SkyPilot deployments, also this install's replica key secret, from ``store``, once."""
    if store is not None and any(b.cfg.serve and b.cfg.serve.provisioner == "skypilot" for b in backends.values()):
        from .skypilot import ensure_identity

        await ensure_identity(store)
    controls = await state.get_json("gpu:controls") or {}
    for backend in backends.values():
        if backend.kind != "self_hosted" or backend.cfg.serve is None:
            continue
        rec = await state.get_json(f"deploy:{backend.name}") or {}
        backend.deploy = rec
        live = rec.get("state") in ("warm", "draining") and bool(rec.get("endpoint"))
        if live:
            backend.cfg.base_url = rec["endpoint"]
        # Charge self-hosted tokens at what the GPUs cost now (SkyPilot's catalog), not the configured guess.
        backend.live_cost_per_hour = rec["burn_usd_per_hour"] / rec["replicas"] if live and rec.get("burn_usd_per_hour") and rec.get("replicas") else None
        backend.available = live
        backend.replicas = rec.get("replicas") if live else None
        # vLLM's waiting-request count from the controller's last sample (bounds the last-resort queue).
        backend.reported_waiting = rec.get("waiting") if live and time.time() - (rec.get("sampled_at") or 0) < 300 else None
        backend.draining = rec.get("state") == "draining"
        backend.replica_set = replicas_of(rec) if live else []
        backend.unavailable_reason = None if live else ("GPUs are starting" if rec.get("state") == "provisioning"
                                                        else "GPUs are not running (demand doesn't pay for them right now)")
        # An admin stop applies to routing at once, before the controller acts on it.
        control = ({"mode": "off", "drain": controls.get("drain", False), "by": controls.get("paused_by_name") or controls.get("paused_by"), "reason": controls.get("reason")}
                   if controls.get("paused") else active_control(controls, backend.name, time.time()))
        if control and control.get("mode") == "off":
            who = f"stopped by {control.get('by_name') or control.get('by') or 'an admin'}" + (f": {control['reason']}" if control.get("reason") else "")
            if control.get("drain", True):
                backend.draining = True
            else:
                backend.available = False
            backend.unavailable_reason = who


def known_api_price(cfg: Config, model: ModelConfig) -> Price | None:
    """What a model costs per token through an API, live: the counterfactual for savings. Else the price on any of its
    routes (a GPU route's API-equivalent rate); None when no route has one, so no counterfactual is made up as $0."""
    priced = [r for r in model.routes if r.priced]
    for route in priced:
        bc = cfg.backend(route.backend)
        if bc is not None and bc.kind == "api":
            return route.cost_price()
    return priced[0].cost_price() if priced else None


def api_price(cfg: Config, model: ModelConfig) -> Price:
    """``known_api_price``, or no price (every rate 0) when nothing is known."""
    return known_api_price(cfg, model) or Price()


def api_batch_price(cfg: Config, model: ModelConfig) -> Price:
    """What a provider's batch API would charge for a model: the batch price of its API route (the listed one, else that
    backend's own discount), preferring a route whose backend has a batch API. The counterfactual for batch work on GPUs."""
    api = [(r, bc) for r in model.routes if r.priced and (bc := cfg.backend(r.backend)) is not None and bc.kind == "api"]
    for route, bc in sorted(api, key=lambda x: batch_api(x[1])[0] is None):
        return route.batch_price(bc)
    return api_price(cfg, model).for_batch(BATCH_DISCOUNT)


KEEPALIVE = b": keepalive\n\n"  # an SSE comment: bytes on the connection that no client reads as an event
ANTHROPIC_PING = b'event: ping\ndata: {"type": "ping"}\n\n'  # the Messages API's own, once its message has started


def _usage_only(ev: SSEEvent) -> bool:
    d = ev.json()
    return bool(d) and not d.get("choices") and bool(d.get("usage"))
