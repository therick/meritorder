"""Every hour with ledger rows reaches the hourly rollup: the hours a stopped worker missed, and the hours that got a row
long after its time (the gateway's retry queue after a Postgres outage). Before, each cycle recomputed the last 3 hours
and nothing else, so month reports stayed short for good."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from conftest import ledger_row

from meritorder.store import LATE_AFTER, LATE_READERS, LEDGER_FIELDS, ROLLUP_KEY, ROLLUP_RECHECK, PostgresStore, floor_hour

NOW = datetime(2026, 12, 7, 11, 5, tzinfo=UTC)


class Conn:
    """Enough of an asyncpg connection to see what the rollup asks Postgres (the tests on ``store`` below run it for real
    where CI has Postgres)."""

    def __init__(self, setting=None, newest=None, late=()):
        self.setting, self.newest, self.late = setting, newest, list(late)
        self.windows: list[tuple] = []
        self.sql: list[tuple] = []

    async def fetchval(self, sql, *args):
        if "FROM settings" in sql:
            return self.setting
        if "max(hour)" in sql:
            return self.newest
        if "min(ts)" in sql:
            return datetime(2026, 9, 20, tzinfo=UTC)
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        assert "ledger_late_hours" in sql
        return [{"hour": h, "marked_at": at} for reader, h, at in self.late if reader == args[0]]

    async def execute(self, sql, *args):
        self.sql.append((sql, args))
        if "INTO usage_hourly" in sql:
            self.windows.append(args)
            return "INSERT 0 2"
        if sql.startswith("DELETE FROM ledger_late_hours"):
            self.late = [m for m in self.late if not (m[0] == args[0] and (m[1], m[2]) in zip(args[1], args[2]))]
        if "INTO settings" in sql:
            self.setting = {**(self.setting or {}), **args[1]}
        return "OK"


def fake(conn: Conn) -> PostgresStore:
    store = PostgresStore("postgresql://unused")

    @asynccontextmanager
    async def acquire():
        yield conn

    store.pool = type("Pool", (), {"acquire": staticmethod(acquire)})()
    return store


async def test_each_cycle_recomputes_three_hours_before_the_last_one():
    conn = Conn(setting={"through": (NOW - timedelta(minutes=1)).isoformat()})
    assert await fake(conn).rollup(now=NOW) == 2
    assert [w[0] for w in conn.windows] == [datetime(2026, 12, 7, 8, tzinfo=UTC)]  # one statement: as cheap as it was
    assert conn.setting == {"through": NOW.isoformat()}


async def test_a_worker_back_after_ten_hours_recomputes_what_it_missed():
    conn = Conn(setting={"through": datetime(2026, 12, 7, 1, 0, tzinfo=UTC).isoformat()})
    await fake(conn).rollup(now=NOW)
    # From 3 hours before it stopped (a row written just after its last cycle may be that old), not from now - 3h.
    assert conn.windows[0][0] == datetime(2026, 12, 6, 22, tzinfo=UTC) and NOW - conn.windows[0][0] > timedelta(hours=10)
    assert conn.setting["through"] == NOW.isoformat()
    # Away for months: a month at a time, as the full rollup, and nothing left out between the statements.
    conn = Conn(setting={"through": datetime(2026, 9, 20, 12, tzinfo=UTC).isoformat()})
    await fake(conn).rollup(now=NOW)
    starts = [w[0] for w in conn.windows]
    assert starts == [datetime(2026, 9, 20, 9, tzinfo=UTC), datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC),
                      datetime(2026, 12, 1, tzinfo=UTC)]
    assert [w[1] for w in conn.windows[:-1]] == starts[1:] and conn.windows[-1][1].year == 9999


async def test_the_first_cycle_after_an_upgrade_starts_from_the_newest_hour_rolled_up():
    conn = Conn(newest=datetime(2026, 12, 7, 0, tzinfo=UTC))  # no setting yet; the worker last ran around midnight
    await fake(conn).rollup(now=NOW)
    assert conn.windows[0][0] == datetime(2026, 12, 6, 21, tzinfo=UTC)
    conn = Conn()  # an empty rollup table: everything, from the first row's month
    await fake(conn).rollup(now=NOW)
    assert conn.windows[0][0] == datetime(2026, 9, 1, tzinfo=UTC) and len(conn.windows) == 4


async def test_hours_that_got_a_row_late_are_recomputed_once():
    old, recent = datetime(2026, 12, 2, 4, tzinfo=UTC), datetime(2026, 12, 7, 9, tzinfo=UTC)
    conn = Conn(setting={"through": (NOW - timedelta(minutes=1)).isoformat()},
                late=[("rollup", old, NOW), ("rollup", recent, NOW), ("clickhouse", old, NOW)])
    store = fake(conn)
    await store.rollup(now=NOW)
    # The old hour on its own, then the usual window (which holds the recent one).
    assert conn.windows == [(old, old + timedelta(hours=1)), (datetime(2026, 12, 7, 8, tzinfo=UTC), conn.windows[1][1])]
    assert conn.late == []  # both readers' notes: nothing copies to ClickHouse here, so nobody else would clear them
    await store.rollup(now=NOW + timedelta(minutes=1))
    assert len(conn.windows) == 3  # the next cycle is back to one statement
    # With ClickHouse configured, its notes are the copy's to clear.
    conn = Conn(setting={"through": NOW.isoformat()}, late=[("clickhouse", old, NOW)])
    store = fake(conn)
    store.clickhouse = object()
    await store.rollup(now=NOW)
    assert conn.late == [("clickhouse", old, NOW)]


async def test_a_ledger_write_notes_a_late_rows_hour_in_the_same_statement():
    conn = Conn()
    await fake(conn).record(ledger_row())
    sql, args = conn.sql[-1]
    assert "INSERT INTO requests" in sql and "ON CONFLICT DO NOTHING RETURNING ts" in sql and "INTO ledger_late_hours" in sql
    assert args[len(LEDGER_FIELDS):] == (list(LATE_READERS), LATE_AFTER) and LATE_AFTER < ROLLUP_RECHECK


def postgres_only(store):
    if store.kind != "postgres":
        pytest.skip("the in-memory store has no rollup: every summary reads its rows")


async def month_cost(store) -> float:
    now = datetime.now(UTC)
    return sum(r["actual_cost"] for r in await store.summary(now - timedelta(days=30), now + timedelta(hours=1), "team"))


async def test_hours_missed_while_the_worker_was_down_reach_the_month_report(store):
    postgres_only(store)
    now = datetime.now(UTC)
    await store.record(ledger_row(team="eng", actual_cost=1.0, ts=now - timedelta(hours=14)))
    await store.rollup(now=now - timedelta(hours=13))  # the worker's last cycle before it stopped
    assert await month_cost(store) == 1.0
    for hours, cost in ((12, 2.0), (8, 4.0), (5, 8.0), (0, 16.0)):  # the gateways kept writing
        await store.record(ledger_row(team="eng", actual_cost=cost, ts=now - timedelta(hours=hours)))
    await store.clear_late_hours("rollup", await store.late_hours("rollup"))  # these rows weren't late, only old in this test
    await store.rollup()
    assert await month_cost(store) == 31.0
    assert datetime.fromisoformat((await store.get_setting(ROLLUP_KEY))["through"]) >= now
    await store.rollup()
    assert await month_cost(store) == 31.0  # again: the same sums


async def test_a_row_written_days_late_reaches_the_month_report(store):
    postgres_only(store)
    now = datetime.now(UTC)
    await store.record(ledger_row(team="eng", actual_cost=1.0, ts=now))
    await store.rollup()
    assert await store.late_hours("rollup") == []  # a row written on time notes nothing
    late = ledger_row(team="eng", actual_cost=2.0, ts=now - timedelta(days=2))  # the retry queue, after a long outage
    await store.record(late)
    hour = floor_hour(late["ts"])
    assert [h for h, _ in await store.late_hours("rollup")] == [hour] == [h for h, _ in await store.late_hours("clickhouse")]
    await store.rollup()
    assert await month_cost(store) == 3.0
    assert await store.late_hours("rollup") == [] == await store.late_hours("clickhouse")
    await store.record(late)  # written again (a retry whose first write had landed): no second row, nothing to redo
    assert await store.late_hours("rollup") == []
    await store.rollup()
    assert await month_cost(store) == 3.0


async def test_a_note_made_while_the_hour_was_being_recomputed_is_kept(store):
    postgres_only(store)
    hour = floor_hour(datetime.now(UTC) - timedelta(days=3))
    await store.mark_late_hour(hour)
    seen = await store.late_hours("rollup")
    await store.mark_late_hour(hour)  # another late row lands in the same hour before the reader is done
    await store.clear_late_hours("rollup", seen)
    assert [h for h, _ in await store.late_hours("rollup")] == [hour]
    await store.clear_late_hours("rollup", await store.late_hours("rollup"))
    assert await store.late_hours("rollup") == []
