"""The ClickHouse copy on a replicated cluster (reporting.clickhouse.cluster, decision 115), against real servers: the schema
on every replica, queries sent to a different replica each time (as a load balancer does), a replica down and back, a
replica added later, and the clusters and databases it refuses.

Not in CI (it needs a cluster of its own). It stops and starts ch2, so point it at nothing but its own compose file:

    docker compose -f tests/clickhouse-cluster/compose.yaml up -d
    MERITORDER_TEST_CLICKHOUSE_CLUSTER=1 uv run python -m pytest tests/test_clickhouse_cluster_live.py
    docker compose -f tests/clickhouse-cluster/compose.yaml down -v
"""

from __future__ import annotations

import asyncio
import itertools
import os
import pathlib
import subprocess
import uuid
from datetime import timedelta

import asyncpg
import httpx
import pytest
from test_clickhouse_live import NOW, same, seeded_rows, sorted_rows

from meritorder.clickhouse import CREATED, STATE_KEY, ClickHouse, ClickHouseError, Copier, Ledger, Reporting, floor_hour
from meritorder.config import ClickHouseConfig
from meritorder.store import PostgresStore, collect_answers, complete_row

pytestmark = pytest.mark.skipif(not os.environ.get("MERITORDER_TEST_CLICKHOUSE_CLUSTER"),
                                reason="set MERITORDER_TEST_CLICKHOUSE_CLUSTER, with tests/clickhouse-cluster/compose.yaml running")
COMPOSE = pathlib.Path(__file__).parent / "clickhouse-cluster" / "compose.yaml"
DSN = "postgresql://postgres:ci@127.0.0.1:18134/postgres"
PORTS = {"ch1": 18131, "ch2": 18132, "ch3": 18133}
START, END = (NOW - timedelta(days=41)).replace(hour=0, minute=0, second=0, microsecond=0), NOW + timedelta(days=1)


class Balancer(httpx.AsyncBaseTransport):
    """A load balancer with no memory: each request goes to the next replica that's in use."""

    def __init__(self, *names: str):
        self.inner = httpx.AsyncHTTPTransport()
        self.use(*names)

    def use(self, *names: str) -> None:
        self.names = itertools.cycle(names)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_with(host="127.0.0.1", port=PORTS[next(self.names)])
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        pass  # shared by every client of a test


def config(cluster: str | None = "pair", database: str | None = None, **kw) -> ClickHouseConfig:
    return ClickHouseConfig(url="http://balancer:8123", database=database or f"motest_{uuid.uuid4().hex[:10]}", cluster=cluster, user="ci",
                            auth={"value_env": "MO_TEST_CLUSTER_PASSWORD"}, timeout_seconds=15, **kw)


def use(pg: PostgresStore, cfg: ClickHouseConfig, lb: Balancer) -> Reporting:
    pg.clickhouse = Reporting(cfg, pg, transport=lb)
    return pg.clickhouse


async def on(server: str, sql: str) -> list[dict]:
    ch = ClickHouse(config(None), transport=Balancer(server))
    try:
        return await ch.query(sql)
    finally:
        await ch.close()


async def run_on(server: str, sql: str, **settings) -> None:
    await ClickHouse(config(None), transport=Balancer(server)).command(sql, settings=settings)


async def counts(server: str, db: str) -> tuple[int, int, int]:
    r = (await on(server, f"SELECT count() AS n, uniqExact(id) AS u, (SELECT sum(requests) FROM {db}.usage_hourly) AS roll FROM {db}.requests"))[0]
    return int(r["n"]), int(r["u"]), int(r["roll"])


def compose(*args: str) -> None:
    subprocess.run(["docker", "compose", "-f", str(COMPOSE), *args], check=True, capture_output=True)


async def until(check, seconds: float = 60):
    """The first true answer; what a server that's starting up refuses doesn't count."""
    for _ in range(int(seconds * 2)):
        try:
            if got := await check():
                return got
        except ClickHouseError:
            pass
        await asyncio.sleep(0.5)
    raise AssertionError("timed out")


@pytest.fixture(autouse=True)
def password(monkeypatch):
    monkeypatch.setenv("MO_TEST_CLUSTER_PASSWORD", "ci")


@pytest.fixture
async def pg():
    """A ledger in a new Postgres database, so this never empties one that something else uses."""
    name = f"motest_{uuid.uuid4().hex[:10]}"
    admin = await asyncpg.connect(DSN)
    await admin.execute(f"CREATE DATABASE {name}")
    store = PostgresStore(DSN.rsplit("/", 1)[0] + "/" + name)
    await store.init()
    await store.migrate()
    yield store
    dbs = {store.clickhouse.cfg.database} if store.clickhouse else set()
    await store.close()
    await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
    await admin.close()
    for db in dbs:
        for server in PORTS:
            await run_on(server, f"DROP DATABASE IF EXISTS {db} SYNC")


async def seed(pg, rows) -> None:
    for r in rows:
        await pg.record(r)
    await pg.rollup(full=True)


def row(minutes_ago: float) -> dict:
    return complete_row({"id": uuid.uuid4(), "ts": NOW - timedelta(minutes=minutes_ago), "user_id": "alice", "team": "default",
                         "backend": "mock-openai", "status": 200, "actual_cost": 0.5})


async def test_replicated_tables_give_every_replica_the_same_reports(pg):
    rows = seeded_rows(150)
    await seed(pg, rows)
    lb = Balancer("ch1", "ch2")
    rep = use(pg, config(ttl_days=400), lb)
    db = rep.cfg.database
    copier = Copier(pg, rep)
    res, note = await copier.backfill(START, END)
    assert res.copied == 150 and not res.repaired and not res.ahead and note is None
    for server in ("ch1", "ch2"):
        tables = {r["name"]: r["engine_full"] or r["engine"] for r in await on(
            server, f"SELECT name, engine, engine_full FROM system.tables WHERE database = '{db}'")}
        assert tables["requests"].startswith(f"ReplicatedMergeTree('/clickhouse/tables/{{shard}}/{db}/requests', '{{replica}}')")
        assert "TTL" in tables["requests"]
        assert tables["usage_hourly"].startswith("ReplicatedSummingMergeTree(") and rep.ledger.mv_name() in tables
        assert await counts(server, db) == (150, 150, 150)
    assert (await on("ch1", f"SELECT total_replicas AS n FROM system.replicas WHERE database = '{db}' AND table = 'requests'")) == [{"n": 2}]
    # Every query to the other replica than the last: nothing looks missing, so nothing is sent twice.
    for _ in range(3):
        assert (await copier.run_once()).copied == 0
    pg.clickhouse, ledger = None, rep.ledger
    problems = []
    for group_by in ("team", "model", "day", "tag:project"):
        for days in (2, 31):
            start, end = NOW - timedelta(days=days), NOW + timedelta(hours=1)
            want = await pg.summary(start, end, group_by)
            for _ in range(2):
                problems += same(await ledger.summary(start, end, group_by), want, f"{group_by} {days}d")
    want = [r async for r in pg.export_rows(START, END)]
    problems += same([str(r) for r in sorted_rows([r async for r in ledger.export_rows(START, END)])], [str(r) for r in sorted_rows(want)])
    assert not problems, problems[:5]
    pg.clickhouse = rep
    # The schema again, from a process that hasn't seen it: nothing to do. Then a changed TTL reaches both.
    assert await use(pg, rep.cfg, lb).ensure_schema() == []
    assert await use(pg, config(database=db), lb).ensure_schema() == ["requests keeps everything"]

    async def no_ttl():
        tables = [await on(s, f"SELECT engine_full AS e FROM system.tables WHERE database = '{db}' AND name = 'requests'") for s in ("ch1", "ch2")]
        return all("TTL" not in t[0]["e"] for t in tables)

    await until(no_ttl, 10)


async def test_a_duplicate_is_repaired_and_a_changed_rollup_and_column_reach_every_replica(pg, monkeypatch):
    from meritorder import clickhouse as chm

    rows = [row(m) for m in range(1, 41)]
    await seed(pg, rows)
    lb = Balancer("ch1", "ch2")
    rep = use(pg, config(), lb)
    db, copier = rep.cfg.database, Copier(pg, rep)
    await copier.run_once()
    await rep.ledger.insert([rows[0]])  # an insert that timed out but landed, sent again
    assert (await counts("ch1", db))[:2] == (41, 40)
    assert len((await copier.run_once()).repaired) == 1

    async def repaired():
        return [await counts(s, db) for s in ("ch1", "ch2")] == [(40, 40, 40)] * 2

    await until(repaired, 10)
    # An older schema: a view with another query, and a column the ledger got since.
    old = rep.ledger.mv_name()
    await run_on("ch1", f"DROP VIEW {db}.{old} ON CLUSTER pair SYNC")
    await run_on("ch1", f"ALTER TABLE {db}.requests DROP COLUMN units", alter_sync=2)
    with monkeypatch.context() as m:
        m.setattr(chm, "SUM_FIELDS", ["actual_cost"])
        stale = rep.ledger.mv_name()
        await rep.ledger._ddl(f"CREATE MATERIALIZED VIEW {db}.{stale} ON CLUSTER pair TO {db}.usage_hourly AS {rep.ledger.mv_select()}")

    async def migrated():
        done.extend(await use(pg, rep.cfg, lb).ensure_schema())
        return True

    done: list[str] = []
    await until(migrated, 10)
    assert {"added requests.units", f"dropped {stale}", f"created {old}"} <= set(done)
    for server in ("ch1", "ch2"):
        views = await on(server, f"SELECT name FROM system.tables WHERE database = '{db}' AND name LIKE 'usage_hourly_mv%'")
        assert [v["name"] for v in views] == [old]


async def test_a_backfill_and_the_worker_at_once_copy_every_row_once(pg):
    """Majority writes to a table are refused while another one waits: the copies take turns."""
    await seed(pg, seeded_rows(80) + [row(m) for m in range(1, 170)])
    lb = Balancer("ch1", "ch2")
    a, b = use(pg, config(batch_rows=20), lb), None
    await a.ensure_schema()
    b = Reporting(a.cfg, pg, transport=lb)

    async def worker():
        for _ in range(6):
            await Copier(pg, b).run_once()

    await asyncio.gather(Copier(pg, a).backfill(START, END), worker())
    await Copier(pg, a).backfill(START, END)
    assert [await counts(s, a.cfg.database) for s in ("ch1", "ch2")] == [(249, 249, 249)] * 2


async def test_a_replica_down_stops_a_pair_and_not_a_trio(pg):
    """Two of three is a majority; one of two isn't. Either way no row is lost or sent twice, and reports still answer."""
    first = row(5)
    await seed(pg, [*seeded_rows(60), first])
    lb = Balancer("ch1", "ch2", "ch3")
    trio = use(pg, config("trio"), lb)
    db, copier = trio.cfg.database, Copier(pg, trio)
    await copier.backfill(START, END)
    pair = Reporting(config("pair"), pg, transport=Balancer("ch1"))
    await pair.ledger.migrate()
    try:
        compose("stop", "ch2")
        lb.use("ch1", "ch3")
        await until(lambda: _active(db, 2))
        await pg.record(row(3))
        assert (await copier.run_once()).copied == 1  # and no DDL is needed for it
        assert await use(pg, trio.cfg, lb).ensure_schema() == []
        # A repair deletes the hour on the replicas that are up.
        await trio.ledger.insert([first])
        assert len((await Copier(pg, trio).backfill(START, END))[0].repaired) == 1
        with pytest.raises(ClickHouseError, match="285|quorum"):
            await pair.ledger.insert([row(1)])
        with pytest.raises(ClickHouseError, match="1 of 2 servers answer"):  # a first setup needs every server
            await Reporting(config("pair"), pg, transport=Balancer("ch1")).ledger.migrate()
    finally:
        compose("start", "ch2")
        lb.use("ch1", "ch2", "ch3")

    async def caught_up():
        return [await counts(s, db) for s in PORTS] == [(62, 62, 62)] * 3

    await until(caught_up)
    copier = Copier(pg, trio)
    assert (await copier.backfill(START, END))[0].copied == 0
    for server in PORTS:
        await run_on(server, f"DROP DATABASE IF EXISTS {pair.cfg.database} SYNC")


async def _active(db: str, n: int) -> bool:
    r = await on("ch1", f"SELECT active_replicas AS n FROM system.replicas WHERE database = '{db}' AND table = 'requests'")
    return r[0]["n"] == n


async def test_a_lagging_replica_refuses_rather_than_answering_short(pg):
    await seed(pg, seeded_rows(40))
    lb = Balancer("ch1", "ch3")
    rep = use(pg, config("trio"), lb)
    db, copier = rep.cfg.database, Copier(pg, rep)
    await copier.backfill(START, END)
    await copier.run_once()
    await until(lambda: _active(db, 3))
    for table in ("requests", "usage_hourly"):
        await run_on("ch2", f"SYSTEM STOP FETCHES {db}.{table}")
    await pg.record(row(2))
    await pg.rollup(full=True)
    assert (await copier.run_once()).copied == 1
    assert (await counts("ch2", db))[0] == 40  # it answers short to a plain query
    lb.use("ch2")
    with pytest.raises(ClickHouseError, match="289|quorum"):
        await copier.run_once()  # the copy doesn't send the row again
    rep.failed_at = -1e9
    seen = collect_answers()
    total = await pg.summary(NOW - timedelta(days=45), NOW + timedelta(hours=1), "none")
    assert seen == {"postgres"} and total[0]["requests"] == 41
    for table in ("requests", "usage_hourly"):
        await run_on("ch2", f"SYSTEM START FETCHES {db}.{table}")

    async def copied():
        return (await copier.run_once()).copied == 0

    await until(copied, 30)
    assert await counts("ch2", db) == (41, 41, 41)


def hour_of_rows(hours_ago: int = 5) -> list[dict]:
    hour = floor_hour(NOW - timedelta(hours=hours_ago))
    return [{**row(0), "ts": hour + timedelta(minutes=m), "tags": {"task": f"t{m}"}} for m in range(10)]


async def test_a_replica_with_a_delete_to_apply_refuses_rather_than_counting_an_hour_twice(pg):
    """A repair deletes the hour and sends it again. A replica can have the new rows while the delete of the old ones still
    waits there: ClickHouse's own consistency setting lets it answer, with both."""
    rows = hour_of_rows()
    await seed(pg, rows)
    lb = Balancer("ch1")
    rep = use(pg, config("trio"), lb)
    db, copier = rep.cfg.database, Copier(pg, rep)
    await copier.backfill(START, END)
    await copier.run_once()
    await rep.ledger.insert(rows[:1])
    await until(lambda: _has(db, "ch2", 11))
    for table in ("requests", "usage_hourly"):
        await run_on("ch2", f"SYSTEM STOP MERGES {db}.{table}")  # deletes are applied by the same threads
    assert len((await copier.backfill(START, END))[0].repaired) == 1
    await until(lambda: _has(db, "ch2", 21))  # what a plain query there counts: the old rows and the new
    lb.use("ch2")
    hour = floor_hour(rows[0]["ts"])
    for query in (rep.ledger.minute_counts(hour, hour + timedelta(hours=1)), rep.ledger.hour_rollups(hour, hour + timedelta(hours=1)),
                  rep.ledger.summary(START, END, "team"), rep.ledger.summary(START, END, "tag:project"), collect(rep.ledger.export_rows(START, END)),
                  rep.ledger.demand_by_hour(START), rep.ledger.ledger_costs(START, END, ["mock-openai"]), rep.ledger.work_tasks(START, END, 3, 8),
                  rep.ledger.ids_in(hour, hour + timedelta(hours=1), [hour])):
        with pytest.raises(ClickHouseError, match="still has a delete from (requests|usage_hourly) to apply"):
            await query
    with pytest.raises(ClickHouseError, match="still has a delete"):
        await copier.backfill(START, END)  # the copy doesn't repair the hour once more
    rep.failed_at = -1e9
    seen = collect_answers()
    total = await pg.summary(NOW - timedelta(days=30), NOW + timedelta(hours=1), "none")
    assert seen == {"postgres"} and total[0]["requests"] == 10
    lb.use("ch1", "ch3")  # the others answer
    assert (await copier.backfill(START, END))[0].repaired == []
    for table in ("requests", "usage_hourly"):
        await run_on("ch2", f"SYSTEM START MERGES {db}.{table}")
    await until(lambda: _has(db, "ch2", 10))
    lb.use("ch2")

    async def answers():
        return (await rep.ledger.summary(START, END, "none"))[0]["requests"] == 10

    await until(answers, 30)


async def test_no_replica_counts_an_hour_twice_while_it_is_repaired_or_after_it_was_down(pg):
    """Every replica is asked all the time, through repairs and through a repair that one of them was down for. It may refuse,
    or not have the hour for a moment (deleted, not sent yet); it never counts a row twice."""
    rows = hour_of_rows()
    await seed(pg, rows)
    rep = use(pg, config("trio"), Balancer("ch1", "ch3"))
    db, copier = rep.cfg.database, Copier(pg, rep)
    await copier.backfill(START, END)
    hour = floor_hour(rows[0]["ts"])
    wrong, answered, stop = [], dict.fromkeys(PORTS, 0), asyncio.Event()

    async def ask(server: str):
        ledger = Ledger(ClickHouse(rep.cfg, transport=Balancer(server)), rep.cfg)
        while not stop.is_set():
            try:
                counted = sum(n for n, _ in (await ledger.minute_counts(hour, hour + timedelta(hours=1))).values())
                rolled = sum((await ledger.hour_rollups(hour, hour + timedelta(hours=1))).values())
            except ClickHouseError:
                await asyncio.sleep(0.01)
                continue
            answered[server] += 1
            if max(counted, rolled) > 10:
                wrong.append((server, counted, rolled))

    async def repair(batch: int = 10):
        await rep.ledger.delete_hour(hour)
        for i in range(0, 10, batch):
            await rep.ledger.insert(rows[i:i + batch])

    async def merges(what: str):
        for table in ("requests", "usage_hourly"):
            await run_on("ch2", f"SYSTEM {what} MERGES {db}.{table}")

    askers = [asyncio.create_task(ask(s)) for s in PORTS]
    try:
        for _ in range(5):
            await merges("STOP")  # ch2 gets the rows again before it applies the delete
            await repair()
            await asyncio.sleep(0.5)
            await merges("START")
            await asyncio.sleep(0.5)
        await repair(1)  # ten parts for ch2 to delete from when it's back
        compose("stop", "ch2")
        await until(lambda: _active(db, 2))
        for _ in range(3):
            await repair()
        before = answered["ch2"]
        compose("start", "ch2")

        async def back():
            return answered["ch2"] > before + 20

        await until(back, 90)
    finally:
        compose("start", "ch2")
        stop.set()
        await asyncio.gather(*askers)
    assert not wrong, (len(wrong), wrong[:5], answered)
    assert min(answered.values()) > 20, answered


async def _has(db: str, server: str, n: int) -> bool:
    return (await counts(server, db))[0] == n


async def collect(rows) -> list[dict]:
    return [r async for r in rows]


async def test_a_replica_added_later_gets_the_tables_and_the_rows(pg):
    await seed(pg, seeded_rows(50))
    lb = Balancer("ch1", "ch2")
    rep = use(pg, config("pair"), lb)
    db = rep.cfg.database
    await Copier(pg, rep).backfill(START, END)
    before = await pg.get_setting(STATE_KEY)
    # A column in another place than the ledger's order, as an upgrade leaves it.
    await run_on("ch1", f"ALTER TABLE {db}.requests MODIFY COLUMN units Float64 FIRST", alter_sync=2)
    lb.use("ch3", "ch1", "ch2")
    grown = use(pg, config("trio", db), lb)
    changes = await grown.ensure_schema()
    assert CREATED not in changes and "created the tables on every server of trio" in changes

    async def copied():
        return await counts("ch3", db) == (50, 50, 50)

    await until(copied, 30)
    assert (await pg.get_setting(STATE_KEY)) == before  # the copy's progress stands
    assert (await Copier(pg, grown).run_once()).copied == 0


async def test_what_it_refuses_is_left_alone(pg):
    lb = Balancer("ch1")
    for cluster, says in (("nope", "no cluster of that name"), ("shards", "has 2 shards")):
        with pytest.raises(ClickHouseError, match=says):
            await use(pg, config(cluster), lb).ensure_schema()
    rows = seeded_rows(30)
    await seed(pg, rows)
    plain = use(pg, config(None), lb)
    db = plain.cfg.database
    await Copier(pg, plain).backfill(START, END)
    replicated = use(pg, config("pair", db), lb)
    with pytest.raises(ClickHouseError, match=r"aren't replicated: requests on ch1:9000 \(MergeTree\), usage_hourly on ch1:9000 \(SummingMergeTree\)"):
        await replicated.ensure_schema()
    assert await counts("ch1", db) == (30, 30, 30)
    # The way over: a new database, backfilled from Postgres; the reports read Postgres until it's done.
    moved = use(pg, config("pair"), Balancer("ch1", "ch2"))
    assert CREATED in await moved.ensure_schema()
    assert (await pg.get_setting(STATE_KEY))["from"] is None
    assert (await Copier(pg, moved).backfill(START, END))[0].copied == 30
    assert await counts("ch2", moved.cfg.database) == (30, 30, 30) and await counts("ch1", db) == (30, 30, 30)
    await run_on("ch1", f"DROP DATABASE {db} SYNC")


async def test_a_database_that_replicates_schema_changes_itself_is_refused(pg):
    cfg = config("pair")
    await run_on("ch1", f"CREATE DATABASE {cfg.database} ENGINE = Replicated('/motest/{cfg.database}', '{{shard}}', '{{replica}}')",
                 allow_experimental_database_replicated=1)
    with pytest.raises(ClickHouseError, match="Replicated engine"):
        await use(pg, cfg, Balancer("ch1")).ensure_schema()
