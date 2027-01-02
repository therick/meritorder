"""Background jobs: monthly ledger partitions, hourly rollups for reports, this month's spend counters checked against
the ledger, alerts, live prices and quality scores, providers'
bills to check the ledger against, eval runs and load tests queued from the console, training the learned router, the providers'
batch jobs (checked until they end, then settled into the ledger) and batch work on self-hosted GPUs, retention and key
rotation for the Responses API's stored mode, and with `reporting.clickhouse` the ledger's copy in ClickHouse. With
MERITORDER_WORKER_METRICS_PORT set, it serves the batch requests it settles as Prometheus metrics there (``GET /metrics``)."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import UTC, datetime, timedelta

from .alerts import check_budgets, check_spikes, check_unpriced, retry_undelivered, weekly_digest
from .batches.poller import BatchPoller, WorkerContext, batch_loop, serve_metrics
from .billing import BillRefresher
from .config import Config
from .configstore import ConfigFollower
from .counters import reconcile as reconcile_spend
from .evals.jobs import worker_loop as eval_loop
from .loadtest import worker_loop as load_test_loop
from .benchmark import Watcher as BenchmarkWatcher
from .learned_jobs import RouterTrainer
from .live_prices import PriceRefresher
from .quality_data import QualityRefresher
from .state import make_state
from .store import make_store

log = logging.getLogger("meritorder.worker")
IDLE_SECONDS = 30  # how often the copy loop looks again while reporting.clickhouse isn't set


async def copy_once(store) -> None:
    """One copy of new ledger rows to ClickHouse (clickhouse.Copier), when reporting.clickhouse is set. A failure is
    saved with the copy's progress, where the console shows it; the next cycle tries again."""
    from .clickhouse import ClickHouseError, Copier

    rep = store.clickhouse
    if rep is None:
        return
    try:
        res = await Copier(store, rep).run_once()
    except ClickHouseError as e:
        log.warning("copying the ledger to ClickHouse failed: %s", e)
        return
    except Exception:
        log.exception("copying the ledger to ClickHouse failed")
        return
    if res.copied or res.repaired or res.ahead:
        log.info("copied %d ledger rows to ClickHouse%s%s", res.copied, f"; copied again: {', '.join(res.repaired)}" if res.repaired else "",
                 f"; ClickHouse has rows Postgres doesn't for {', '.join(res.ahead)}" if res.ahead else "")


async def copy_loop(store) -> None:
    """The copy runs on its own schedule (reporting.clickhouse.copy_seconds), so catching up after an outage doesn't hold
    up alerts and prices, and they don't hold up the copy."""
    while True:
        await copy_once(store)
        rep = store.clickhouse
        await asyncio.sleep(rep.cfg.copy_seconds if rep else IDLE_SECONDS)


async def maintain_stored(ctx: WorkerContext, cfg: Config) -> dict | None:
    """Stored responses past their team's retention are deleted (with the providers' copies), background responses whose
    gateway stopped are marked failed, and values an old key sealed are sealed again with the current one. Nothing to do
    while no team has stored mode on and nothing is stored."""
    from .stored.service import StoredResponses

    await ctx.use(cfg)
    try:
        return await StoredResponses(ctx).maintain(ctx.backends)
    except Exception:
        log.exception("stored responses: maintenance failed")
        return None


LAST_CYCLE = "meritorder_worker_last_cycle_timestamp_seconds"
STEP_FAILURES = "meritorder_worker_step_failures_total"


async def step(name: str, job, metrics=None) -> bool:
    """One step of the worker's cycle. A step that raises is logged and counted, and the cycle goes on to the next one:
    Redis being away must not stop retention deletes, and one bad training run must not stop alerts."""
    try:
        await job()
        return True
    except Exception:
        log.exception("worker: %s failed; the rest of the cycle goes on", name)
        if metrics is not None:
            metrics.inc(STEP_FAILURES, {"step": name})
        return False


async def run_worker(once: bool = False, interval: int = 60, cfg: Config | None = None, backfill: bool = False, path: str | None = None,
                     metrics_port: int | None = None) -> None:
    store = make_store(os.environ.get("MERITORDER_DATABASE_URL"))
    if store.kind != "postgres":
        raise SystemExit("the worker needs Postgres: set MERITORDER_DATABASE_URL")
    state = make_state(os.environ.get("MERITORDER_REDIS_URL"))
    store.command_timeout = None if backfill else 900.0  # a full rollup can take longer
    await store.init()
    follower = ConfigFollower(store, path=path, cfg=cfg)
    prices = PriceRefresher()
    quality = QualityRefresher()
    bills = BillRefresher()
    router = RouterTrainer()
    benchmark = BenchmarkWatcher()  # catalog events, canaries and level recommendations (decision 59)
    evals = copier = load_tests = None
    gateway_url = os.environ.get("MERITORDER_GATEWAY_URL", "http://127.0.0.1:8080")
    if not once and os.environ.get("MERITORDER_EVAL_RUNS", "on").lower() not in ("0", "off", "false", "no"):
        # Eval runs started on the console's Evals page. They call the gateway like any client would.
        evals = asyncio.create_task(eval_loop(store, gateway_url))
    if not once and os.environ.get("MERITORDER_LOAD_TESTS", "on").lower() not in ("0", "off", "false", "no"):
        # Load tests started by an admin on the console: the worker sends the load, so it doesn't share the CPU of the
        # gateways it measures. Their provider is a built-in fake (loadtest.py).
        load_tests = asyncio.create_task(load_test_loop(store, gateway_url))
    # Batch jobs at the providers and batch work on GPUs, every 15 seconds (a lease per job lets several workers share
    # them); --once does one pass. The batch requests this worker settles are its metrics.
    ctx = WorkerContext(store, state)
    port = metrics_port if metrics_port is not None else int(os.environ.get("MERITORDER_WORKER_METRICS_PORT") or 0)
    finished = time.time()  # the end of the last cycle; the worker's start until then
    if port and not once:
        ctx.metrics.help[STEP_FAILURES] = "Steps of the worker's cycle that failed, by step; the rest of the cycle went on."
        ctx.metrics.gauges = lambda: [(LAST_CYCLE, "When the worker last finished a cycle (its start, before the first), in Unix "
                                       "time. Older than a few minutes: alerts, prices and reconciling have stopped.", {}, finished)]
    server = await serve_metrics(ctx.metrics, port) if port and not once else None
    if server is not None:
        log.info("worker metrics on :%d/metrics", port)
    batches = asyncio.create_task(batch_loop(store, state, follower, ctx=ctx)) if not once else None
    once_batches = ctx if once else None
    stored = WorkerContext(store, state)  # the Responses API's stored mode: retention, stale background responses, key rotation
    try:
        while True:
            try:
                cfg = await follower.current()
                store.use_clickhouse(cfg.reporting.clickhouse)
                if not once and copier is None:
                    copier = asyncio.create_task(copy_loop(store))
                async def rollup() -> None:
                    nonlocal backfill
                    rows = await store.rollup(full=backfill)
                    backfill = False
                    log.info("rollup refreshed %d hourly rows", rows)

                async def bench() -> None:
                    await benchmark.maybe(cfg, store, state, raw=((await store.active_config()) or {}).get("body") or follower.file_raw)

                async def once_pass() -> None:
                    await once_batches.use(cfg)
                    await BatchPoller(once_batches).run_once()

                # Each step on its own: one that fails (Redis away, a query that times out, a training error) is logged
                # and the rest of the cycle still runs.
                await step("partitions", store.ensure_partitions, ctx.metrics)
                await step("rollup", rollup, ctx.metrics)
                # Redis's counters back to the ledger
                await step("spend reconcile", lambda: reconcile_spend(store, state, cfg, lease_seconds=max(5, interval - 5)), ctx.metrics)
                await step("alert webhook retries", lambda: retry_undelivered(state), ctx.metrics)  # the ones the webhook didn't take
                await step("budget alerts", lambda: check_budgets(cfg, store, state), ctx.metrics)
                await step("unpriced alerts", lambda: check_unpriced(cfg, state), ctx.metrics)
                await step("spike alerts", lambda: check_spikes(cfg, store, state), ctx.metrics)
                await step("prices", lambda: prices.maybe(cfg, store, state, time.monotonic()), ctx.metrics)
                await step("quality scores", lambda: quality.maybe(cfg, store, state, time.monotonic()), ctx.metrics)
                await step("bills", lambda: bills.maybe(cfg, store, state), ctx.metrics)
                await step("router training", lambda: router.maybe(cfg, store, state), ctx.metrics)
                await step("benchmark", bench, ctx.metrics)
                await step("stored responses", lambda: maintain_stored(stored, cfg), ctx.metrics)
                # the MCP tool-call log
                await step("MCP call log purge", lambda: store.purge_mcp_calls(datetime.now(UTC) - timedelta(days=cfg.mcp.log_days)), ctx.metrics)
                if once_batches is not None:
                    await step("batches", once_pass, ctx.metrics)
                if once:
                    await step("ClickHouse copy", lambda: copy_once(store), ctx.metrics)  # after the batch pass, so the rows it settled are copied too
                now = datetime.now(UTC)
                if now.weekday() == 0 and now.hour >= 9:  # Monday morning, once per week
                    await step("weekly digest", lambda: weekly_digest(cfg, store, state, now), ctx.metrics)
                finished = time.time()
            except Exception:
                log.exception("worker cycle failed")
                ctx.metrics.inc(STEP_FAILURES, {"step": "configuration"})
            if once:
                return
            await asyncio.sleep(interval)
    finally:
        for task in (evals, load_tests, copier, batches):
            if task is not None:
                task.cancel()
        if server is not None:
            server.close()
        if once_batches is not None:
            await once_batches.close()
        await stored.close()
        await store.close()
        await state.close()
