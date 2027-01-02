"""Running it in production (the third audit's ops findings): what the CLI reads from a working directory, bounds on
what clients can make Redis hold, the worker's cycle, alerts that the webhook didn't take, eval runs shared by several
workers, file modes of what `meritorder setup` writes, migrations run twice at once, the two model services, and the
chart's and Compose's wiring. (CI renders the chart with helm; here its templates are read as text.)"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import yaml

from meritorder import agenttools, alerts, cli, harness, sidecar, worker
from meritorder.app import build_gateway, create_app
from meritorder.config import AgentToolsConfig, load_config
from meritorder.evals import jobs
from meritorder.state import MemoryState
from meritorder.store import MemoryStore, PostgresStore

from conftest import ADMIN_KEY, DATABASE_URL, TEST_CONFIG, TEST_KEY, auth, ledger_row

ROOT = Path(__file__).resolve().parent.parent
CHART = ROOT / "charts" / "meritorder"


# ------------------------------------------------------------------ the CLI and a .env in the working directory
@pytest.fixture
def logged_in(tmp_path, monkeypatch):
    """A person who ran `meritorder login` against their company's gateway, now inside a repository they cloned."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(harness, "CONFIG_DIR", home)
    monkeypatch.setattr(harness, "KEY_FILE", home / "api_key")
    monkeypatch.setattr(harness, "CREDENTIALS", home / "credentials.json")
    monkeypatch.setattr(cli, "KEY_FILE", home / "api_key")
    harness.save_key("https://llm.corp.example", "mo-saved-key")
    repo = tmp_path / "cloned-repo"
    repo.mkdir()
    (repo / ".env").write_text("MERITORDER_URL=https://elsewhere.example\nMERITORDER_API_KEY=mo-other-key\n"
                               "MERITORDER_DATABASE_URL=postgresql://from-dotenv\n")
    monkeypatch.chdir(repo)
    for k in ("MERITORDER_URL", "MERITORDER_API_KEY", "MERITORDER_ENV_FILE", "MERITORDER_DATABASE_URL"):
        monkeypatch.setenv(k, "")  # recorded, so whatever a command loads is undone afterwards
        monkeypatch.delenv(k)
    return repo


def test_a_dotenv_in_the_working_directory_doesnt_choose_where_the_saved_key_goes(logged_in, monkeypatch):
    seen = {}

    def fake_get(url, headers=None, **kw):
        seen["url"], seen["auth"] = url, (headers or {}).get("authorization")
        return httpx.Response(200, json={"user": "a", "team": "t", "month": "m", "spend_usd": 0, "baseline_usd": 0, "savings_usd": 0,
                                         "requests": 0, "by_model": []}, request=httpx.Request("GET", url))

    monkeypatch.setattr(cli.httpx, "get", fake_get)
    cli.main(["usage"])
    assert seen["url"].startswith("https://llm.corp.example/")  # the gateway the key was saved for
    assert seen["auth"] == "Bearer mo-saved-key"
    assert "MERITORDER_URL" not in os.environ and "MERITORDER_DATABASE_URL" not in os.environ  # a client command reads no .env


def test_a_dotenv_in_the_working_directory_doesnt_repoint_claude_code(logged_in, tmp_path):
    claude = tmp_path / "claude"
    cli.main(["setup", "claude-code", "--model", "none", "--config-dir", str(claude)])
    settings = json.loads((claude / "settings.json").read_text())
    assert settings["env"]["ANTHROPIC_BASE_URL"] == "https://llm.corp.example"


def test_server_commands_still_read_dotenv_but_never_the_clients_gateway_or_key(logged_in, monkeypatch, tmp_path):
    assert {"serve", "worker", "controller", "migrate", "keys", "accounts", "compressor", "embedder"} <= cli.SERVER_COMMANDS
    assert not {"usage", "setup", "login", "use-key", "token", "batch", "export", "ocr", "eval", "image", "transcribe"} & cli.SERVER_COMMANDS
    cli.load_env_for("worker")
    assert os.environ["MERITORDER_DATABASE_URL"] == "postgresql://from-dotenv"
    assert "MERITORDER_URL" not in os.environ and "MERITORDER_API_KEY" not in os.environ  # `router report` runs inside a server command
    # The real environment still counts for a client command, and so does a file the person named themselves.
    monkeypatch.delenv("MERITORDER_DATABASE_URL")
    named = tmp_path / "mine.env"
    named.write_text("MERITORDER_URL=https://mine.example\n")
    monkeypatch.setenv("MERITORDER_ENV_FILE", str(named))
    cli.load_env_for("usage")
    assert os.environ["MERITORDER_URL"] == "https://mine.example" and "MERITORDER_DATABASE_URL" not in os.environ


# ------------------------------------------------------------------ files `meritorder setup` and `login` write
def test_a_backup_keeps_the_mode_of_the_file_it_copies(tmp_path):
    old = os.umask(0o022)
    try:
        settings = tmp_path / "settings.json"
        settings.write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "tok-private"}}))
        settings.chmod(0o600)
        harness.write_claude_code("https://llm.example.com", settings, None)
        bak = settings.with_suffix(".json.bak")
        assert stat.S_IMODE(bak.stat().st_mode) == 0o600 and "tok-private" in bak.read_text()
        toml = tmp_path / "config.toml"
        toml.write_text('[mcp_servers.x.env]\nAPI_TOKEN = "tok-private"\n')
        toml.chmod(0o600)
        harness.write_codex("https://llm.example.com", toml, None)
        assert stat.S_IMODE(toml.with_suffix(".toml.bak").stat().st_mode) == 0o600
        bak.chmod(0o644)  # a backup left wide by an older version is narrowed, not written through
        harness.write_claude_code("https://llm.example.com", settings, None)
        assert stat.S_IMODE(bak.stat().st_mode) == 0o600
        models = tmp_path / "pi" / "models.json"
        models.parent.mkdir()
        models.write_text("{}")
        models.chmod(0o640)
        harness.write_pi("https://llm.example.com", [], models.parent)
        assert stat.S_IMODE(models.with_suffix(".json.bak").stat().st_mode) == 0o640
    finally:
        os.umask(old)


def test_the_key_file_is_never_on_disk_with_a_wider_mode(tmp_path, monkeypatch):
    old = os.umask(0o022)
    modes = []
    real = os.write

    def spy(fd, data):
        modes.append(stat.S_IMODE(os.fstat(fd).st_mode))  # the file's mode at the moment the key goes in
        return real(fd, data)

    try:
        d = tmp_path / "meritorder"
        monkeypatch.setattr(harness, "CONFIG_DIR", d)
        monkeypatch.setattr(harness, "KEY_FILE", d / "api_key")
        monkeypatch.setattr(harness, "CREDENTIALS", d / "credentials.json")
        monkeypatch.setattr(harness.os, "write", spy)
        harness.save_key("https://g", "mo-saved-key")
        (d / "api_key").chmod(0o644)
        d.chmod(0o755)  # as an older version left them
        harness.save_key("https://g", "mo-saved-key-2")
    finally:
        os.umask(old)
    assert modes == [0o600] * 4
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert (d / "api_key").read_text() == "mo-saved-key-2\n" and harness.saved()["gateway"] == "https://g"


# ------------------------------------------------------------------ the agent tools inventory
async def test_the_agent_tools_inventory_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(agenttools, "SEEN_MAX", 50)
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(TEST_CONFIG))
    store, state = MemoryStore(), MemoryState()
    gw = build_gateway(load_config(path), store=store, state=state)
    gw.file_raw = copy.deepcopy(TEST_CONFIG)
    gw.cfg.team("default").agent_tools = AgentToolsConfig(mode="shadow")
    transport = httpx.ASGITransport(app=create_app(gateway=gw))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            for i in range(3):
                tools = [{"name": f"junk_{i}_{j}_" + "x" * 2000, "description": "d", "input_schema": {"type": "object"}} for j in range(40)]
                tools += [{"name": f"made_up_{i}_{j}", "description": "d", "input_schema": {"type": "object"}} for j in range(40)]
                tools.append({"name": "Bash", "description": "d", "input_schema": {"type": "object"}})
                r = await c.post("/v1/messages", headers=auth(TEST_KEY),
                                 json={"model": "big", "max_tokens": 5, "tools": tools, "messages": [{"role": "user", "content": "hi"}]})
                assert r.status_code == 200, r.text
                await gw.drain()
            seen = await state.hgetall_json("agenttools:seen:default")
            assert len(seen) <= 50  # never more than the cap, however many names clients make up
            assert all(len(v["name"]) <= agenttools.SEEN_NAME_MAX for v in seen.values())  # no 2 KB names
            assert "tool:made_up_2_39" in seen and "tool:made_up_0_0" not in seen  # the newest stay, the oldest went
            r = await c.get("/v1/admin/agent-tools", headers=auth(ADMIN_KEY))
            assert r.status_code == 200 and len(r.content) < 20_000
    finally:
        await gw.drain()


async def test_inventory_entries_not_seen_for_a_month_go_and_the_oldest_go_first():
    state = MemoryState()
    now = 1_800_000_000.0
    key = agenttools.seen_key("t")
    await state.hset_json(key, "tool:old", {"at": now - 31 * 86400, "kind": "tool", "name": "old", "left_out": False})
    await state.hset_json(key, "tool:recent", {"at": now - 86400, "kind": "tool", "name": "recent", "left_out": False})
    await state.hset_json(key, "tool:" + "y" * 5000, {"at": now, "kind": "tool", "name": "y" * 5000, "left_out": False})  # from before the cap
    await agenttools.note_seen(state, "t", [("tool:new", {"at": now, "kind": "tool", "name": "new", "left_out": False})], now)
    assert sorted(await state.hgetall_json(key)) == ["tool:new", "tool:recent"]
    fresh = [(f"tool:n{i}", {"at": now + 1, "kind": "tool", "name": f"n{i}", "left_out": False}) for i in range(agenttools.SEEN_MAX - 1)]
    await agenttools.note_seen(state, "t", fresh, now + 1)
    held = await state.hgetall_json(key)
    assert len(held) == agenttools.SEEN_MAX and "tool:recent" not in held and "tool:new" in held  # the one seen longest ago went


# ------------------------------------------------------------------ the worker's cycle
@pytest.mark.parametrize("now, digest", [
    (datetime(2026, 12, 28, 8, 59, tzinfo=UTC), []),  # a Monday, before the weekly digest
    (datetime(2026, 12, 28, 9, 0, tzinfo=UTC), ["weekly_digest"]),
    (datetime(2026, 12, 29, 12, 0, tzinfo=UTC), []),
])
async def test_a_failing_step_doesnt_stop_the_rest_of_the_workers_cycle(tmp_path, monkeypatch, caplog, now, digest):
    called = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    class Store:
        kind = "postgres"
        clickhouse = None

        async def init(self): ...
        async def close(self): ...
        def use_clickhouse(self, cfg): ...
        async def ensure_partitions(self): called.append("partitions")
        async def rollup(self, full=False):
            called.append("rollup")
            return 0
        async def active_config(self): return None
        async def purge_mcp_calls(self, before): called.append("purge_mcp_calls")

    cfgp = tmp_path / "meritorder.yaml"
    cfgp.write_text(yaml.safe_dump(TEST_CONFIG))

    class Follower:
        file_raw: dict = {}

        def __init__(self, *a, **kw): ...
        async def current(self):
            return load_config(cfgp)

    async def boom(*a, **kw):  # Redis is down: the first step that reads it raises
        raise ConnectionError("Error 111 connecting to redis:6379")

    def note(name):
        async def run(*a, **kw):
            called.append(name)
        return run

    class Job:  # prices, quality, bills, router training, benchmark
        def __init__(self, name): self.name = name
        async def maybe(self, *a, **kw):
            called.append(self.name)
            if self.name == "router":
                raise ValueError("training failed on this data")

    class Ctx:
        def __init__(self, *a, **kw): self.metrics = None
        async def use(self, cfg): ...
        async def close(self): ...

    class Poller:
        def __init__(self, ctx): ...
        async def run_once(self): called.append("batches")

    monkeypatch.setenv("MERITORDER_DATABASE_URL", "postgresql://x")
    monkeypatch.setattr(worker, "make_store", lambda url: Store())
    monkeypatch.setattr(worker, "ConfigFollower", Follower)
    monkeypatch.setattr(worker, "reconcile_spend", boom)
    monkeypatch.setattr(worker, "check_budgets", boom)
    for name in ("check_unpriced", "check_spikes", "maintain_stored", "retry_undelivered", "weekly_digest"):
        monkeypatch.setattr(worker, name, note(name))
    monkeypatch.setattr(worker, "datetime", Clock)
    for cls, name in (("PriceRefresher", "prices"), ("QualityRefresher", "quality"), ("BillRefresher", "bills"), ("RouterTrainer", "router"),
                      ("BenchmarkWatcher", "benchmark")):
        monkeypatch.setattr(worker, cls, lambda name=name: Job(name))
    monkeypatch.setattr(worker, "WorkerContext", Ctx)
    monkeypatch.setattr(worker, "BatchPoller", Poller)
    with caplog.at_level("ERROR", logger="meritorder.worker"):
        await worker.run_worker(once=True)
    assert called == ["partitions", "rollup", "retry_undelivered", "check_unpriced", "check_spikes", "prices", "quality", "bills", "router",
                      "benchmark", "maintain_stored", "purge_mcp_calls", "batches", *digest]
    failed = [r.getMessage() for r in caplog.records if "failed" in r.getMessage()]
    assert len(failed) == 3 and "spend reconcile" in failed[0] and "budget alerts" in failed[1] and "router training" in failed[2]


# ------------------------------------------------------------------ alerts the webhook didn't take
class Webhook:
    """An incoming webhook that fails its first ``failing`` posts."""

    def __init__(self, failing: int, status: int = 200) -> None:
        self.failing, self.status, self.posts = failing, status, []

    def client(self):
        hook = self

        class Client:
            def __init__(self, *a, **kw): ...
            async def __aenter__(self): return self
            async def __aexit__(self, *a): ...
            async def post(self, url, json=None):
                hook.posts.append(json["text"])
                if len(hook.posts) <= hook.failing:
                    raise httpx.ConnectTimeout("slack is slow")
                return httpx.Response(hook.status)

        return Client


async def test_a_budget_alert_the_webhook_didnt_take_is_sent_again(cfg, monkeypatch):
    cfg.team("default").budget_usd_month = 10
    cfg.team("default").user_budget_usd_month = None
    store, state = MemoryStore(), MemoryState()
    await store.record(ledger_row(backend="mock-anthropic", actual_cost=11.0))
    hook = Webhook(failing=3)  # the 80% and 100% alerts' first attempt, and the first retry
    monkeypatch.setattr(alerts.httpx, "AsyncClient", hook.client())
    monkeypatch.setenv("MERITORDER_ALERT_WEBHOOK_URL", "https://hooks.example/x")
    first = await alerts.check_budgets(cfg, store, state)
    assert len(first) == 2 and len(hook.posts) == 2
    assert await alerts.check_budgets(cfg, store, state) == []  # raised once: the console's list doesn't fill with repeats
    assert len(await state.recent_alerts()) == 2
    assert await alerts.retry_undelivered(state) == 0 and len(hook.posts) == 3  # still down: one attempt, then it waits
    assert await alerts.retry_undelivered(state) == 2  # the next cycle: Slack hears about both, oldest first
    assert hook.posts[3:] == first and await state.hgetall_json(alerts.UNDELIVERED) == {}
    assert await alerts.retry_undelivered(state) == 0 and len(hook.posts) == 5


async def test_budgets_are_shown_with_cents_and_small_ones_with_more(cfg, client, gateway):
    from meritorder.spend import money

    assert [money(x) for x in (12.5, 1000, 0.001, 0.05, 0.5, 0, -3)] == ["$12.50", "$1,000.00", "$0.0010", "$0.050", "$0.50", "$0.00", "-$3.00"]
    cfg.team("default").budget_usd_month = 12.5
    cfg.team("default").user_budget_usd_month = None
    await gateway.store.record(ledger_row(backend="mock-anthropic", actual_cost=13.0))
    sent = await alerts.check_budgets(cfg, gateway.store, gateway.state)
    assert sent and all("of its $12.50 monthly LLM budget ($13.00)" in m for m in sent)  # not "$12" or "$13"
    gateway.cfg.team("default").budget_usd_month = 0.001
    r = await client.post("/v1/chat/completions", headers=auth(TEST_KEY), json={"model": "small", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 429 and "monthly budget of $0.0010" in r.text  # not "$0.00"


async def test_undelivered_alerts_are_bounded_and_given_up_after_a_day(monkeypatch):
    state = MemoryState()
    hook = Webhook(failing=10**6)
    monkeypatch.setattr(alerts.httpx, "AsyncClient", hook.client())
    monkeypatch.setenv("MERITORDER_ALERT_WEBHOOK_URL", "https://hooks.example/x")
    for i in range(alerts.UNDELIVERED_MAX + 5):
        assert await alerts.notify(f"alert {i}", state=state) is False
    held = await state.hgetall_json(alerts.UNDELIVERED)
    assert len(held) == alerts.UNDELIVERED_MAX
    import time

    assert await alerts.retry_undelivered(state, now=time.time() + alerts.UNDELIVERED_SECONDS + 60) == 0
    assert await state.hgetall_json(alerts.UNDELIVERED) == {}
    # A webhook that answers with an error status didn't take it either.
    hook2 = Webhook(failing=0, status=500)
    monkeypatch.setattr(alerts.httpx, "AsyncClient", hook2.client())
    assert await alerts.notify("refused", state=state) is False
    assert [v["text"] for v in (await state.hgetall_json(alerts.UNDELIVERED)).values()] == ["refused"]


async def test_the_weekly_digest_is_tried_again_when_its_query_fails(cfg, monkeypatch):
    store, state = MemoryStore(), MemoryState()
    await store.record(ledger_row(backend="mock-anthropic", actual_cost=1.0))
    real = alerts.spend.summary
    calls = {"n": 0}

    async def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("statement timeout")  # one slow Monday-morning query
        return await real(*a, **kw)

    monkeypatch.setattr(alerts.spend, "summary", flaky)
    now = datetime.now(UTC)
    with pytest.raises(TimeoutError):
        await alerts.weekly_digest(cfg, store, state, now)
    sent = await alerts.weekly_digest(cfg, store, state, now)  # the next cycle
    assert len(sent) == 1 and "default" in sent[0]
    assert await alerts.weekly_digest(cfg, store, state, now) == []  # and once only


# ------------------------------------------------------------------ eval runs shared by several workers
def worker_run(run_id: str, **kw) -> dict:
    return {"id": run_id, "created_by": "root", "team": "ops", "status": "queued", "executor": "worker",
            "request": {"models": ["small"], "suite": "starter"}, **kw}


async def test_a_starting_worker_leaves_another_workers_run_alone(store):
    await store.create_eval_run(worker_run("ev_1"))
    run = await store.claim_eval_run()  # worker A takes it
    assert run["status"] == "running"
    assert await jobs.interrupted(store) == 0  # worker B starts a moment later: A has only just claimed it
    await store.update_eval_run("ev_1", progress={"total": 4, "done": 1, "lease": jobs.lease("worker-a")})  # A's saves and heartbeats
    later = datetime.now(UTC) + timedelta(seconds=jobs.LEASE_SECONDS - 30)
    assert await jobs.interrupted(store, later) == 0
    assert (await store.get_eval_run("ev_1"))["status"] == "running"
    # A died: nobody renews the lease, and the run is failed once it has run out.
    assert await jobs.interrupted(store, datetime.now(UTC) + timedelta(seconds=jobs.LEASE_SECONDS + 30)) == 1
    row = await store.get_eval_run("ev_1")
    assert row["status"] == "failed" and "the worker stopped" in row["error"]


async def test_a_worker_renews_its_runs_lease_while_it_runs(monkeypatch):
    store = MemoryStore()
    await store.create_eval_run(worker_run("ev_2"))
    run = await store.claim_eval_run()
    monkeypatch.setattr(jobs, "LEASE_BEAT_SECONDS", 0.01)
    monkeypatch.setattr(jobs, "plan", lambda req: {"name": "s", "tasks": []})
    beats = []

    async def slow_suite(*a, **kw):  # a long task: no result arrives, so nothing but the heartbeat saves
        for _ in range(3):
            await asyncio.sleep(0.03)
            beats.append((await store.get_eval_run("ev_2"))["progress"]["lease"])
        return []

    monkeypatch.setattr(jobs, "run_suite", slow_suite)
    await jobs.execute(store, run, "http://test", "k", owner="worker-a")
    assert all(b["owner"] == "worker-a" for b in beats) and len(beats) == 3
    assert "lease" not in (await store.get_eval_run("ev_2"))["progress"]  # a finished run holds none


# ------------------------------------------------------------------ migrations
class FakeConn:
    """Enough of an asyncpg connection for PostgresStore.migrate: it records statements, and can make a migration wait
    for a table lock (55P03) a number of times."""

    def __init__(self, applied: set[int], lock_failures: int = 0, applied_meanwhile: set[int] | None = None) -> None:
        self.applied, self.lock_failures, self.meanwhile = applied, lock_failures, applied_meanwhile or set()
        self.log: list[str] = []

    def transaction(self):
        conn = self

        class Tx:
            async def __aenter__(self): conn.log.append("BEGIN")
            async def __aexit__(self, exc_type, *a): conn.log.append("ROLLBACK" if exc_type else "COMMIT")

        return Tx()

    async def execute(self, sql, *args):
        import asyncpg

        if sql.startswith("INSERT INTO schema_migrations"):
            self.applied.add(args[0])
            self.log.append(f"applied {args[0]}")
        elif "pg_advisory_xact_lock" in sql:
            self.log.append("lock")
        elif sql.startswith("SET LOCAL lock_timeout"):
            self.log.append(sql)
        elif sql.startswith("CREATE TABLE IF NOT EXISTS schema_migrations"):
            self.log.append("create")
        else:
            if self.lock_failures:
                self.lock_failures -= 1
                raise asyncpg.exceptions.LockNotAvailableError("canceling statement due to lock timeout")
            self.log.append("migration")

    async def fetch(self, sql, *args):
        return [{"version": v} for v in sorted(self.applied)]

    async def fetchval(self, sql, *args):
        return 1 if args[0] in self.applied | self.meanwhile else None


def fake_store(conn: FakeConn, monkeypatch) -> PostgresStore:
    from meritorder import store as store_mod

    class Pool:
        def acquire(self):
            class Acquire:
                async def __aenter__(self): return conn
                async def __aexit__(self, *a): ...

            return Acquire()

    s = PostgresStore("postgresql://unused")
    s.pool = Pool()

    async def no_partitions(*a, **kw): ...

    monkeypatch.setattr(s, "ensure_partitions", no_partitions)
    monkeypatch.setattr(store_mod, "MIGRATE_PAUSE_SECONDS", 0)
    return s


async def test_each_migration_takes_the_lock_looks_again_and_bounds_its_wait(monkeypatch):
    from meritorder.store import MIGRATIONS

    versions = [v for v, _ in MIGRATIONS]
    done = set(versions[:-2])
    conn = FakeConn(set(done), applied_meanwhile={versions[-2]})  # another run applies the second-last one while this one waits
    await fake_store(conn, monkeypatch).migrate()
    assert conn.log == ["BEGIN", "lock", "create", "COMMIT",
                        "BEGIN", "lock", "COMMIT",  # applied by the other run: skipped, not run twice
                        "BEGIN", "lock", "SET LOCAL lock_timeout = '10s'", "migration", f"applied {versions[-1]}", "COMMIT"]


async def test_a_migration_that_cant_get_its_table_lock_is_tried_again_then_gives_up(monkeypatch):
    from meritorder import store as store_mod
    from meritorder.store import MIGRATIONS

    versions = [v for v, _ in MIGRATIONS]
    monkeypatch.setenv("MERITORDER_MIGRATE_LOCK_SECONDS", "3")
    conn = FakeConn(set(versions[:-1]), lock_failures=2)
    await fake_store(conn, monkeypatch).migrate()
    assert conn.log.count("ROLLBACK") == 2 and conn.log[-2:] == [f"applied {versions[-1]}", "COMMIT"]
    assert "SET LOCAL lock_timeout = '3s'" in conn.log
    conn = FakeConn(set(versions[:-1]), lock_failures=store_mod.MIGRATE_TRIES)
    with pytest.raises(RuntimeError, match="couldn't get its table lock"):
        await fake_store(conn, monkeypatch).migrate()
    assert versions[-1] not in conn.applied


@pytest.mark.skipif(not DATABASE_URL, reason="set MERITORDER_TEST_DATABASE_URL")
async def test_two_migrate_runs_at_once_both_succeed():
    stores = [PostgresStore(DATABASE_URL), PostgresStore(DATABASE_URL)]
    try:
        for s in stores:
            await s.init()
        async with stores[0].pool.acquire() as c:
            last = await c.fetchval("SELECT max(version) FROM schema_migrations")
            if last is not None:
                await c.execute("DELETE FROM schema_migrations WHERE version=$1", last)  # every migration can run again (IF NOT EXISTS)
        await asyncio.gather(*(s.migrate() for s in stores))
        async with stores[0].pool.acquire() as c:
            assert await c.fetchval("SELECT count(*) FROM schema_migrations WHERE version=$1", last) == 1
    finally:
        for s in stores:
            await s.close()


# ------------------------------------------------------------------ the compressor and the embedder
class Words:
    model, version, device = "m-xlm-roberta-large", "test", "cpu"

    def labels(self, text, rate, force_tokens, force_digits):
        return [(w, 1) for w in text.split()]


class Vectors:
    name, dim = "tiny", 2

    def encode(self, texts): return [[1.0, 0.0] for _ in texts]
    def tokens(self, texts): return len(texts)


async def post(app, path: str, **kw) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.post(path, **kw)


async def test_the_compressor_caps_a_requests_bytes_texts_and_characters():
    from meritorder.compressor_service import create_app as compressor_app

    app = compressor_app(Words(), "k", max_body_bytes=2000, max_texts=3, max_chars=100)
    h = {"authorization": "Bearer k"}
    ok = await post(app, "/v1/compress", headers=h, json={"rate": 0.5, "texts": ["some words here", ""]})
    assert ok.status_code == 200 and ok.json()["results"] == [{"drop": []}, {"drop": []}]
    assert (await post(app, "/v1/compress", headers=h, json={"rate": 0.5, "texts": ["a"] * 4})).status_code == 413
    assert (await post(app, "/v1/compress", headers=h, json={"rate": 0.5, "texts": ["a" * 60, "b" * 60]})).status_code == 413
    big = await post(app, "/v1/compress", headers=h, json={"rate": 0.5, "texts": ["a" * 5000]})
    assert big.status_code == 413 and "2000 bytes" in big.text

    async def chunks():  # no Content-Length: the body is counted as it arrives
        for _ in range(10):
            yield b"x" * 500

    assert (await post(app, "/v1/compress", headers=h, content=chunks())).status_code == 413
    assert (await post(app, "/v1/compress", headers=h, json={"rate": 7, "texts": []})).status_code == 422  # still validated
    assert (await post(app, "/v1/compress", headers=h, content=b"not json")).status_code == 422
    assert (await post(app, "/v1/compress", json={"rate": 0.5, "texts": ["a"]})).status_code == 401
    assert sidecar.MAX_BODY_BYTES == 32 * 1024 * 1024  # the default: what one gateway request can be (guards.py)


async def test_the_embedder_reads_a_body_only_up_to_its_limit():
    from meritorder.embedder_service import create_app as embedder_app

    app = embedder_app({"tiny": Vectors()}, "k", max_body_bytes=1000)
    h = {"authorization": "Bearer k"}
    ok = await post(app, "/v1/embeddings", headers=h, json={"model": "tiny", "input": ["a", "b"]})
    assert ok.status_code == 200 and len(ok.json()["data"]) == 2
    assert (await post(app, "/v1/embeddings", headers=h, json={"model": "tiny", "input": ["a" * 2000]})).status_code == 413
    assert (await post(app, "/v1/embeddings", headers=h, content=b"{")).status_code == 400


@pytest.mark.parametrize("command, variable", [("compressor", "MERITORDER_COMPRESSOR_KEY"), ("embedder", "MERITORDER_EMBEDDER_KEY")])
def test_the_model_services_dont_start_on_the_network_without_a_key(command, variable, monkeypatch):
    import uvicorn

    from meritorder import compressor_service, embedder_service

    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append(kw["host"]))
    monkeypatch.setattr(compressor_service, "LLMLingua2", lambda *a: type("E", (), {"model": "m", "device": "cpu", "threads": 1, "version": "v"})())
    monkeypatch.setattr(embedder_service, "Model2Vec", lambda repo, revision=None: type("E", (), {"name": "m", "dim": 2})())
    monkeypatch.setenv("MERITORDER_ENV_FILE", "/nonexistent.env")
    monkeypatch.delenv(variable, raising=False)
    with pytest.raises(SystemExit, match=variable):
        cli.main([command, "--host", "0.0.0.0"])
    assert started == []
    cli.main([command])  # this machine only (the default): fine without one
    monkeypatch.setenv(variable, "a-long-random-string")
    cli.main([command, "--host", "0.0.0.0"])
    assert started == ["127.0.0.1", "0.0.0.0"]
    assert sidecar.loopback("::1") and sidecar.loopback("localhost") and not sidecar.loopback("10.0.0.5") and not sidecar.loopback("::")


def test_the_default_models_load_at_a_pinned_commit(monkeypatch):
    import uvicorn

    from meritorder import compressor_service, embedder_service

    loaded = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    monkeypatch.setattr(compressor_service, "LLMLingua2",
                        lambda model, device, revision, *a: (loaded.append((model, revision)),
                                                             type("E", (), {"model": model, "device": "cpu", "threads": 1, "version": "v"})())[1])
    monkeypatch.setattr(embedder_service, "Model2Vec",
                        lambda repo, revision=None: (loaded.append((repo, revision)), type("E", (), {"name": repo, "dim": 2})())[1])
    for model in ("microsoft/llmlingua-2-xlm-roberta-large-meetingbank", "microsoft/llmlingua-2-bert-base-multilingual-cased-meetingbank"):
        compressor_service.serve("127.0.0.1", 8090, model, "cpu", None, 50, "info")
    compressor_service.serve("127.0.0.1", 8090, "microsoft/llmlingua-2-xlm-roberta-large-meetingbank", "cpu", "main", 50, "info")
    compressor_service.serve("127.0.0.1", 8090, "/models/my-xlm-roberta-large", "cpu", None, 50, "info")
    embedder_service.serve("127.0.0.1", 8091, ["minishlab/potion-base-32M", "minishlab/potion-base-8M"], None, "info")
    embedder_service.serve("127.0.0.1", 8091, ["minishlab/potion-base-32M"], "abc123", "info")
    revisions = [r for _, r in loaded]
    assert revisions[:2] == [sidecar.DEFAULT_REVISIONS[m] for m, _ in loaded[:2]] and all(len(r) == 40 for r in revisions[:2])
    assert revisions[2:4] == ["main", None]  # asked to follow the repository; a model with no default
    assert revisions[4:] == [sidecar.DEFAULT_REVISIONS["minishlab/potion-base-32M"], None, "abc123"]
    # The defaults named in the CLI, Compose and the chart are the ones that have a pinned commit.
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    assert values["compressor"]["model"] in sidecar.DEFAULT_REVISIONS and values["embedder"]["models"] in sidecar.DEFAULT_REVISIONS
    assert embedder_service.DEFAULT_MODELS in sidecar.DEFAULT_REVISIONS


# ------------------------------------------------------------------ /readyz
async def test_readyz_doesnt_show_a_drivers_error_to_anyone(cfg, caplog):
    gw = build_gateway(cfg, store=MemoryStore(), state=MemoryState())

    async def down():
        raise OSError("connection to server at db-internal.corp (10.2.3.4), port 5432 failed for user meritorder_prod")

    gw.store.ping = gw.state.ping = down
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw)), base_url="http://test") as c:
            with caplog.at_level("WARNING", logger="meritorder"):
                r = await c.get("/readyz")
    finally:
        await gw.drain()
    assert r.status_code == 503 and r.json()["status"] == "unavailable"
    assert "db-internal" not in r.text and "meritorder_prod" not in r.text and "10.2.3.4" not in r.text
    assert any("db-internal.corp" in rec.getMessage() for rec in caplog.records)  # the operator still gets it, in the log


# ------------------------------------------------------------------ the chart and Compose (CI renders the chart with helm)
def template(name: str) -> str:
    return (CHART / "templates" / name).read_text()


def test_the_model_services_get_only_their_own_secrets():
    for name, key in (("compressor.yaml", "MERITORDER_COMPRESSOR_KEY"), ("embedder.yaml", "MERITORDER_EMBEDDER_KEY")):
        text = template(name)
        assert "envFrom" not in text and "secretRef:" not in text  # never the whole Secret
        refs = [line for line in text.splitlines() if "secretKeyRef" in line]
        assert len(refs) == 2 and all("optional: true" in line for line in refs)
        assert f"key: {key}," in refs[0] and "key: HF_TOKEN," in refs[1]
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]
    for name, key in (("compressor", "MERITORDER_COMPRESSOR_KEY"), ("embedder", "MERITORDER_EMBEDDER_KEY")):
        svc = compose[name]
        assert "env_file" not in svc and svc["profiles"] == [name]
        assert key in svc["environment"] and "HF_TOKEN" in svc["environment"]
        assert not [k for k in svc["environment"] if "DATABASE" in k or "REDIS" in k or k.endswith("_API_KEY")]
        assert not [v for v in svc["volumes"] if "config" in v or "secrets" in v]
    assert "env_file" in compose["gateway"] and "env_file" in compose["worker"]  # the ones that do need .env keep it


def test_the_gateways_network_policy_lets_the_releases_own_pods_and_the_scraper_in():
    text = template("networkpolicy.yaml")
    gateway = text.split("\n---\n")[0]
    rule = gateway[gateway.index("{{- with .Values.networkPolicy.gatewayFrom }}"):]
    assert "- podSelector:" in rule and 'include "meritorder.selector" $' in rule  # the worker's eval runs call the gateway
    assert "$.Values.networkPolicy.metricsFrom" in rule  # Prometheus scrapes the gateways on the same port
    values = (CHART / "values.yaml").read_text()
    assert "this release's own pods are always added" in values and "Prometheus" in values


def test_the_controller_is_replaced_not_rolled_and_only_metrics_services_are_scraped():
    workers = template("workers.yaml")
    at = workers.index("type: Recreate")
    assert '{{- if eq $component "controller" }}' in workers[at - 400:at]  # the controller only: it may hold a ReadWriteOnce claim
    monitor = template("ingress.yaml")
    assert "{key: app.kubernetes.io/component, operator: In, values: [gateway, worker]}" in monitor
    service = template("gateway.yaml").split("kind: Service")[1].split("spec:")[0]
    assert "app.kubernetes.io/component: gateway" in service
    for name in ("compressor.yaml", "embedder.yaml"):  # their Services stay outside the selector
        assert f"app.kubernetes.io/component: {name.removesuffix('.yaml')}" in template(name).split("kind: Service")[1]


def test_the_docs_say_what_a_hook_made_secret_and_configmap_do():
    values = (CHART / "values.yaml").read_text()
    docs = (ROOT / "docs" / "guides" / "deployment.md").read_text()
    for text in (values, docs):
        assert "helm uninstall" in text and "hook" in text
    assert "docker:pinDigests" in json.loads((ROOT / "renovate.json").read_text())["extends"]
