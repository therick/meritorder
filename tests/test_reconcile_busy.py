"""The worker's spend reconcile on counters that never sit still (counters.py): a counter behind the ledger is corrected
though requests finish every cycle, in-flight requests aren't taken for a difference, and a pass longer than its lease
keeps the lease."""

from __future__ import annotations

import random

import pytest
from conftest import ledger_row

from meritorder import counters
from meritorder.app import build_gateway
from meritorder.auth import Principal
from meritorder.proxy import _month_key
from meritorder.state import MemoryState, release
from meritorder.store import MemoryStore, month_start


async def behind_by_six(cfg):
    """A gateway whose counters came back from a Redis snapshot $6 behind the ledger."""
    store, state = MemoryStore(), MemoryState()
    gw = build_gateway(cfg, store=store, state=state)
    p = Principal("alice", "default")
    await store.record(ledger_row(user_id="alice", actual_cost=6.0))
    await gw.admit(p, cfg.team("default"), 10)
    snapshot = dict(state._spend)
    for _ in range(3):
        await store.record(ledger_row(user_id="alice", actual_cost=2.0))
        await state.record_request(None, None, gw.spend_keys(p), 2.0)
    state._spend = snapshot
    return store, state, gw, p


async def test_a_busy_counter_behind_the_ledger_is_corrected(cfg):
    """The auditors' case: a request completes (counter and row) between the worker listing the counters and summing the
    ledger, every cycle, and another between the counter's read and the sum. The difference used to move every cycle,
    so it was never 'the same twice' and the counter stayed $6 behind for good."""
    store, state, gw, p = await behind_by_six(cfg)
    month, rng = _month_key(), random.Random(1)

    async def one_request():
        cost = round(rng.uniform(0.001, 0.05), 6)
        await state.record_request(None, None, gw.spend_keys(p), cost)
        await store.record(ledger_row(user_id="alice", actual_cost=cost))

    listed, summed, summed_all = state.spend_counters, store.spend_since, store.spend_all_since

    async def spend_counters(prefix):
        out = await listed(prefix)
        await one_request()
        return out

    async def spend_since(field, value, since):
        await one_request()
        return await summed(field, value, since)

    async def spend_all_since(since):
        await one_request()
        return await summed_all(since)

    state.spend_counters, store.spend_since, store.spend_all_since = spend_counters, spend_since, spend_all_since
    fixed: dict[str, float] = {}
    for _ in range(3):
        for k, v in (await counters.reconcile(store, state, cfg, settle=0)).items():
            fixed[k] = fixed.get(k, 0.0) + v
        await release(state, counters.LOCK)
    assert fixed == {f"{month}:{k}": pytest.approx(6.0) for k in ("org:all", "team:default", "user:alice")}
    assert await state.get_spend(f"{month}:org:all") == pytest.approx(await summed_all(month_start()))
    assert await state.get_spend(f"{month}:user:alice") == pytest.approx(await summed("user_id", "alice", month_start()))


async def test_requests_between_their_counter_and_their_row_are_not_a_difference(cfg):
    """A busy counter always has a request or two counted whose rows aren't written yet. Different ones each cycle: the
    counter looks ahead every time, but nothing is wrong, and nothing is corrected."""
    store, state = MemoryStore(), MemoryState()
    key = f"{_month_key()}:user:bob"
    await state.seed_spend(key, 0.0)
    pending: list[float] = []
    summed = store.spend_since

    async def spend_since(field, value, since):
        for cost in pending:  # the rows of the requests counted before the last sum land
            await store.record(ledger_row(user_id="bob", actual_cost=cost))
        pending.clear()
        return await summed(field, value, since)

    store.spend_since = spend_since
    for i in range(6):
        cost = 0.01 * (i + 1)
        await state.record_request(None, None, [key], cost)  # counted; its row is a moment away
        pending.append(cost)
        assert await counters.reconcile(store, state, cfg, settle=0.01) == {}
        await release(state, counters.LOCK)
    assert await state.get_spend(key) == pytest.approx(sum(0.01 * (i + 1) for i in range(6)))


async def test_a_correction_is_the_part_every_cycle_agrees_on(cfg):
    """$6 behind, with a request in flight (counted, its row not written) at each look: the smaller difference is applied,
    never more than the counter was behind, and the next cycles find what's left."""
    store, state, gw, p = await behind_by_six(cfg)
    key = f"{_month_key()}:user:alice"
    for inflight in (0.5, 0.2):
        await state.adjust_spend([key], inflight)
        fixed = await counters.reconcile(store, state, cfg, settle=0)
        await release(state, counters.LOCK)
        await store.record(ledger_row(user_id="alice", actual_cost=inflight))
    assert fixed[key] == pytest.approx(5.5)  # the smaller of 5.5 and 5.8
    assert await state.get_spend(key) == pytest.approx(12.7 - 0.5)
    for _ in range(2):
        fixed = await counters.reconcile(store, state, cfg, settle=0)
        await release(state, counters.LOCK)
    assert fixed[key] == pytest.approx(0.5)
    assert await state.get_spend(key) == pytest.approx(12.7)


async def test_a_long_pass_keeps_its_lease_and_a_lost_lease_stops_it(cfg):
    """The sums of a large month can outlast one lease. The pass extends it as it goes, so a second worker can't start
    and apply the same correction; and if the lease is lost all the same, the pass stops before correcting anything."""
    store, state, gw, p = await behind_by_six(cfg)
    month = _month_key()
    assert await counters.reconcile(store, state, cfg, settle=0) == {}
    await release(state, counters.LOCK)

    seen_lease: list[float] = []
    summed = store.spend_since

    async def slow_sum(field, value, since):
        seen_lease.append(state._kv[counters.LOCK][1])
        state._kv[counters.LOCK] = (state._kv[counters.LOCK][0], state._kv[counters.LOCK][1] - 40)  # 40 s pass by
        assert await counters.reconcile(store, state, cfg, settle=0) == {}  # a second worker: the lease is held
        return await summed(field, value, since)

    store.spend_since = slow_sum
    fixed = await counters.reconcile(store, state, cfg, lease_seconds=45, settle=0)
    assert set(fixed) == {f"{month}:{k}" for k in ("org:all", "team:default", "user:alice")}
    assert await state.get_spend(f"{month}:user:alice") == pytest.approx(12.0)  # corrected once
    assert len(seen_lease) >= 2

    # The lease taken by another worker mid-pass (this one stalled past it): nothing more is corrected by this one.
    store2, state2, gw2, p2 = await behind_by_six(cfg)
    assert await counters.reconcile(store2, state2, cfg, settle=0) == {}
    await release(state2, counters.LOCK)
    summed2 = store2.spend_all_since

    async def stolen(since):
        await state2.set_json(counters.LOCK, "another-worker", 45)
        return await summed2(since)

    store2.spend_all_since = stolen
    assert await counters.reconcile(store2, state2, cfg, settle=0) == {}
    assert await state2.get_spend(f"{month}:org:all") == pytest.approx(6.0)
