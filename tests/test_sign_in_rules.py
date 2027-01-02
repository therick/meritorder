"""Who may come in, what keys may be made, and the address the gateway answers as (decision 126)."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest
from conftest import ADMIN_KEY, TEST_KEY, auth
from test_console_login import CONSOLE
from test_oidc import idp, oidc_cfg, token  # noqa: F401

from meritorder import accounts, app, cli, twofactor
from meritorder.auth import Authenticator, check_public_urls, public_base

SCIM = {"authorization": "Bearer scim-secret", "content-type": "application/scim+json"}
CHAT = {"model": "small", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture
def durable(gateway, monkeypatch):
    monkeypatch.setattr(accounts, "SCRYPT_N", 2**10)
    gateway.store.kind = "postgres"
    return gateway


@pytest.fixture
def sso(idp, oidc_cfg, durable):  # noqa: F811
    durable.cfg.auth.oidc = oidc_cfg
    durable.authn = Authenticator(durable.cfg, durable.store)
    return durable


async def exchange(client, **claims):
    return await client.post("/auth/exchange", json={"id_token": token(claims)})


async def bearer(client, **claims):
    return await client.post("/v1/chat/completions", json=CHAT, headers=auth(token(claims)))


async def test_only_people_in_a_required_group(client, sso):
    sso.cfg.auth.oidc.required_groups = ["G-Eng", "g-ops"]
    assert (await exchange(client)).status_code == 200 and (await bearer(client)).status_code == 200
    for way in (exchange, bearer):
        r = await way(client, oid="oid-eve", groups=["g-sales"])
        assert r.status_code == 403 and "a group that may use this gateway" in r.text
        r = await way(client, oid="oid-eve", groups=None)
        assert r.status_code == 403
    assert await sso.store.get_user("oid-eve") is None
    r = await client.post("/auth/exchange", json={"id_token": token({"_claim_names": {"groups": "src1"}, "oid": "oid-many"}, groups=None)})
    assert r.status_code == 403 and "too many groups" in r.text  # Entra's overage: refused, not let in


async def test_only_people_the_directory_sent(client, sso):
    sso.cfg.auth.oidc.require_provisioned = True
    for way in (exchange, bearer):
        r = await way(client)
        assert r.status_code == 403 and "haven't been given access" in r.text
    await sso.store.upsert_user("oid-alice", "default", "user", "alice@example.com")
    assert (await exchange(client)).status_code == 200 and (await bearer(client)).status_code == 200


async def test_an_identity_token_used_directly_makes_a_record_that_can_be_disabled(client, sso):
    assert (await bearer(client)).status_code == 200
    user = await sso.store.get_user("oid-alice")
    assert (user["team"], user["email"]) == ("eng", "alice@example.com")
    assert (await client.patch("/v1/admin/users/oid-alice", json={"disabled": True}, headers=auth(ADMIN_KEY))).status_code == 200
    assert (await bearer(client)).status_code == 401


async def test_the_directory_doesnt_undo_an_admins_decision(client, durable, monkeypatch):
    monkeypatch.setenv("MERITORDER_SCIM_TOKEN", "scim-secret")
    await client.post("/scim/v2/Users", headers=SCIM, json={"externalId": "oid-pat", "userName": "pat@example.com", "active": True})

    async def scim(active):
        r = await client.patch("/scim/v2/Users/oid-pat", headers=SCIM, json={"Operations": [{"op": "replace", "value": {"active": active}}]})
        return r.json()["active"]

    async def admin(disabled):
        assert (await client.patch("/v1/admin/users/oid-pat", json={"disabled": disabled}, headers=auth(ADMIN_KEY))).status_code == 200

    assert (await scim(False), await scim(True)) == (False, True)  # what the directory did, it undoes
    await admin(True)
    assert await scim(True) is False
    assert await scim(False) is False and await scim(True) is False  # nor by way of its own deactivation
    row = next(u for u in (await client.get("/v1/admin/users", headers=auth(ADMIN_KEY))).json()["users"] if u["id"] == "oid-pat")
    assert row["disabled_by"] == "root"
    await admin(False)
    assert (await durable.store.get_user("oid-pat"))["disabled_by"] is None
    assert (await scim(False), await scim(True)) == (False, True)


async def test_disabling_someone_ends_their_keys_for_good(client, durable):
    key = (await client.post("/v1/admin/keys", json={"user": "sam"}, headers=auth(ADMIN_KEY))).json()["api_key"]
    for off in (True, False):
        await client.patch("/v1/admin/users/sam", json={"disabled": off}, headers=auth(ADMIN_KEY))
    assert (await client.get("/v1/reports/me", headers=auth(key))).status_code == 401


async def test_two_scim_secrets_while_one_is_changed(client, monkeypatch):
    monkeypatch.setenv("MERITORDER_SCIM_TOKEN", "new-secret")
    assert (await client.get("/scim/v2/Users", headers=SCIM)).status_code == 401
    monkeypatch.setenv("MERITORDER_SCIM_TOKEN_PREVIOUS", "scim-secret")
    for secret in ("new-secret", "scim-secret"):
        assert (await client.get("/scim/v2/Users", headers={"authorization": f"Bearer {secret}"})).status_code == 200
    assert (await client.get("/scim/v2/Users", headers={"authorization": "Bearer "})).status_code == 401
    monkeypatch.delenv("MERITORDER_SCIM_TOKEN")
    assert (await client.get("/scim/v2/Users", headers=SCIM)).status_code == 404


async def test_the_key_policy_binds_admins_too(client, durable):
    policy = durable.cfg.auth.keys
    policy.max_days, policy.allow_admin_role, policy.known_people_only = 90, False, True
    await durable.store.upsert_user("sam", "default", "user")

    async def make(**body):
        r = await client.post("/v1/admin/keys", json={"user": "sam", **body}, headers=auth(ADMIN_KEY))
        return r.status_code, r.text

    assert (await make())[0] == 201
    for body, why in (({"expires_days": 91}, "at most 90 days"), ({"expires_days": None}, "at most 90 days"), ({"role": "admin"}, "admin role"),
                      ({"user": "nobody"}, "nobody called 'nobody'")):
        status, text = await make(**body)
        assert status == 403 and why in text, body


async def test_rotating_a_key_leaves_time_to_change_over(client, durable):
    old = (await client.post("/v1/admin/keys", json={"user": "ci", "name": "deploys", "expires_days": 30, "tags": {"app": "ci"}}, headers=auth(ADMIN_KEY))).json()
    r = await client.post(f"/v1/admin/keys/{old['id']}/rotate", json={"overlap_hours": 2}, headers=auth(ADMIN_KEY))
    new = r.json()
    assert r.status_code == 201 and new["id"] != old["id"]
    for key in (old, new):
        assert (await client.get("/v1/reports/me", headers=auth(key["api_key"]))).status_code == 200
    rows = {k["id"]: k for k in await durable.store.list_keys(user_id="ci")}
    assert rows[old["id"]]["expires_at"] < datetime.now(UTC) + timedelta(hours=2, minutes=1)
    assert rows[new["id"]]["expires_at"] > datetime.now(UTC) + timedelta(days=29)
    assert rows[new["id"]]["tags"] == {"app": "ci"} and rows[new["id"]]["name"] == "deploys"
    again = (await client.post(f"/v1/admin/keys/{new['id']}/rotate", json={"overlap_hours": 0}, headers=auth(ADMIN_KEY))).json()
    assert (await client.get("/v1/reports/me", headers=auth(new["api_key"]))).status_code == 401
    assert (await client.post(f"/v1/admin/keys/{new['id']}/rotate", json={}, headers=auth(ADMIN_KEY))).status_code == 409
    assert (await client.post(f"/v1/admin/keys/{again['id']}/rotate", json={}, headers=auth(TEST_KEY))).status_code == 403


async def test_signing_in_again_ends_this_computers_last_key(client, sso):
    first = (await exchange(client)).json()["api_key"]
    other_computer = (await exchange(client)).json()["api_key"]
    service = (await client.post("/v1/admin/keys", json={"user": "oid-alice", "name": "ci"}, headers=auth(ADMIN_KEY))).json()["api_key"]
    for old in (first, service):  # only a key from a sign-in is ended
        assert (await client.post("/auth/exchange", json={"id_token": token(), "replaces_key": old})).status_code == 200
    got = [(await client.get("/v1/reports/me", headers=auth(k))).status_code for k in (first, other_computer, service)]
    assert got == [401, 200, 200]
    r = await client.post("/auth/exchange", json={"id_token": token({"oid": "oid-bob", "preferred_username": "b@example.com"}), "replaces_key": other_computer})
    assert r.status_code == 200 and (await client.get("/v1/reports/me", headers=auth(other_computer))).status_code == 200  # not Bob's to end


def test_the_saved_key_goes_only_to_its_own_gateway(monkeypatch):
    monkeypatch.setattr(cli, "saved", lambda: {"gateway": "https://llm.example.com/", "api_key": "mo-old"})
    assert cli._replaces("https://llm.example.com") == {"replaces_key": "mo-old"}
    assert cli._replaces("https://other.example.com") == {}
    monkeypatch.setattr(cli, "saved", lambda: {"gateway": "https://llm.example.com", "sign_in": "browser"})
    assert cli._replaces("https://llm.example.com") == {}


async def test_emergency_accounts_only(client, durable):
    durable.cfg.auth.local.only = ["Break.Glass@example.com"]

    async def invite(email):
        return await client.post("/v1/admin/invites", json={"email": email, "role": "admin"}, headers=auth(ADMIN_KEY))

    assert (await invite("pat@example.com")).status_code == 403
    link = (await invite("break.glass@example.com")).json()["token"]
    creds = {"email": "break.glass@example.com", "password": "correct horse battery"}
    assert (await client.post("/auth/invite/accept", json={"token": link, "password": creds["password"]}, headers=CONSOLE)).status_code == 200
    assert (await client.post("/auth/login", json=creds, headers=CONSOLE)).status_code == 200
    link = (await client.post("/v1/admin/users/break.glass@example.com/reset", headers=auth(ADMIN_KEY))).json()["token"]
    durable.cfg.auth.local.only = ["someone.else@example.com"]
    assert (await client.post("/auth/login", json=creds, headers=CONSOLE)).status_code == 401
    assert (await client.post("/auth/invite/accept", json={"token": link, "password": creds["password"]}, headers=CONSOLE)).status_code == 403
    assert (await client.post("/v1/admin/users/break.glass@example.com/reset", headers=auth(ADMIN_KEY))).status_code == 403


async def test_a_password_alone_is_a_users_until_two_factor_is_on(client, durable):
    durable.cfg.auth.local.require_two_factor = True
    link = (await client.post("/v1/admin/invites", json={"email": "boss@example.com", "role": "admin"}, headers=auth(ADMIN_KEY))).json()["token"]
    creds = {"email": "boss@example.com", "password": "correct horse battery"}
    await client.post("/auth/invite/accept", json={"token": link, "password": creds["password"]}, headers=CONSOLE)

    async def role():
        return (await client.get("/auth/session")).json()["role"]

    assert await role() == "user"
    await client.post("/auth/login", json=creds, headers=CONSOLE)
    assert await role() == "user"
    assert (await client.post("/auth/exchange", json={**creds, "admin": True})).json()["role"] == "user"
    setup = (await client.post("/auth/two-factor/setup", json={"password": creds["password"]}, headers=CONSOLE)).json()
    code = twofactor.code_at(setup["secret"], int(time.time()) // twofactor.STEP)
    r = await client.post("/auth/two-factor/enable", json={"code": code}, headers=CONSOLE)
    assert r.status_code == 200, r.text
    recovery = r.json()["recovery_codes"][0]
    assert (await client.post("/auth/login", json={**creds, "code": recovery}, headers=CONSOLE)).status_code == 200
    assert await role() == "admin"
    assert (await client.post("/auth/two-factor/disable", json={"password": creds["password"]}, headers=CONSOLE)).status_code == 403


def test_the_address_the_gateway_answers_as(monkeypatch):
    forged = {"host": "gw:8080", "x-forwarded-host": "evil.example", "x-forwarded-proto": "https"}
    assert public_base(forged) == "https://evil.example"
    monkeypatch.setenv("MERITORDER_PUBLIC_URL", "https://console.example.com, https://llm.example.com/")
    check_public_urls()
    assert public_base(forged) == "https://console.example.com"
    assert public_base({"host": "LLM.example.com"}) == "https://llm.example.com"
    for bad in ("llm.example.com", "https://llm.example.com/path", "ftp://x"):
        monkeypatch.setenv("MERITORDER_PUBLIC_URL", bad)
        with pytest.raises(ValueError, match="MERITORDER_PUBLIC_URL"):
            check_public_urls()


async def test_a_forged_host_gets_neither_links_nor_cross_site_changes(client, monkeypatch):
    monkeypatch.setenv("MERITORDER_PUBLIC_URL", "https://llm.example.com")
    evil = {"x-forwarded-host": "evil.example", "x-forwarded-proto": "https"}
    meta = (await client.get("/.well-known/oauth-authorization-server", headers=evil)).json()
    assert "evil" not in str(meta) and meta["issuer"] == "https://llm.example.com"
    login = {"email": "a@example.com", "password": "x"}
    r = await client.post("/auth/login", json=login, headers={**CONSOLE, **evil, "origin": "https://evil.example"})
    assert r.status_code == 403 and "another site" in r.text
    r = await client.post("/auth/login", json=login, headers={**CONSOLE, "origin": "https://llm.example.com"})
    assert r.status_code == 401


def test_start_up_says_what_goes_around_sso(sso, monkeypatch):
    said = app.sign_in_warnings(sso)
    assert any("'root' has the admin role" in s for s in said) and any("MERITORDER_PUBLIC_URL" in s for s in said)
    monkeypatch.setenv("MERITORDER_PUBLIC_URL", "https://llm.example.com")
    assert not any("PUBLIC_URL" in s for s in app.sign_in_warnings(sso))
    sso.cfg.auth.oidc = None
    assert app.sign_in_warnings(sso) == []


def test_a_limit_made_of_blanks_is_an_error_not_an_open_door():
    from meritorder.config import LocalAccountsConfig, OIDCConfig

    with pytest.raises(ValueError, match="only blanks"):
        OIDCConfig(issuer="https://login.example.com", client_id="x", required_groups=[""])
    with pytest.raises(ValueError, match="only blanks"):
        LocalAccountsConfig(only=[" "])
    assert OIDCConfig(issuer="https://login.example.com", client_id="x", required_groups=["g ", ""]).required_groups == ["g"]
