"""Load tests: how much traffic this deployment takes, and how many gateway replicas its real peak needs.

An admin queues one from the console (admin.py); the worker runs it (``worker_loop``), one at a time across the
deployment. The worker sends chat and coding-agent requests to the gateway with a temporary key tagged ``load_test``,
through everything a real request goes through: the load balancer, every replica, auth, Redis, routing, compression,
sessions and the ledger. Only the provider is different: on that key the gateway sends each request to a built-in fake
(backends/mock.py, LoadTestBackend) that answers on the time to first token, speed and length the test asks for. So
nothing is spent, no real backend is called, and nothing the gateway learns from (speeds, the learned router, judged
labels, exploration, backend health, the response cache) sees the traffic (proxy.py; decision in docs/decisions).

A ramp starts at ``start_concurrency`` simulated clients and adds half as many again every ``step_seconds`` until a
step breaks ``stop_at`` (the gateway's added time at p99, or the error rate), ``max_concurrency`` is reached, or
``duration_seconds`` runs out. A steady test holds one concurrency. The capacity is the last step that held, and with
the busiest minute of the last week's real traffic it gives the replicas to run (``recommend``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx
from pydantic import BaseModel, Field, model_validator

from .auth import LOAD_TEST_TAG
from .backends.mock import FAKE_OUTPUT, FAKE_TPS, FAKE_TTFT, LOAD_TEST_BACKEND
from .backends.pools import PoolSet
from .evals.jobs import LEASE_BEAT_SECONDS, WORKER_ID, lease, lease_expired

log = logging.getLogger("meritorder.loadtest")

STATUSES = ("queued", "running", "cancelling", "cancelled", "done", "failed")
FINISHED = ("cancelled", "done", "failed")
HEADROOM = 2.0  # the recommendation's replicas take twice the busiest minute
PEAK_WINDOW_DAYS = 7
KEY_HOURS = 2  # the run's key expires after this, whatever happens to the worker
GENERATOR_POOL = 16  # connections per httpx pool in the load generator (backends/pools.py)
SAVE_SECONDS = 2.0  # progress (and the lease) is saved this often; a cancel is noticed as often
RUNNER_SETTING = "load_test_runner"
LIMITS_HEADER = "x-meritorder-load-test-rate-limits"  # proxy.LOAD_TEST_LIMITS_HEADER
LAG_NOTE_MS = 50  # the generator's own event loop this late (p99) gets a note: its numbers may be low


# ------------------------------------------------------------------ the request


class Fake(BaseModel):
    ttft_ms: int = Field(FAKE_TTFT[1], ge=FAKE_TTFT[2], le=FAKE_TTFT[3])
    tokens_per_second: int = Field(FAKE_TPS[1], ge=FAKE_TPS[2], le=FAKE_TPS[3])
    output_tokens: int = Field(FAKE_OUTPUT[1], ge=FAKE_OUTPUT[2], le=FAKE_OUTPUT[3])


class StopAt(BaseModel):
    p99_added_ms: float = Field(250, ge=1, le=60_000)
    error_rate: float = Field(0.01, ge=0, le=1)


class LoadTestRequest(BaseModel):
    """POST /v1/admin/load-tests. Every number is capped: a test is bounded in time and in load."""

    mode: Literal["ramp", "steady"] = "ramp"
    team: str = Field("default", min_length=1, max_length=200)
    body: Literal["chat", "agent", "mixed"] = "chat"
    stream: bool = True
    apply_rate_limits: bool = False
    fake: Fake = Fake()
    start_concurrency: int = Field(4, ge=1, le=2000)
    max_concurrency: int = Field(256, ge=1, le=2000)
    step_seconds: int = Field(20, ge=10, le=120)
    concurrency: int = Field(32, ge=1, le=2000)
    duration_seconds: int = Field(120, ge=30, le=900)
    stop_at: StopAt = StopAt()

    @model_validator(mode="after")
    def _fits(self) -> LoadTestRequest:
        if self.mode == "ramp":
            if self.start_concurrency > self.max_concurrency:
                raise ValueError("start_concurrency must be at most max_concurrency")
            if self.duration_seconds < 60:
                raise ValueError("a ramp's duration_seconds is at least 60")
            if self.duration_seconds < self.step_seconds:
                raise ValueError("a ramp's duration_seconds must fit at least one step (step_seconds)")
        return self


def new_run_id() -> str:
    return "lt_" + uuid.uuid4().hex[:12]


def next_concurrency(c: int, most: int) -> int:
    """The ramp's next step: half as many clients again, rounded up, at least one more, at most ``most``."""
    return min(most, max(c + 1, math.ceil(c * 1.5)))


# ------------------------------------------------------------------ request bodies, built here (the image has no docs/)

_WORDS = ("the gateway routes each request to the cheapest model that can do the task well and keeps a session on one "
          "backend while its cache is warm so a long conversation costs less every request goes through auth budgets "
          "rate limits routing compression and the ledger before a provider sees it replicas share redis for counters "
          "and postgres for the ledger a load balancer spreads clients across replicas and each replica adds a few "
          "milliseconds of its own work to every request").split()


def _prose(rng: random.Random, chars: int) -> str:
    out, n = [], 0
    while n < chars:
        sentence = " ".join(rng.choice(_WORDS) for _ in range(rng.randint(8, 22))).capitalize() + ". "
        out.append(sentence)
        n += len(sentence)
    return "".join(out)[:chars]


def _code(rng: random.Random, chars: int) -> str:
    out, n, i = [], 0, 0
    while n < chars:
        name = f"{rng.choice(_WORDS)}_{rng.choice(_WORDS)}_{i}"
        block = (f"def {name}(request, session=None):\n    \"\"\"{_prose(rng, 60).strip()}\"\"\"\n"
                 f"    if session is None:\n        session = lookup(request.headers.get('x-session-id'))\n"
                 f"    cost = estimate(request.body) * {rng.randint(2, 40)}\n    return route(request, session, cost)\n\n")
        out.append(block)
        n += len(block)
        i += 1
    return "".join(out)[:chars]


_LOG = "".join(f"\x1b[32mPASSED\x1b[0m tests/test_router.py::test_case_{i % 7}  \n" for i in range(160))


def _texts() -> tuple[str, list[str]]:
    """The chat turn's context and the agent turn's twelve tool results (about 100k characters): prose, source code,
    and a test log with terminal colours and repeated lines (what compression's rules shorten). The same every time."""
    rng = random.Random(7)
    system = "You are a coding agent working in a large repository. Follow the project's conventions. " + _prose(rng, 3600)
    results = []
    for i in range(12):
        results.append(_prose(rng, 9000) if i % 3 == 0 else _code(rng, 9000) if i % 3 == 1 else _LOG)
    return system, results


def chat_body(fmt: str) -> dict:
    """A short coding-agent turn, about 1k tokens."""
    system, _ = _texts()
    msgs = [{"role": "user", "content": "Fix the failing test in the retry logic."},
            {"role": "assistant", "content": "Reading the file."},
            {"role": "user", "content": "Now refactor the retry logic so the backoff is shared."}]
    if fmt == "anthropic":
        return {"model": "auto", "system": system, "messages": msgs}
    return {"model": "auto", "messages": [{"role": "system", "content": system}, *msgs]}


def agent_body(fmt: str) -> dict:
    """A coding agent's turn with 12 tool results (about 28k tokens) and 8 tools."""
    _, results = _texts()
    system = "You are a coding agent. Use the tools. " * 10
    ask = "Read the routing docs and the router, run the tests, and explain the switch margin."
    names = ("bash", "web_fetch", "read", "edit", "write", "grep", "glob", "todo")
    calls = ["web_fetch", "bash", "bash"]
    if fmt == "anthropic":
        msgs: list[dict] = [{"role": "user", "content": ask}]
        for i, text in enumerate(results):
            msgs += [{"role": "assistant", "content": [{"type": "tool_use", "id": f"toolu_{i}", "name": calls[i % 3], "input": {}}]},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": text}]}]
        tools = [{"name": n, "description": n, "input_schema": {"type": "object"}} for n in names]
        return {"model": "auto", "system": system, "messages": msgs, "tools": tools}
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": ask}]
    for i, text in enumerate(results):
        call = {"id": f"call_{i}", "type": "function", "function": {"name": calls[i % 3], "arguments": "{}"}}
        msgs += [{"role": "assistant", "content": None, "tool_calls": [call]}, {"role": "tool", "tool_call_id": f"call_{i}", "content": text}]
    tools = [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}} for n in names]
    return {"model": "auto", "messages": msgs, "tools": tools}


PATHS = {"anthropic": "/v1/messages", "openai": "/v1/chat/completions"}


@dataclass
class Client:
    """One simulated client: its own session, wire format and kind of request, the same through the whole test."""
    path: str
    headers: dict[str, str]
    data: bytes
    fmt: str


def clients(run_id: str, req: LoadTestRequest, key: str) -> list[Client]:
    """Client i: Claude's format on even i and OpenAI's on odd (both wire formats, and the translations between them);
    for "mixed", every fifth an agent turn."""
    common = {"authorization": f"Bearer {key}", "content-type": "application/json",
              FAKE_TTFT[0]: str(req.fake.ttft_ms), FAKE_TPS[0]: str(req.fake.tokens_per_second),
              FAKE_OUTPUT[0]: str(req.fake.output_tokens)}
    if req.apply_rate_limits:
        common[LIMITS_HEADER] = "apply"
    encoded: dict[tuple[str, str], bytes] = {}
    most = max(req.max_concurrency if req.mode == "ramp" else req.concurrency, 1)
    out = []
    for i in range(most):
        fmt = "anthropic" if i % 2 == 0 else "openai"
        kind = req.body if req.body != "mixed" else ("agent" if i % 5 == 4 else "chat")
        if (kind, fmt) not in encoded:
            body = (agent_body if kind == "agent" else chat_body)(fmt)
            body["max_tokens"] = req.fake.output_tokens  # the fake writes exactly this many
            if req.stream:
                body["stream"] = True
                if fmt == "openai":
                    body["stream_options"] = {"include_usage": True}
            encoded[(kind, fmt)] = json.dumps(body).encode()
        out.append(Client(PATHS[fmt], {**common, "x-session-id": f"{run_id}-{i}"}, encoded[(kind, fmt)], fmt))
    return out


# ------------------------------------------------------------------ one request, measured


@dataclass
class Sample:
    ok: bool
    error: str | None  # rate_limited, server, timeout, connection
    latency_ms: float
    ttft_ms: float | None = None
    gateway_ms: float | None = None
    replica: str | None = None
    status: int = 0


def _data(line: str) -> dict | None:
    if not line.startswith("data:"):
        return None
    try:
        d = json.loads(line[5:])
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def _started(line: str, fmt: str) -> bool:
    """Whether a stream's line carries the reply's first text."""
    if fmt == "anthropic":
        return "content_block_delta" in line
    if '"content"' not in line:
        return False
    d = _data(line) or {}
    return any(((ch or {}).get("delta") or {}).get("content") for ch in d.get("choices") or [])


def _failed(line: str) -> bool:
    """Whether a stream's line is an error (Claude's error event, or an OpenAI-style error chunk)."""
    if line.startswith("event:"):
        return line[6:].strip() == "error"
    if '"error"' not in line:
        return False
    d = _data(line) or {}
    return "error" in d or d.get("type") == "error"


def _ended(line: str, fmt: str) -> bool:
    return "message_stop" in line if fmt == "anthropic" else line.strip() == "data: [DONE]"


async def send(http: httpx.AsyncClient, c: Client, stream: bool) -> Sample:
    t0 = time.perf_counter()

    def ms() -> float:
        return (time.perf_counter() - t0) * 1000

    def failed(status: int) -> Sample:
        return Sample(False, "rate_limited" if status == 429 else "server", ms(), status=status)

    try:
        if not stream:
            r = await http.post(c.path, content=c.data, headers=c.headers)
            if r.status_code != 200:
                return failed(r.status_code)
            return Sample(True, None, ms(), None, _float(r.headers.get("x-meritorder-gateway-ms")), r.headers.get("x-meritorder-replica"), 200)
        async with http.stream("POST", c.path, content=c.data, headers=c.headers) as r:
            if r.status_code != 200:
                await r.aread()
                return failed(r.status_code)
            ttft, ended, broken = None, False, False
            async for line in r.aiter_lines():
                if not line:
                    continue
                if ttft is None and _started(line, c.fmt):
                    ttft = ms()
                broken = broken or _failed(line)
                ended = ended or _ended(line, c.fmt)
            gw, replica = _float(r.headers.get("x-meritorder-gateway-ms")), r.headers.get("x-meritorder-replica")
        if broken or not ended:
            return Sample(False, "server", ms(), ttft, gw, replica, 200)
        return Sample(True, None, ms(), ttft, gw, replica, 200)
    except httpx.TimeoutException:
        return Sample(False, "timeout", ms())
    except (httpx.TransportError, OSError):
        return Sample(False, "connection", ms())


def _float(v: str | None) -> float | None:
    try:
        return float(v) if v is not None else None
    except ValueError:
        return None


# ------------------------------------------------------------------ steps and what they add up to


def pct(values: list[float], p: float) -> float | None:
    """The p-th percentile (nearest rank), or None for no values."""
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, max(0, math.ceil(p / 100 * len(s)) - 1))], 1)


def scheduled_ms(fake: Fake) -> float:
    """The fake's own time for one reply: its time to first token and its writing. The rest of a request's time is the
    gateway's (and the network's)."""
    return fake.ttft_ms + fake.output_tokens * 1000 / fake.tokens_per_second


def summarize(concurrency: int, seconds: float, samples: list[Sample], fake: Fake, lag: list[float] | None = None) -> dict:
    """One step's numbers. ``added_ms``: each successful request's time less the fake's own (scheduled_ms), so the
    gateway's work before the provider call and after it (relaying, translating, the ledger write's hand-off), plus
    the network between the worker and the gateway. ``before_ms``: the part before the call, as the gateway reported it
    (x-meritorder-gateway-ms)."""
    ok = [s for s in samples if s.ok]
    errors = Counter(s.error for s in samples if not s.ok)
    own = scheduled_ms(fake)
    added = [max(0.0, s.latency_ms - own) for s in ok]
    before = [s.gateway_ms for s in ok if s.gateway_ms is not None]
    ttfts = [s.ttft_ms for s in ok if s.ttft_ms is not None]
    seconds = max(seconds, 0.001)
    return {
        "concurrency": concurrency, "seconds": round(seconds, 1), "requests": len(samples), "rps": round(len(samples) / seconds, 1),
        "ok": len(ok),
        "errors": {k: errors.get(k, 0) for k in ("rate_limited", "server", "timeout", "connection")},
        "latency_ms": {"p50": pct([s.latency_ms for s in ok], 50), "p95": pct([s.latency_ms for s in ok], 95),
                       "p99": pct([s.latency_ms for s in ok], 99)},
        "ttft_ms": {"p50": pct(ttfts, 50), "p99": pct(ttfts, 99)} if ttfts else None,
        "added_ms": {"p50": pct(added, 50), "p95": pct(added, 95), "p99": pct(added, 99)},
        "before_ms": {"p50": pct(before, 50), "p99": pct(before, 99)} if before else None,
        "replicas": dict(Counter(s.replica for s in samples if s.replica)),
        "generator_lag_ms": pct(lag or [], 99),
    }


def verdict(step: dict, stop_at: StopAt) -> str | None:
    """Why a step broke ``stop_at`` (errors, rate_limits or latency), or None if it held. Failures count first: a
    step that fails often isn't saved by the speed of the requests that got through."""
    n = step["requests"]
    if n == 0:
        return "errors"
    failed = n - step["ok"]
    if failed / n > stop_at.error_rate:
        limited = step["errors"]["rate_limited"]
        return "rate_limits" if limited >= failed - limited else "errors"
    p99 = (step.get("added_ms") or {}).get("p99")
    if p99 is None or p99 > stop_at.p99_added_ms:
        return "latency"
    return None


def capacity(steps: list[dict], mode: str, limited_by: str | None) -> dict | None:
    """The last step that held (a ramp) or the steady step if it held (limited_by "time"); None when none did."""
    held = [s for s in steps if s.get("broke") is None]
    if not held or (mode == "steady" and steps[-1].get("broke") is not None):
        return None
    step = held[-1]
    replicas = max(1, len(step.get("replicas") or {}))
    return {"rps": step["rps"], "concurrency": step["concurrency"], "replicas": replicas,
            "per_replica_rps": round(step["rps"] / replicas, 2), "limited_by": limited_by or ("time" if mode == "steady" else "max_concurrency")}


def recommend(cap: dict | None, steps: list[dict], peak: dict | None, team: str, mode: str, limited_by: str | None,
              headroom: float = HEADROOM, window_days: int = PEAK_WINDOW_DAYS) -> dict:
    """Replicas for the real peak: ``max(2, ceil(peak_rps * headroom / per_replica_rps))``, and notes, short plain
    sentences, only those that apply. ``peak``: the busiest minute of real traffic ({"at", "requests"}, or None)."""
    peak_rps = round((peak or {}).get("requests", 0) / 60, 2)
    at = (peak or {}).get("at")
    notes: list[str] = []
    needed = None
    if cap is not None:
        per = cap["per_replica_rps"]
        needed = max(2, math.ceil(peak_rps * headroom / per)) if per > 0 else None
    broken = next((s for s in steps if s.get("broke")), None)
    if broken is not None:
        c = broken["concurrency"]
        if limited_by == "latency":
            p99 = (broken.get("added_ms") or {}).get("p99")
            notes.append(f"At {c} clients the gateway's added time passed the limit ({p99:g} ms at p99): requests started to queue."
                         if p99 is not None else f"At {c} clients no request finished in time.")
        elif limited_by == "errors":
            notes.append(f"Errors started before latency, at {c} clients: check the gateway's logs, and the Postgres and Redis "
                         "connection pools.")
        elif limited_by == "rate_limits":
            n = broken["errors"]["rate_limited"]
            notes.append(f"Team {team}'s rate limits refused {n} of {broken['requests']} requests at {c} clients: they throttle "
                         "before the gateway runs out of room.")
        if cap is None:
            notes.append(f"The first {'step' if mode == 'ramp' else 'load'} ({c} clients) already broke the limits: "
                         "start lower, or allow more added time.")
    elif limited_by == "max_concurrency" and mode == "ramp" and cap is not None:
        notes.append(f"The deployment kept up at the most clients tried ({cap['concurrency']}): raise max_concurrency to find its limit.")
    elif limited_by == "time" and mode == "ramp" and cap is not None:
        notes.append("The test ran out of time before finding the limit: allow more time, or start with more clients.")
    if cap is not None:
        spread = sorted(((steps_by(steps, cap["concurrency"]) or {}).get("replicas") or {}).values())
        if cap["replicas"] == 1:
            notes.append("Only one gateway replica answered: if you run more, point MERITORDER_GATEWAY_URL at the load balancer.")
        elif spread and spread[0] and spread[-1] / spread[0] > 1.5:
            notes.append(f"The load balancer spread requests unevenly ({spread[0]} to {spread[-1]} a replica).")
    lag = max((s.get("generator_lag_ms") or 0 for s in steps), default=0)
    if lag > LAG_NOTE_MS:
        notes.append(f"The load generator itself was busy (up to {lag:g} ms late): the numbers may understate capacity.")
    notes.append("One test can't tell whether the gateway or the database is the limit: add a replica and run again. "
                 "If capacity doesn't rise, Postgres or Redis is the limit.")
    return {"peak_rps": peak_rps, "peak_at": at.isoformat(timespec="seconds") if isinstance(at, datetime) else at,
            "peak_window_days": window_days, "headroom": headroom, "replicas_needed": needed,
            "replicas_now": cap["replicas"] if cap else None, "notes": notes}


def steps_by(steps: list[dict], concurrency: int) -> dict | None:
    return next((s for s in reversed(steps) if s["concurrency"] == concurrency), None)


# ------------------------------------------------------------------ running one


class Stopped(Exception):
    """The gateway refused the run's key: nothing more can be sent."""


async def _lag(out: list[float], stop: asyncio.Event) -> None:
    """How late this process's event loop runs (the generator's own load), sampled every 50 ms."""
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        t = loop.time()
        await asyncio.sleep(0.05)
        out.append(max(0.0, (loop.time() - t - 0.05) * 1000))


async def run_step(http: PoolSet, pool: list[Client], concurrency: int, seconds: float, req: LoadTestRequest,
                   stop: asyncio.Event, done: list[Sample]) -> tuple[list[Sample], float]:
    """``concurrency`` clients send one request after another for ``seconds``; requests under way then finish. Each
    finished request is added to ``done`` as it finishes (progress), and returned."""
    t0 = time.monotonic()
    end = t0 + seconds
    samples: list[Sample] = []

    # Clients start at random moments over one fake reply's time (at most a quarter of the step), not all at once: the
    # fake answers each in exactly its scheduled time, so clients started together would stay in step and hit the
    # gateway in waves, which real traffic never does, and the waves' queueing would read as the gateway's time added.
    spread = min(scheduled_ms(req.fake) / 1000, seconds / 4)
    rng = random.Random(concurrency)

    async def one(c: Client) -> None:
        conn = http.next()  # each client keeps to one pool, as a real client keeps its connection
        await asyncio.sleep(rng.uniform(0, spread))
        while time.monotonic() < end and not stop.is_set():
            s = await send(conn, c, req.stream)
            samples.append(s)
            done.append(s)
            if s.status in (401, 403):
                stop.set()
                raise Stopped(f"the gateway refused the run's key (HTTP {s.status})")

    results = await asyncio.gather(*(one(c) for c in pool[:concurrency]), return_exceptions=True)
    for r in results:
        if isinstance(r, Stopped):
            raise r
        if isinstance(r, BaseException):
            raise r
    return samples, time.monotonic() - t0


async def execute(store, run: dict, gateway_url: str, key: str, client: httpx.AsyncClient | None = None,
                  owner: str | None = None, peak: dict | None = None, req: LoadTestRequest | None = None) -> dict:
    """Run a claimed load test to the end and save its results; returns the final row. ``owner``: the worker, whose
    lease is saved with the progress. ``peak``: the busiest minute to compare with (else read from the store). ``req``:
    the run's request already made (tests and scripts, with steps shorter than the API allows)."""
    rid = run["id"]
    req = req or LoadTestRequest(**run["request"])
    pool = clients(rid, req, key)
    most = len(pool)
    timeout = scheduled_ms(req.fake) / 1000 + 60
    own = client is None
    # Pools of GENERATOR_POOL connections (backends/pools.py): one pool of hundreds would make the generator, not the
    # gateway, the slow part, and the test would report the generator's limit as the deployment's.
    http = PoolSet.of(client) if client is not None else PoolSet(
        httpx.Timeout(timeout, connect=10.0), most + 8, most + 8, pool_size=GENERATOR_POOL, base_url=gateway_url)
    stop = asyncio.Event()
    finished = asyncio.Event()
    steps: list[dict] = []
    done: list[Sample] = []
    started = time.monotonic()
    state = {"step": 0, "concurrency": 0, "cancelled": False}

    def progress() -> dict:
        out = {"step": state["step"], "concurrency": state["concurrency"], "elapsed_s": int(time.monotonic() - started),
               "requests": len(done)}
        return {**out, "lease": lease(owner)} if owner else out

    def results(cap=None, rec=None) -> dict:
        return {"steps": steps, "capacity": cap, "recommendation": rec}

    async def keeper() -> None:
        """Progress and the lease every SAVE_SECONDS, and a cancel noticed as often; the runner's seen_at as the idle loop
        writes it, so a long test doesn't look like a worker that's gone."""
        seen = time.monotonic()
        while not finished.is_set():
            try:
                await asyncio.wait_for(finished.wait(), SAVE_SECONDS)
                return
            except TimeoutError:
                pass
            try:
                row = await store.get_load_test(rid)
                if row and row["status"] in ("cancelling", "cancelled"):
                    state["cancelled"] = True
                    stop.set()
                await store.update_load_test(rid, progress=progress())
                if time.monotonic() - seen >= LEASE_BEAT_SECONDS:
                    seen = time.monotonic()
                    await store.set_setting(RUNNER_SETTING, runner(gateway_url))
            except Exception:  # noqa: BLE001 (the next save tries again)
                log.warning("load test %s: progress couldn't be saved", rid)

    lag: list[float] = []
    lag_task = asyncio.create_task(_lag(lag, finished))
    keep = asyncio.create_task(keeper())
    limited_by: str | None = None
    try:
        await store.update_load_test(rid, progress=progress(), results=results())
        c = req.start_concurrency if req.mode == "ramp" else req.concurrency
        while True:
            seconds = req.step_seconds if req.mode == "ramp" else req.duration_seconds
            if req.mode == "ramp" and time.monotonic() - started + seconds > req.duration_seconds:
                limited_by = "time"
                break
            state.update(step=len(steps) + 1, concurrency=c)
            lag.clear()
            samples, took = await run_step(http, pool, c, seconds, req, stop, done)
            if state["cancelled"]:
                break
            step = summarize(c, took, samples, req.fake, lag)
            step["broke"] = verdict(step, req.stop_at)
            steps.append(step)
            await store.update_load_test(rid, progress=progress(), results=results())
            if step["broke"]:
                limited_by = step["broke"]
                break
            if req.mode == "steady":
                limited_by = "time"  # it held for the whole time asked
                break
            if c >= req.max_concurrency:
                limited_by = "max_concurrency"
                break
            c = next_concurrency(c, req.max_concurrency)
    except Stopped as e:
        finished.set()
        return await store.update_load_test(rid, status="failed", error=str(e), progress=progress(), results=results(),
                                            finished_at=datetime.now(UTC))
    except Exception as e:  # noqa: BLE001 (a test that breaks fails, not the worker)
        log.exception("load test %s failed", rid)
        finished.set()
        return await store.update_load_test(rid, status="failed", error=f"{type(e).__name__}: {e}"[:500], progress=progress(),
                                            results=results(), finished_at=datetime.now(UTC))
    finally:
        finished.set()
        stop.set()
        for task in (keep, lag_task):
            task.cancel()
        if own:
            await http.aclose()
    if state["cancelled"]:
        return await store.update_load_test(rid, status="cancelled", progress=progress(), results=results(), finished_at=datetime.now(UTC))
    if peak is None:
        try:
            peak = await store.busiest_minute(datetime.now(UTC) - timedelta(days=PEAK_WINDOW_DAYS), LOAD_TEST_BACKEND)
        except Exception:  # noqa: BLE001 (the recommendation goes without it)
            log.exception("load test %s: the busiest minute couldn't be read", rid)
    cap = capacity(steps, req.mode, limited_by)
    rec = recommend(cap, steps, peak, req.team, req.mode, limited_by)
    return await store.update_load_test(rid, status="done", progress=progress(), results=results(cap, rec), finished_at=datetime.now(UTC))


async def interrupted(store, now: datetime | None = None) -> int:
    """Runs a stopped worker left half-done, marked failed so they don't look stuck (and don't block the next): only
    those whose lease ran out (evals.jobs.lease_expired)."""
    n = 0
    for r in await store.list_load_tests(200):
        if r["status"] in ("running", "cancelling") and lease_expired(r, now):
            await store.update_load_test(r["id"], status="failed", error="interrupted: the worker stopped while it was running",
                                         finished_at=datetime.now(UTC))
            n += 1
    return n


async def worker_loop(store, gateway_url: str, poll: float = 5.0, once: bool = False, client: httpx.AsyncClient | None = None) -> None:
    """In the worker: run queued load tests one at a time, each with a temporary key for the admin who started it, on
    the team they chose, revoked when it ends."""
    swept = float("-inf")
    while True:
        run = None
        try:
            if time.monotonic() - swept >= LEASE_BEAT_SECONDS or once:  # while idle too: a worker that died is noticed
                swept = time.monotonic()
                await store.set_setting(RUNNER_SETTING, runner(gateway_url))
                if await interrupted(store):
                    log.warning("marked interrupted load tests as failed")
            run = await store.claim_load_test()
            if run:
                key_id, secret = await store.create_key(run["created_by"], run["team"], "user", name=f"load test {run['id']}",
                                                        tags={LOAD_TEST_TAG: run["id"]},
                                                        expires_at=datetime.now(UTC) + timedelta(hours=KEY_HOURS))
                try:
                    log.info("running load test %s (%s, %s bodies)", run["id"], run["request"].get("mode"), run["request"].get("body"))
                    await execute(store, run, gateway_url, secret, client=client, owner=WORKER_ID)
                finally:
                    await store.revoke_key(key_id)
        except Exception:  # noqa: BLE001 (keep serving runs after a database hiccup)
            log.exception("load test runner cycle failed")
        if once:
            return
        if not run:
            await asyncio.sleep(poll)


def runner(gateway_url: str) -> dict:
    """The runner setting: where this worker sends load and when it was last seen (every LEASE_BEAT_SECONDS)."""
    return {"gateway": gateway_url, "seen_at": datetime.now(UTC).isoformat(timespec="seconds")}


def public(row: dict) -> dict:
    """A run as the API shows it: times as ISO strings."""
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in row.items()}
