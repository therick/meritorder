"""Postgres or Redis away, a stored configuration that doesn't load, and configuration changes under running requests
(decision 128); spend-spike rules, team webhooks, and the worker's and ledger queue's metrics."""

from __future__ import annotations

import asyncio
import copy
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import TEST_CONFIG, TEST_KEY, auth, ledger_row

from meritorder import alerts, proxy, worker
from meritorder.app import build_gateway, create_app
from meritorder.auth import AuthError
from meritorder.backends import build_backends
from meritorder.config import BackendConfig, SpendSpikes, build_config
from meritorder.configstore import ConfigError, ConfigFollower, secret_problems
from meritorder.state import MemoryState, RedisState
from meritorder.store import MemoryStore

ASK = {"model": "small", "messages": [{"role": "user", "content": "hi"}]}


def config(**over):
    return build_config({**copy.deepcopy(TEST_CONFIG), **over}, prices_data={}, quiet=True)


def down(*a, **kw):
    raise ConnectionRefusedError("10.2.3.4:5432 refused")


async def issued(gateway, **kw) -> tuple[str, str]:
    await gateway.store.upsert_user("pat", "default", "user")
    return await gateway.store.create_key("pat", "default", "user", **kw)


def expire(gateway) -> None:
    """A minute later: nothing is cached any more, and Postgres may be asked again."""
    gateway.authn._cache.clear()
    gateway.authn._limits.clear()
    gateway.authn.known.down_until = 0.0


# ------------------------------------------------------------------ Postgres away
async def test_known_keys_outlive_a_postgres_outage_and_others_get_a_503(client, gateway, monkeypatch):
    _, secret = await issued(gateway)
    _, unseen = await issued(gateway)
    assert (await client.post("/v1/chat/completions", json=ASK, headers=auth(secret))).status_code == 200
    real = gateway.store.find_key
    monkeypatch.setattr(gateway.store, "find_key", down)
    expire(gateway)
    assert (await client.post("/v1/chat/completions", json=ASK, headers=auth(secret))).status_code == 200
    r = await client.post("/v1/messages", json={**ASK, "max_tokens": 5}, headers=auth(unseen))
    assert r.status_code == 503 and r.headers["retry-after"] == "5" and r.json()["error"]["type"] == "api_error"
    assert "10.2.3.4" not in r.text
    # A configuration change in between (prices, say) doesn't forget who was known.
    await gateway.apply_config(config(), 2)
    assert (await client.post("/v1/chat/completions", json=ASK, headers=auth(secret))).status_code == 200
    # Only for so long.
    principal, seen, ends = next(iter(gateway.authn.known.seen.values()))
    gateway.authn.known.seen = {h: (p, t - 15 * 60 - 1, e) for h, (p, t, e) in gateway.authn.known.seen.items()}
    expire(gateway)
    assert (await client.post("/v1/chat/completions", json=ASK, headers=auth(secret))).status_code == 503
    monkeypatch.setattr(gateway.store, "find_key", real)
    assert (await client.post("/v1/chat/completions", json=ASK, headers=auth(unseen))).status_code == 200  # back at once


async def test_a_revoked_key_or_disabled_person_is_never_let_in_from_memory(gateway, monkeypatch):
    first, a = await issued(gateway)
    _, b = await issued(gateway)
    _, c = await issued(gateway, expires_at=datetime.now(UTC) + timedelta(milliseconds=150))
    headers = [{"authorization": f"Bearer {k}"} for k in (a, b, c)]
    for h in headers:
        await gateway.authn.authenticate(h)
    await gateway.store.revoke_key(first)
    expire(gateway)
    with pytest.raises(AuthError, match="revoked"):
        await gateway.authn.authenticate(headers[0])
    real = gateway.store.find_key
    monkeypatch.setattr(gateway.store, "find_key", down)
    with pytest.raises(AuthError) as e:
        await gateway.authn.authenticate(headers[0])
    assert e.value.status == 503
    assert (await gateway.authn.authenticate(headers[1])).user_id == "pat"
    await asyncio.sleep(0.2)
    with pytest.raises(AuthError):  # past its own end
        await gateway.authn.authenticate(headers[2])
    # Disabled, found out through one of the person's keys: none of their others is let in either.
    monkeypatch.setattr(gateway.store, "find_key", real)
    await gateway.authn.authenticate(headers[1])
    _, d = await issued(gateway)
    await gateway.authn.authenticate({"authorization": f"Bearer {d}"})
    await gateway.store.update_user("pat", disabled=True)
    expire(gateway)
    with pytest.raises(AuthError, match="disabled"):
        await gateway.authn.authenticate(headers[1])
    monkeypatch.setattr(gateway.store, "find_key", down)
    with pytest.raises(AuthError) as e:
        await gateway.authn.authenticate({"authorization": f"Bearer {d}"})
    assert e.value.status == 503


async def test_a_hung_postgres_is_given_up_and_asked_again_only_later(gateway, monkeypatch):
    _, secret = await issued(gateway)
    headers = {"authorization": f"Bearer {secret}"}
    await gateway.authn.authenticate(headers)
    asked = []

    async def hangs(h):
        asked.append(h)
        try:
            await asyncio.sleep(30)
        finally:  # as asyncpg: taking the cancellation waits for the server too
            await asyncio.shield(asyncio.sleep(2))

    monkeypatch.setattr(gateway.store, "find_key", hangs)
    monkeypatch.setattr("meritorder.auth.LOOKUP_SECONDS", 0.05)
    expire(gateway)
    t0 = time.monotonic()
    for _ in range(5):
        assert (await gateway.authn.authenticate(headers)).user_id == "pat"
    assert time.monotonic() - t0 < 1 and len(asked) == 1
    gateway.authn._cache.clear()
    gateway.authn.known.down_until = time.time() - 1  # time to ask again: one request does, a burst doesn't wait with it
    assert len(await asyncio.gather(*(gateway.authn.authenticate(headers) for _ in range(20)))) == 20 and len(asked) == 2


async def test_a_disabled_persons_static_key_stays_refused_without_postgres(gateway, monkeypatch):
    await gateway.store.upsert_user("alice", "default", "user")
    await gateway.store.update_user("alice", disabled=True)
    with pytest.raises(AuthError, match="disabled"):
        await gateway.authn.authenticate(auth(TEST_KEY))
    monkeypatch.setattr(gateway.store, "get_user", down)
    gateway.authn._limits = {u: (rec, 0.0) for u, (rec, _) in gateway.authn._limits.items()}
    with pytest.raises(AuthError, match="disabled"):
        await gateway.authn.authenticate(auth(TEST_KEY))


async def test_a_bug_in_a_lookup_is_not_an_outage(gateway, monkeypatch):
    _, secret = await issued(gateway)
    await gateway.authn.authenticate({"authorization": f"Bearer {secret}"})

    async def bug(h):
        raise KeyError("role")

    monkeypatch.setattr(gateway.store, "find_key", bug)
    expire(gateway)
    with pytest.raises(KeyError):
        await gateway.authn.authenticate({"authorization": f"Bearer {secret}"})


# ------------------------------------------------------------------ Redis away
async def test_redis_away_is_a_503_that_says_to_try_again(client, gateway, monkeypatch):
    from redis.exceptions import ConnectionError as RedisDown

    async def gone(*a, **kw):
        raise RedisDown("Error 111 connecting to redis.internal:6379")

    monkeypatch.setattr(gateway.state, "admit", gone)
    for path, body in (("/v1/chat/completions", ASK), ("/v1/messages", {**ASK, "max_tokens": 5}),
                       ("/v1/embeddings", {"model": "embed-small", "input": "hi"})):
        r = await client.post(path, json=body, headers=auth(TEST_KEY))
        assert r.status_code == 503 and r.headers["retry-after"] == "5" and "redis.internal" not in r.text, path


async def test_a_redis_that_never_answers_is_given_up(monkeypatch):
    """A connection a failover left dead: accepted, and nothing ever comes back."""
    held = []

    async def silent(reader, writer):
        held.append(writer)
        await asyncio.sleep(30)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    monkeypatch.setenv("MERITORDER_REDIS_TIMEOUT_SECONDS", "0.2")
    state = RedisState(f"redis://127.0.0.1:{server.sockets[0].getsockname()[1]}/0")
    t0 = time.monotonic()
    with pytest.raises(Exception) as e:
        await state.ping()
    assert proxy.unreachable(e.value) == "Redis" and time.monotonic() - t0 < 3
    for w in held:
        w.close()
    server.close()


# ------------------------------------------------------------------ a stored configuration that doesn't load
@pytest.mark.parametrize("allowed", [False, True])
async def test_a_stored_configuration_that_doesnt_load_fails_readiness(cfg, monkeypatch, allowed):
    if allowed:
        monkeypatch.setenv("MERITORDER_ALLOW_FILE_CONFIG", "1")
    store, state = MemoryStore(), MemoryState()
    await store.save_config({**copy.deepcopy(TEST_CONFIG), "teams": {"default": {"budget_usd_month": "lots"}}}, "root", "broken")
    gw = build_gateway(cfg, store=store, state=state)
    gw.file_raw = copy.deepcopy(TEST_CONFIG)
    app = create_app(gateway=gw)
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/readyz")
        assert (r.status_code, r.json()["status"]) == ((200, "degraded") if allowed else (503, "unavailable"))
        assert "can't be loaded" in r.json()["config"] and "lots" not in r.text
        assert (await c.get("/healthz")).status_code == 200  # alive: a restart wouldn't help
    with pytest.raises(ConfigError, match="version 1") if not allowed else _nothing():
        follower = ConfigFollower(store, cfg=cfg)
        follower.file_raw = TEST_CONFIG
        assert await follower.current() is cfg


class _nothing:
    def __enter__(self): ...
    def __exit__(self, *a): ...


# ------------------------------------------------------------------ a configuration change under running requests
def http_backends(**over) -> dict:
    return {"up": {"kind": "api", "format": "openai", "base_url": "http://127.0.0.1:9/v1", "auth": {"type": "none"}, **over},
            "other": {"kind": "api", "format": "openai", "base_url": "http://127.0.0.1:9/v1", "auth": {"type": "none"}}}


def test_only_changed_backends_are_rebuilt():
    class Cfg:
        def __init__(self, **over):
            self.backends = [BackendConfig(name=n, **b) for n, b in http_backends(**over).items()]

    current = build_backends(Cfg())
    current["up"].record_failure(time.time(), None, 401)
    same = build_backends(Cfg(), current)
    assert same["up"] is current["up"] and not same["up"].healthy(time.time())  # the breaker knows what it knew
    changed = build_backends(Cfg(timeout_seconds=5), same)
    assert changed["up"] is not same["up"] and changed["up"].healthy(time.time()) and changed["other"] is same["other"]


async def test_a_replaced_backend_closes_when_its_last_stream_ends(gateway, monkeypatch):
    monkeypatch.setattr(proxy, "RETIRED_GRACE", 0.05)
    go = asyncio.Event()

    async def upstream(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\nconnection: close\r\n\r\ndata: {\"a\": 1}\n\n")
        await writer.drain()
        await go.wait()
        writer.write(b"data: {\"a\": 2}\n\ndata: [DONE]\n\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(upstream, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
    backends = {**copy.deepcopy(TEST_CONFIG["backends"]), **http_backends(base_url=url)}
    await gateway.apply_config(config(backends=backends), 2)
    old = gateway.backends["up"]
    resp = await old.send({"model": "m", "messages": []}, True, {})
    events = resp.events.__aiter__()
    assert (await events.__anext__()).json() == {"a": 1} and old.open_requests() == 1
    await gateway.apply_config(config(backends={**backends, "up": {**backends["up"], "timeout_seconds": 5}}), 3)
    assert gateway.backends["up"] is not old
    await asyncio.sleep(0.3)  # well past the grace: still open, because of the stream
    go.set()
    assert [e.json() async for e in events][0] == {"a": 2}
    await resp.aclose()
    assert old.open_requests() == 0
    for _ in range(50):
        if all(c.is_closed for c in old.pools.made()):
            break
        await asyncio.sleep(0.02)
    assert old.pools.made() and all(c.is_closed for c in old.pools.made())
    server.close()


# ------------------------------------------------------------------ spend spikes and team webhooks
async def spender(store, user: str, now, hour: float, before: float = 0.0, days: int = 30, team: str = "default") -> None:
    await store.record(ledger_row(user_id=user, team=team, actual_cost=hour, ts=now - timedelta(minutes=5)))
    if before:
        for d in (1, 2, 3, days):
            await store.record(ledger_row(user_id=user, team=team, actual_cost=before, ts=now - timedelta(days=d)))


async def test_spike_rules(store, state):
    now = datetime.now(UTC)
    cfg = config(teams={"default": {}, "research": {"spend_spikes": {"factor": 3, "min_usd": 100}}, "quiet": {"spend_spikes": {"enabled": False}}})
    await spender(store, "new", now, 400.0)  # their first day
    await spender(store, "busy", now, 15.0, before=5.0)  # an ordinary hour of Claude Code
    await spender(store, "looping", now, 60.0, before=5.0)
    await spender(store, "researcher", now, 60.0, before=5.0, team="research")
    await spender(store, "silenced", now, 500.0, before=5.0, team="quiet")
    await store.rollup()
    sent = await alerts.check_spikes(cfg, store, state, now)
    assert len(sent) == 1 and "looping" in sent[0]
    assert (await state.recent_alerts(5))[0]["level"] == "warning"
    assert await alerts.check_spikes(cfg, store, state, now + timedelta(minutes=1)) == []  # once a day
    cfg.safeguards.spend_spikes = SpendSpikes(new_person_days=0)
    assert any("new" in m for m in await alerts.check_spikes(cfg, store, state, now))


async def test_a_team_with_its_own_webhook(monkeypatch):
    posted, broken = [], {"https://team.example/h"}

    async def post(url, text):
        posted.append((url, text))
        return url not in broken

    monkeypatch.setattr(alerts, "_post", post)
    monkeypatch.setenv("MERITORDER_ALERT_WEBHOOK_URL", "https://org.example/h")
    monkeypatch.setenv("MERITORDER_TEAM_WEBHOOK_ENG", "https://team.example/h")
    cfg = config(teams={"default": {}, "eng": {"alert_webhook_env": "MERITORDER_TEAM_WEBHOOK_ENG", "budget_usd_month": 10}})
    store, state, now = MemoryStore(), MemoryState(), datetime.now(UTC)
    await store.record(ledger_row(user_id="bo", team="eng", actual_cost=9.0))
    assert len(await alerts.check_budgets(cfg, store, state, now)) == 1
    await alerts.notify("the organization's", state=state)
    assert [u for u, _ in posted] == ["https://team.example/h", "https://org.example/h"]
    # What the team's didn't take goes there again, never to the organization's; the URL itself isn't kept in Redis.
    assert "team.example" not in str(await state.hgetall_json(alerts.UNDELIVERED))
    posted.clear()
    assert await alerts.retry_undelivered(state) == 0 and [u for u, _ in posted] == ["https://team.example/h"]
    broken.clear()
    assert await alerts.retry_undelivered(state) == 1


def test_a_saved_configuration_names_only_a_team_webhook_variable():
    def problems(env):
        return secret_problems({"teams": {"eng": {"alert_webhook_env": env}}})

    assert not problems("MERITORDER_TEAM_WEBHOOK_ENG")
    assert problems("ANTHROPIC_API_KEY") and problems("MERITORDER_DATABASE_URL") and problems("${X}")


# ------------------------------------------------------------------ metrics
async def test_waiting_ledger_rows_are_a_gauge(gateway, client):
    gateway.ledger_queue.rows.append({"id": "x"})
    try:
        assert "\nmeritorder_ledger_rows_waiting 1\n" in (await client.get("/metrics")).text
    finally:
        gateway.ledger_queue.rows.clear()


async def test_the_worker_says_when_it_last_finished_and_what_failed(monkeypatch, caplog):
    store, state = MemoryStore(), MemoryState()
    store.kind = "postgres"
    seen = {}

    async def serve(metrics, port):
        seen["metrics"] = metrics

        class Server:
            def close(self): ...
        return Server()

    async def broken(*a, **kw):
        raise RuntimeError("no")

    async def nothing(*a, **kw): ...

    async def idle(*a, **kw):
        await asyncio.sleep(60)

    monkeypatch.setattr(worker, "make_store", lambda url: store)
    monkeypatch.setattr(worker, "make_state", lambda url: state)
    monkeypatch.setattr(worker, "serve_metrics", serve)
    monkeypatch.setattr(worker, "check_budgets", broken)
    for name in ("eval_loop", "load_test_loop", "batch_loop", "copy_loop"):
        monkeypatch.setattr(worker, name, idle)
    for name in ("ensure_partitions", "rollup", "purge_mcp_calls"):
        monkeypatch.setattr(store, name, nothing, raising=False)
    for cls in ("PriceRefresher", "QualityRefresher", "BillRefresher", "RouterTrainer", "BenchmarkWatcher"):
        monkeypatch.setattr(worker, cls, lambda: type("Job", (), {"maybe": nothing})())
    started = time.time()
    task = asyncio.create_task(worker.run_worker(cfg=config(), interval=0.05, metrics_port=1))
    await asyncio.sleep(0.5)
    text = seen["metrics"].render()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    last = float(text.split("meritorder_worker_last_cycle_timestamp_seconds ")[-1].split("\n")[0])
    assert last > started and 'meritorder_worker_step_failures_total{step="budget alerts"}' in text
    assert store.command_timeout == 900.0


