"""A ledger row whose write fails is kept and written again (ledgerqueue.py), not dropped: the request shows in reports,
and the worker's reconcile doesn't take its cost back out of the spend counters while it waits."""

from __future__ import annotations

import asyncio
import copy
import re
import time
from pathlib import Path

import httpx
import pytest
from conftest import TEST_CONFIG, TEST_KEY, auth, ledger_row

from meritorder import counters
from meritorder.app import build_gateway, create_app
from meritorder.config import build_config
from meritorder.ledgerqueue import DROPPED, RETRIED, LedgerQueue
from meritorder.proxy import _month_key
from meritorder.state import MemoryState, release
from meritorder.store import MemoryStore

HI = [{"role": "user", "content": "hi"}]


def flaky(store, fail: int, error: Exception | None = None):
    """Make the store's ledger write fail ``fail`` times, then work."""
    real, left = store.record, {"n": fail}

    async def record(row):
        if left["n"] > 0:
            left["n"] -= 1
            raise error or ConnectionError("postgres is restarting")
        await real(row)

    store.record = record
    return left


async def test_a_ledger_row_that_fails_to_write_is_written_again(client, gateway, monkeypatch):
    monkeypatch.setattr(LedgerQueue, "FIRST_PAUSE", 0.01)
    flaky(gateway.store, 2)
    r = await client.post("/v1/chat/completions", json={"model": "small", "messages": HI}, headers=auth(TEST_KEY))
    assert r.status_code == 200
    for _ in range(300):
        if await gateway.store.recent(10) and not len(gateway.ledger_queue):
            break
        await asyncio.sleep(0.01)
    rows = await gateway.store.recent(10)
    assert len(rows) == 1 and rows[0]["status"] == 200  # written once, by a retry
    assert gateway.metrics.counters[RETRIED][()] == 1
    assert DROPPED not in gateway.metrics.counters
    assert "meritorder_ledger_rows_retried_total 1" in gateway.metrics.render()


async def test_drain_writes_the_rows_that_wait(cfg):
    gw = build_gateway(cfg, store=MemoryStore(), state=MemoryState())
    left = flaky(gw.store, 1)
    row = ledger_row(actual_cost=1.0)
    assert not await gw.ledger_queue.write(row)  # the first retry is a second away
    assert len(gw.ledger_queue) == 1 and left["n"] == 0
    await gw.drain()
    assert [str(r["id"]) for r in await gw.store.recent(10)] == [str(row["id"])]
    assert len(gw.ledger_queue) == 0


async def test_rows_that_cant_be_written_at_shutdown_are_counted_as_lost(cfg, caplog, monkeypatch):
    monkeypatch.setattr(LedgerQueue, "DRAIN_SECONDS", 0.6)  # long enough for a second attempt
    gw = build_gateway(cfg, store=MemoryStore(), state=MemoryState())
    flaky(gw.store, 10**6)
    await gw.ledger_queue.write(ledger_row(actual_cost=1.0))
    await gw.drain()
    assert gw.metrics.counters[DROPPED][(("reason", "shutdown"),)] == 1
    assert "is lost (shutdown)" in caplog.text


async def test_the_queue_is_bounded_and_a_refused_row_is_not_retried(cfg, monkeypatch):
    gw = build_gateway(cfg, store=MemoryStore(), state=MemoryState())
    monkeypatch.setattr(LedgerQueue, "MAX_ROWS", 2)
    flaky(gw.store, 10**6)
    for _ in range(3):
        await gw.ledger_queue.write(ledger_row())
    assert len(gw.ledger_queue) == 2
    assert gw.metrics.counters[DROPPED][(("reason", "full"),)] == 1
    gw.ledger_queue.rows.clear()
    gw.store.record = MemoryStore().record
    flaky(gw.store, 10**6, ValueError("a value Postgres can't hold"))
    await gw.ledger_queue.write(ledger_row())
    assert len(gw.ledger_queue) == 0
    assert gw.metrics.counters[DROPPED][(("reason", "refused"),)] == 1
    await gw.drain()


async def test_writing_a_row_twice_keeps_one(store):
    """The retry may follow a write that did land (its answer was lost): the ledger keeps one row per request."""
    row = ledger_row(actual_cost=2.0)
    await store.record(row)
    if store.kind == "postgres":
        await store.record(row)
    assert len(await store.recent(10)) == 1


async def test_reconcile_leaves_the_counters_alone_while_ledger_rows_wait(cfg):
    """The row's cost is in the counters and not yet in the ledger. Without the hold the worker would take it out after
    two cycles, and the budget would forget a real request until the row landed and two more cycles passed."""
    store, state = MemoryStore(), MemoryState()
    gw = build_gateway(cfg, store=store, state=state)
    key = f"{_month_key()}:user:alice"
    await state.seed_spend(key, 0.0)
    await state.record_request(None, None, [key], 1.5)  # the request's cost is counted
    flaky(store, 1)
    await gw.ledger_queue.write(ledger_row(user_id="alice", actual_cost=1.5))  # its row waits
    assert await state.get_json(counters.HOLD)
    for _ in range(3):
        assert await counters.reconcile(store, state, cfg, settle=0) == {}
        await release(state, counters.LOCK)
    assert await state.get_spend(key) == pytest.approx(1.5)
    await gw.drain()  # the row lands
    await state.set_json(counters.HOLD, None, 1)
    assert await counters.reconcile(store, state, cfg, settle=0) == {}
    await release(state, counters.LOCK)
    assert await state.get_spend(key) == pytest.approx(1.5)

    # Without a hold (the gateway died with the row): the ledger is the truth, and the counter comes down to it.
    await state.record_request(None, None, [key], 0.5)
    assert await counters.reconcile(store, state, cfg, settle=0) == {}
    await release(state, counters.LOCK)
    assert await counters.reconcile(store, state, cfg, settle=0) == {key: pytest.approx(-0.5)}


# ------------------------------------------------------------------ every row goes through the queue


async def test_an_embedding_row_whose_write_fails_is_written_again(client, gateway, monkeypatch):
    """Embeddings wrote their row straight to the store: a failed write lost it, with its cost left in the counters for
    the reconcile to take out again."""
    monkeypatch.setattr(LedgerQueue, "FIRST_PAUSE", 0.01)
    flaky(gateway.store, 1)
    r = await client.post("/v1/embeddings", json={"model": "embed-small", "input": "word " * 4000}, headers=auth(TEST_KEY))
    assert r.status_code == 200
    for _ in range(300):
        if await gateway.store.recent(10) and not len(gateway.ledger_queue):
            break
        await asyncio.sleep(0.01)
    rows = await gateway.store.recent(10)
    assert len(rows) == 1 and rows[0]["client_format"] == "embeddings" and rows[0]["actual_cost"] > 0
    assert await gateway.state.get_spend(f"{_month_key()}:user:alice") == pytest.approx(float(rows[0]["actual_cost"]))
    assert gateway.metrics.counters[RETRIED][()] == 1 and DROPPED not in gateway.metrics.counters


async def test_a_media_row_and_a_cache_hits_row_wait_when_the_write_fails(monkeypatch):
    """A rerank request (media.py), then the same request again from the response cache, and a chat request's cache hit:
    with the store down each row waits in the queue, and all of them land when it's back."""
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"]["mock-voyage"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0, "base_url": "https://api.voyageai.com/v1"}
    raw["models"]["voyager"] = {"kind": "rerank", "routes": [{"backend": "mock-voyage", "model": "rerank-3", "price": {"input": 0.05}}]}
    raw["teams"]["default"]["response_cache"] = {"enabled": True}
    gw = build_gateway(build_config(raw, quiet=True), store=MemoryStore(), state=MemoryState())
    rerank = {"model": "voyager", "query": "capital of France", "documents": ["Paris is the capital of France.", "Berlin."]}
    chat = {"model": "small", "messages": HI, "temperature": 0}
    app = create_app(gateway=gw)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.post("/v1/chat/completions", json=chat, headers=auth())).status_code == 200  # kept for the next one
        await gw.drain()
        flaky(gw.store, 10**6)
        first = await c.post("/v1/rerank", json=rerank, headers=auth())
        await asyncio.sleep(0.05)  # its answer is kept in the cache meanwhile
        again = await c.post("/v1/rerank", json=rerank, headers=auth())
        hit = await c.post("/v1/chat/completions", json=chat, headers=auth())
        assert first.status_code == again.status_code == hit.status_code == 200, (first.text, again.text, hit.text)
        assert again.headers["x-meritorder-backend"] == hit.headers["x-meritorder-backend"] == "response-cache"
        for _ in range(100):
            if len(gw.ledger_queue) == 3:
                break
            await asyncio.sleep(0.01)
    assert sorted(r["backend"] for r in gw.ledger_queue.rows) == ["mock-voyage", "response-cache", "response-cache"]
    assert len(await gw.store.recent(10)) == 1
    gw.store.record = MemoryStore.record.__get__(gw.store)  # the store is back
    await gw.drain()
    assert len(await gw.store.recent(10)) == 4 and len(gw.ledger_queue) == 0
    assert DROPPED not in gw.metrics.counters


def test_nothing_but_the_queue_writes_a_ledger_row():
    """A row written with ``store.record`` directly is lost when the write fails. Every writer goes through
    ``ledger_queue.write`` (the batch worker and the importers write through the store's own batch methods)."""
    src = Path(__file__).resolve().parents[1] / "src" / "meritorder"
    direct = [f"{path.relative_to(src)}:{n}" for path in sorted(src.rglob("*.py")) if path.name != "ledgerqueue.py"
              for n, line in enumerate(path.read_text().splitlines(), 1) if re.search(r"\bstore\.record\b", line)]
    assert direct == []


# ------------------------------------------------------------------ a write that hangs, a row that keeps failing


async def test_a_write_that_hangs_is_given_up_and_the_row_kept(cfg, monkeypatch):
    monkeypatch.setattr(LedgerQueue, "WRITE_SECONDS", 0.05)
    monkeypatch.setattr(LedgerQueue, "FIRST_PAUSE", 0.01)
    gw = build_gateway(cfg, store=MemoryStore(), state=MemoryState())
    real, hang = gw.store.record, {"on": True}

    async def record(row):
        if hang["on"]:
            await asyncio.sleep(3600)  # a connection that died without saying so
        await real(row)

    gw.store.record = record
    row = ledger_row(actual_cost=1.0)
    assert await asyncio.wait_for(gw.ledger_queue.write(row), 2) is False  # it came back, and the row waits
    assert len(gw.ledger_queue) == 1
    hang["on"] = False
    for _ in range(300):
        if not len(gw.ledger_queue):
            break
        await asyncio.sleep(0.01)
    assert [str(r["id"]) for r in await gw.store.recent(10)] == [str(row["id"])]
    await gw.drain()


async def test_a_shutdown_does_not_wait_for_a_write_that_hangs(cfg, monkeypatch):
    """flush() looked at its deadline only between passes: one hung write held the shutdown until the process was killed,
    and the rows behind it were never tried."""
    monkeypatch.setattr(LedgerQueue, "WRITE_SECONDS", 0.05)
    monkeypatch.setattr(LedgerQueue, "DRAIN_SECONDS", 0.3)
    gw = build_gateway(cfg, store=MemoryStore(), state=MemoryState())
    flaky(gw.store, 2)
    for _ in range(2):
        await gw.ledger_queue.write(ledger_row(actual_cost=1.0))

    async def record(row):
        await asyncio.sleep(3600)

    gw.store.record = record
    t0 = time.monotonic()
    await asyncio.wait_for(gw.drain(), 5)
    assert time.monotonic() - t0 < 2
    assert gw.metrics.counters[DROPPED][(("reason", "shutdown"),)] == 2


async def test_a_row_that_keeps_failing_does_not_hold_up_the_rows_behind_it(cfg, monkeypatch, caplog):
    """A row the store fails on for a reason that isn't a refusal (not a DataError: a trigger, a bug) stayed at the head
    of the queue for ever, and every row behind it waited with it. Now the next row is tried, the bad one goes behind the
    others, and after MAX_STRIKES failures while other rows were written it's dropped and counted."""
    monkeypatch.setattr(LedgerQueue, "MAX_STRIKES", 3)
    gw = build_gateway(cfg, store=MemoryStore(), state=MemoryState())
    queue = gw.ledger_queue
    bad, good = ledger_row(actual_cost=1.0), ledger_row(actual_cost=2.0)
    real, down = gw.store.record, {"on": True}

    async def record(row):
        if down["on"] or row["id"] == bad["id"]:
            raise RuntimeError("the store failed")
        await real(row)

    gw.store.record = record
    await queue.write(bad)
    await queue.write(good)
    assert len(queue) == 2
    for _ in range(20):  # the store is down: nothing is written, and no row is counted against however long it lasts
        assert not await queue._pass()
    assert len(queue) == 2 and DROPPED not in gw.metrics.counters
    down["on"] = False
    assert not await queue._pass()  # the row behind the bad one is written; the bad one waits
    assert [str(r["id"]) for r in await gw.store.recent(10)] == [str(good["id"])]
    assert len(queue) == 1 and DROPPED not in gw.metrics.counters
    for n in range(3):  # each time other rows are being written and this one fails again counts against it
        assert len(queue) == 1, n
        assert await queue.write(ledger_row())
        await queue._pass()
    assert len(queue) == 0
    assert gw.metrics.counters[DROPPED] == {(("reason", "failed"),): 1}
    assert "is lost (failed)" in caplog.text
    assert len(await gw.store.recent(10)) == 4
    await gw.drain()
