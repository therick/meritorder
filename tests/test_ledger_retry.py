"""A ledger row whose write fails is kept and written again (ledgerqueue.py), not dropped: the request shows in reports,
and the worker's reconcile doesn't take its cost back out of the spend counters while it waits."""

from __future__ import annotations

import asyncio

import pytest
from conftest import TEST_KEY, auth, ledger_row

from meritorder import counters
from meritorder.app import build_gateway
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
