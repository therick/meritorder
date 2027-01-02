"""Kill switches, ending credentials, and word of both reaching every gateway (stops.py, decision 125)."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from conftest import ADMIN_KEY, LEAD_KEY, TEST_KEY, auth
from test_cli import LiveGateway, isolated  # noqa: F401
from test_console_login import CONSOLE

from meritorder import accounts, cli, stops
from meritorder.auth import AuthError, Authenticator


@pytest.fixture
def durable(gateway, monkeypatch):
    monkeypatch.setattr(accounts, "SCRYPT_N", 2**10)
    gateway.store.kind = "postgres"
    return gateway


async def chat(client, key=TEST_KEY, model="small", path="/v1/chat/completions", **more):
    return await client.post(path, json={"model": model, "max_tokens": 50, "messages": [{"role": "user", "content": "hi"}], **more}, headers=auth(key))


async def stop(client, kind, name="all", **more):
    r = await client.post("/v1/admin/stops", json={"kind": kind, "name": name, **more}, headers=auth(ADMIN_KEY))
    assert r.status_code == 200, r.text
    return r.json()["stops"]


@pytest.mark.parametrize(("kind", "name"), [("all", "all"), ("user", "alice"), ("team", "default")])
async def test_stopping_who(client, durable, kind, name):
    got = await stop(client, kind, name, reason="leaked key")
    assert [(s["kind"], s["name"], s["by"]) for s in got] == [(kind, name, "root")]
    for path in ("/v1/chat/completions", "/v1/messages"):
        r = await chat(client, path=path)
        assert r.status_code == 403 and "by an admin: leaked key" in r.json()["error"]["message"], r.text
    assert (await client.get("/v1/models", headers=auth(TEST_KEY))).status_code == 403
    assert (await client.get("/v1/reports/me", headers=auth(TEST_KEY))).status_code == 200  # they can still see why in the console
    assert "stopped" in (await durable.state.recent_alerts())[0]["text"]
    r = await client.delete(f"/v1/admin/stops/{kind}/{name}", headers=auth(ADMIN_KEY))
    assert r.json() == {"stops": []} and (await chat(client)).status_code == 200
    got = [e["action"] for e in await durable.store.audit_events()]
    assert got == ["stop.lift", "stop.set"]


async def test_stopping_a_model_and_a_backend(client, durable):
    await stop(client, "model", "small", reason="bad answers")
    r = await chat(client)
    assert r.status_code == 403 and "model 'small' is stopped by an admin: bad answers" in r.text
    auto = await chat(client, model="auto")
    assert auto.status_code == 200 and auto.headers["x-meritorder-model"] != "small"
    await durable.apply_config(durable.cfg, 7)  # a new configuration doesn't lift it
    assert (await chat(client)).status_code == 403
    await client.delete("/v1/admin/stops/model/small", headers=auth(ADMIN_KEY))
    ok = await chat(client)
    assert ok.status_code == 200
    for b in {r.backend for r in durable.cfg.model("small").routes}:
        await stop(client, "backend", b, reason="their incident")
    r = await chat(client)
    assert r.status_code >= 400 and "stopped by an admin: their incident" in r.text


async def test_names_are_checked_and_only_admins_may(client, durable):
    for kind, name in (("model", "smal"), ("team", "nope"), ("backend", "nope"), ("user", "nobody"), ("tool_server", "nope")):
        assert (await client.post("/v1/admin/stops", json={"kind": kind, "name": name}, headers=auth(ADMIN_KEY))).status_code == 404, kind
    assert (await client.post("/v1/admin/stops", json={"kind": "user"}, headers=auth(ADMIN_KEY))).status_code == 422
    for key in (TEST_KEY, LEAD_KEY):
        assert (await client.post("/v1/admin/stops", json={"kind": "all"}, headers=auth(key))).status_code == 403
        assert (await client.get("/v1/admin/stops", headers=auth(key))).status_code == 403
        assert (await client.post("/v1/admin/revoke", json={"everyone": True}, headers=auth(key))).status_code == 403
    assert (await client.delete("/v1/admin/stops/all/all", headers=auth(ADMIN_KEY))).status_code == 404
    assert (await client.post("/v1/admin/revoke", json={"everyone": True, "user": "x"}, headers=auth(ADMIN_KEY))).status_code == 422


async def test_a_stop_with_an_end(client, durable, monkeypatch):
    await stop(client, "model", "small", minutes=10)
    assert (await chat(client)).status_code == 403
    now = time.time()
    monkeypatch.setattr(stops.time, "time", lambda: now + 601)
    await stops.load(durable)
    assert durable.cfg.team("default").allows_model("small") and durable.stops.active() == {}


async def test_a_restart_or_an_emptied_redis_keeps_it(client, durable):
    await stop(client, "all")
    await durable.state.set_json("stops", None)
    durable.stops.doc = {}
    await stops.load(durable)
    assert durable.stops.why("all") and (await durable.state.get_json("stops"))


async def test_ending_credentials(client, durable):
    made = (await client.post("/v1/admin/keys", json={"user": "sam", "team": "default"}, headers=auth(ADMIN_KEY))).json()["api_key"]
    other = (await client.post("/v1/admin/keys", json={"user": "kit", "team": "ops"}, headers=auth(ADMIN_KEY))).json()["api_key"]
    assert (await chat(client, made)).status_code == 200 and (await chat(client, other)).status_code == 200
    r = (await client.post("/v1/admin/revoke", json={"user": "sam"}, headers=auth(ADMIN_KEY))).json()
    assert r["keys"] == 1 and r["not_ended"] == []
    assert (await chat(client, made)).status_code == 401 and (await chat(client, other)).status_code == 200
    r = (await client.post("/v1/admin/revoke", json={"team": "ops"}, headers=auth(ADMIN_KEY))).json()
    assert r["keys"] == 1 and (await chat(client, other)).status_code == 401


async def test_ending_everyones_keeps_the_admin_who_did_it(client, durable):
    for who in ("boss@example.com", "pat@example.com"):
        link = (await client.post("/v1/admin/invites", json={"email": who, "role": "admin"}, headers=auth(ADMIN_KEY))).json()["token"]
        async with httpx.AsyncClient(transport=client._transport, base_url=str(client.base_url)) as c:
            assert (await c.post("/auth/invite/accept", json={"token": link, "password": "correct horse battery"}, headers=CONSOLE)).status_code == 200
            cookie = dict(c.cookies)
        if who == "boss@example.com":
            boss = cookie
    async with httpx.AsyncClient(transport=client._transport, base_url=str(client.base_url), cookies=boss) as c:
        r = (await c.post("/v1/admin/revoke", json={"everyone": True}, headers=CONSOLE)).json()
        assert r["sessions"] == 1 and {"alice", "root"} <= set(r["not_ended"]) and "config file" in r["note"]
        assert (await c.get("/v1/admin/stops")).status_code == 200
    async with httpx.AsyncClient(transport=client._transport, base_url=str(client.base_url), cookies=cookie) as c:
        assert (await c.get("/v1/admin/stops")).status_code == 401


async def test_another_gateway_hears_of_it(client, durable):
    """Two gateways on one Redis and Postgres: a key ended at one stops at the other at its next round, not a minute later."""
    if not hasattr(durable.state, "r"):
        pytest.skip("needs Redis")
    from meritorder.proxy import Gateway

    other = Gateway(durable.cfg, durable.store, durable.state, durable.backends, durable.router, Authenticator(durable.cfg, durable.store))
    await other.announcements.hear(other)
    made = (await client.post("/v1/admin/keys", json={"user": "sam"}, headers=auth(ADMIN_KEY))).json()
    await other.authn.authenticate(auth(made["api_key"]))
    await client.delete(f"/v1/admin/keys/{made['id']}", headers=auth(ADMIN_KEY))
    await other.authn.authenticate(auth(made["api_key"]))  # cached there
    await other.announcements.hear(other)
    with pytest.raises(AuthError):
        await other.authn.authenticate(auth(made["api_key"]))
    assert other.announcements.outbox == []  # heard, not told again
    await stop(client, "user", "alice")
    await stops.load(other)
    with pytest.raises(AuthError, match="stopped by an admin"):
        await other.authn.authenticate(auth(TEST_KEY))


async def test_unsent_word_is_kept(durable):
    async def down(news):
        raise OSError

    durable.state.announce = down
    durable.authn.forget("k1")
    with pytest.raises(OSError):
        await durable.announcements.send(durable.state)
    assert durable.announcements.outbox == [("key", "k1")]


def test_an_answer_under_way_is_cut(cfg):
    """Over a real connection: a stream ends when its person is stopped, and its ledger row says so."""
    with LiveGateway(cfg) as g:
        g.gw.store.kind = "postgres"
        slow_streams(g.gw)
        t0 = time.monotonic()
        with httpx.stream("POST", g.url + "/v1/chat/completions", headers=auth(TEST_KEY), timeout=20,
                          json={"model": "small", "stream": True, "messages": [{"role": "user", "content": "hi"}]}) as r:
            assert r.status_code == 200
            lines = r.iter_lines()
            next(lines)
            s = httpx.post(g.url + "/v1/admin/stops", json={"kind": "user", "name": "alice"}, headers=auth(ADMIN_KEY))
            assert s.status_code == 200
            for _ in lines:
                pass
        assert time.monotonic() - t0 < 10
        for _ in range(100):
            if g.gw.store.ledger:
                break
            time.sleep(0.02)
        row = g.gw.store.ledger[-1]
        assert (row["status"], row["error"]) == (499, "stopped by an admin") and not g.gw.stopping and g.gw.running == {}


def slow_streams(gw) -> None:
    for b in gw.backends.values():
        send = b.send

        async def slow(*a, _send=send, **k):
            up = await _send(*a, **k)
            if up.events is not None:
                events = up.events

                async def drip():
                    n = 0
                    async for e in events:
                        yield e
                        n += 1
                        if n > 2:
                            await asyncio.sleep(30)

                up.events = drip()
            return up

        b.send = slow


def test_the_command_line(cfg, capsys):
    with LiveGateway(cfg) as g:
        g.gw.store.kind = "postgres"
        at = ["--gateway", g.url, "--key", ADMIN_KEY]
        cli.main(["stop", *at])
        assert "nothing is stopped" in capsys.readouterr().out
        cli.main(["stop", "user", "alice", "--reason", "lost laptop", "--minutes", "30", *at])
        out = capsys.readouterr().out
        assert "stopped: user alice, by root, until" in out and "lost laptop" in out
        cli.main(["resume", "user", "alice", *at])
        assert "nothing is stopped" in capsys.readouterr().out
        cli.main(["stop", "all", *at])
        assert "stopped: everything, by root" in capsys.readouterr().out
        cli.main(["resume", "all", *at])
        with pytest.raises(SystemExit, match="say what to stop"):
            cli.main(["stop", "user", *at])
        with pytest.raises(SystemExit, match="404"):
            cli.main(["stop", "model", "nope", *at])
        with pytest.raises(SystemExit, match="login --admin"):
            cli.main(["stop", "all", "--gateway", g.url, "--key", TEST_KEY])
        with pytest.raises(SystemExit, match="add --yes"):
            cli.main(["revoke", "--everyone", *at])
        capsys.readouterr()
        cli.main(["revoke", "--user", "alice", *at])
        assert "still working, from the config file: alice" in capsys.readouterr().out
