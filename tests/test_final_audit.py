"""What the last audit before the pilot found (January 2, 2027), each with the way it went wrong."""

from __future__ import annotations

import copy
import time
from pathlib import Path

import pytest
import yaml
from conftest import ADMIN_KEY, TEST_CONFIG, TEST_KEY, auth
from test_console_login import CONSOLE
from test_pilot_review import chat, key_for, make, stop  # noqa: F401

from meritorder import accounts, stops, trail
from meritorder.auth import hash_key
from meritorder.config import OIDCConfig, build_config

ROOT = Path(__file__).resolve().parents[1]
ENTRA = "https://login.microsoftonline.com/00000000-0000-0000-0000-000000000000/v2.0"


async def test_only_googles_client_secret_is_ever_given_out(client, gateway):
    """The Azure values put Entra's secret where GET /auth/config, which needs no key, handed it to anyone."""
    for issuer, shown in ((ENTRA, False), ("https://accounts.google.com", True)):
        gateway.cfg.auth.oidc = OIDCConfig(issuer=issuer, client_id="x", public_client_secret="the-secret", hosted_domains=["example.com"])
        assert ("the-secret" in (await client.get("/auth/config")).text) is shown, issuer
    data = yaml.safe_load((ROOT / "deploy/azure/values.yaml").read_text())["externalSecret"]["data"]
    names = {d["secretKey"] for d in data}
    assert "MERITORDER_OIDC_BROWSER_CLIENT_SECRET" in names and "MERITORDER_OIDC_CLIENT_SECRET" not in names


def test_every_host_that_isnt_listed_is_named_at_once(monkeypatch):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"] |= {n: {"format": "openai", "base_url": f"https://{n}.example/v1", "auth": {"value_env": "X"}} for n in ("one", "two")}
    monkeypatch.setenv("MERITORDER_UPSTREAM_HOSTS", "nothing.example")
    with pytest.raises(ValueError, match="one.example.*two.example"):
        build_config(raw)


@pytest.mark.parametrize("source,host", [
    ({"type": "azure_export", "export": "https://attacker.example/c/d/e", "auth": {"type": "api_key", "value_env": "X"}}, "attacker.example"),
    ({"type": "aws_cur", "export": "s3://someone-elses/prefix/name", "auth": {"type": "aws_sigv4"}}, "s3://someone-elses"),
])
def test_cost_exports_are_held_to_the_list_too(monkeypatch, source, host):
    raw = {**copy.deepcopy(TEST_CONFIG), "billing": {"sources": {"a": source}}}
    build_config(copy.deepcopy(raw))
    monkeypatch.setenv("MERITORDER_UPSTREAM_HOSTS", "api.openai.com")
    with pytest.raises(ValueError, match=f"{host} .billing.sources.a.export"):
        build_config(copy.deepcopy(raw))
    monkeypatch.setenv("MERITORDER_UPSTREAM_HOSTS", host)
    build_config(raw)


async def test_people_are_stopped_by_address_and_in_any_spelling(make):  # noqa: F811
    gw, c = make()
    for uid in ("3f2c-object-id", "ann"):  # one from signing in, one from a directory that sent a nickname
        await gw.store.upsert_user(uid, "default", "user", email="Ann@example.com")
    assert await stop(c, "user", "ann@example.com") == 200
    assert {k for k in gw.stops.doc} == {"user:3f2c-object-id", "user:ann"}
    assert await stop(c, "user", "ALICE") == 200 and "user:alice" in gw.stops.doc  # a config-file person
    assert await chat(c) == 403
    assert await stop(c, "user", "nobody@example.com") == 404
    assert (await c.delete("/v1/admin/stops/user/ann@example.com", headers=auth(ADMIN_KEY))).status_code == 200  # as it was stopped
    assert {k for k in gw.stops.doc} == {"user:alice"}


async def test_ending_credentials_by_address_and_never_for_a_typo(make):  # noqa: F811
    gw, c = make()
    await gw.store.upsert_user("object-id", "default", "user", email="ann@example.com")
    await gw.store.create_key("object-id", "default", "user")
    for body in ({"user": "anne@example.com"}, {"team": "defualt"}):
        assert (await c.post("/v1/admin/revoke", json=body, headers=auth(ADMIN_KEY))).status_code == 404
    r = await c.post("/v1/admin/revoke", json={"user": "ann@example.com"}, headers=auth(ADMIN_KEY))
    assert r.status_code == 200 and r.json()["keys"] == 1


async def test_a_team_nobody_listed_can_be_stopped(make):  # noqa: F811
    gw, c = make(lambda raw: key_for(raw, "mo-unlisted-key-for-tests", "ula", team="unlisted"))
    assert await stop(c, "team", "unlisted") == 200 and await chat(c, key="mo-unlisted-key-for-tests") == 403
    assert await stop(c, "team", "nowhere") == 404


async def test_every_gateway_reads_postgres_now_and_then(make, monkeypatch):  # noqa: F811
    """A stop saved while Redis was away was lost if the gateway that saved it went first."""
    gw, c = make()
    other, _ = make(store=gw.store, state=gw.state)
    await stops.load(other)
    gw.state.down = True
    assert await stop(c, "all") == 200
    gw.state.down = False  # and gw never comes back to send it
    rounds = 0

    async def pause(_):
        nonlocal rounds
        rounds += 1
        if rounds > stops.REREAD_ROUNDS:
            raise KeyboardInterrupt

    monkeypatch.setattr(stops.asyncio, "sleep", pause)
    with pytest.raises(KeyboardInterrupt):
        await stops.follow(other)
    assert other.stops.why("all")


async def test_a_gateway_that_starts_without_redis_keeps_what_postgres_says(make):  # noqa: F811
    gw, c = make()
    assert await stop(c, "all") == 200
    late, _ = make(store=gw.store, state=gw.state)
    gw.state.down = True
    with pytest.raises(ConnectionError):
        await stops.load(late)
    assert late.stops.why("all")


async def test_the_gateways_own_requests_stop_too(make):  # noqa: F811
    from meritorder.auth import Principal
    from meritorder.proxy import GatewayError

    gw, c = make()
    assert await stop(c, "team", "default") == 200
    with pytest.raises(GatewayError, match="stopped by an admin"):
        await gw._handle(Principal("judged-labels:default", "default", "user", internal="judge"),
                         {"model": "small", "messages": [{"role": "user", "content": "hi"}]}, {}, "openai", time.monotonic())


async def test_what_someone_types_as_their_address_isnt_repeated(client, gateway):
    bad = "<!channel> <https://evil.example|reset your password>@x.co"
    for _ in range(trail.FAILED_SIGN_INS):
        await client.post("/auth/login", json={"email": bad, "password": "x"}, headers=CONSOLE)
    events = await gateway.store.audit_events()
    assert {e["actor"] for e in events} == {"an unreadable address"}
    alerts = await gateway.state.recent_alerts()
    assert alerts and not any("evil" in a["text"] or "<" in a["text"] for a in alerts)
    await client.post("/auth/login", json={"email": "ann+test@example.co.uk", "password": "x"}, headers=CONSOLE)
    assert (await gateway.store.audit_events())[0]["actor"] == "ann+test@example.co.uk"


async def test_a_key_isnt_a_way_to_guess_a_password(client, gateway, monkeypatch):
    monkeypatch.setattr(accounts, "SCRYPT_N", 2**10)
    await gateway.store.upsert_user("ann@example.com", "default", "user", email="ann@example.com")
    await gateway.store.set_password("ann@example.com", await accounts.hash_password("correct horse battery"))
    key = (await gateway.store.create_key("ann@example.com", "default", "user"))[1]
    for path, body in (("/auth/password", {"current": "wrong", "new": "another long password"}), ("/auth/two-factor/disable", {"password": "wrong"})):
        got = [(await client.post(path, json=body, headers={**auth(key), **CONSOLE})).status_code for _ in range(accounts.LOGIN_TRIES_PER_ACCOUNT)]
        assert set(got) <= {401, 429}, (path, got)
    r = await client.post("/auth/password", json={"current": "correct horse battery", "new": "another long password"}, headers={**auth(key), **CONSOLE})
    assert r.status_code == 429


async def test_strangers_cant_fill_the_trail(client, gateway, monkeypatch):
    monkeypatch.setattr(trail.time, "time", lambda: 1_800_000_000.0)
    for _ in range(trail.REFUSED_PER_SECOND + 15):
        await client.delete("/v1/admin/keys/x")
    assert len(await gateway.store.audit_events(limit=500)) == trail.REFUSED_PER_SECOND
    await client.post("/v1/admin/stops", json={"kind": "user", "name": "nobody"}, headers=auth(TEST_KEY))  # someone known
    assert (await gateway.store.audit_events())[0]["actor"] == "alice"


async def test_a_laptops_token_used_twice_ends_the_sign_in(gateway, client):
    from datetime import UTC, datetime, timedelta

    from meritorder.oauth import MODELS, SCOPE, new_tokens

    now = datetime.now(UTC)
    for scope, ended in ((MODELS, True), (SCOPE, False)):  # agents may race each other: refused, not ended
        access, refresh = new_tokens(scope)
        await gateway.store.upsert_user("ann", "default", "user")
        await gateway.store.create_grant(user_id="ann", team="default", role="user", client_id="c", client_name="n", access_hash=hash_key(access),
                                         refresh_hash=hash_key(refresh), access_expires_at=now + timedelta(hours=1), expires_at=now + timedelta(days=1))

        async def renew(token):
            return await client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": "c"})

        first = await renew(refresh)
        assert first.status_code == 200
        assert (await renew(refresh)).status_code == 400
        assert ((await renew(first.json()["refresh_token"])).status_code == 400) is ended


def test_a_lifted_stop_with_a_slash_in_its_name_is_named():
    c = trail.Context(method="DELETE", path="/v1/admin/stops/model/openai/gpt-5.6", ip=None, agent=None)
    e = trail.event_of(c, 200)
    assert (e["action"], e["target"]) == ("stop.lift", "model/openai/gpt-5.6") and "lifted" in trail.alert_for(e)


def test_a_token_in_a_url_stays_out_of_the_trail():
    got = trail.changes({}, {"mcp": {"servers": {"x": {"url": "https://tools.example/mcp?token=abc"}, "y": {"url": "https://tools.example/mcp"}}}})
    assert {c["path"]: c["to"] for c in got} == {"mcp.servers.x.url": "(hidden)", "mcp.servers.y.url": "https://tools.example/mcp"}


def test_a_private_key_in_a_tool_result_goes_whole():
    """Only its first line was removed, and the key is in the ones after it."""
    from meritorder.mcp import redact

    key = "-----BEGIN RSA PRIVATE KEY-----\nbm90IGEgcmVhbCBrZXk\nYm9keQ\n-----END RSA PRIVATE KEY-----"
    out, found = redact({"text": f"here:\n{key}\ndone"})
    assert out == {"text": "here:\n[key removed by Merit Order: private_key]\ndone"} and found == {"private_key"}
    cut_off, _ = redact(key[:60])
    assert cut_off == "[key removed by Merit Order: private_key]"


def test_encoded_passwords_are_redacted():
    """The guide named both, and neither was found."""
    import base64

    from meritorder.redact import redact_text

    url = base64.b64encode(b"postgres://app:not-a-real-one@db.example/app").decode()
    assert redact_text(f"data: {url}").startswith("data: [REDACTED:encoded_secret:")
    basic = base64.b64encode(b"admin:not-a-real-one").decode()
    once = redact_text(f"Authorization: Basic {basic}")
    assert once.startswith("Authorization: Basic [REDACTED:basic_auth:") and redact_text(once) == once
    for fine in ("basic configuration settings", "Basic understanding12", "a basic abcdefgh"):
        assert redact_text(fine) == fine
