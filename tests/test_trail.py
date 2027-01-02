"""The audit trail and refused requests (trail.py, decision 124)."""

from __future__ import annotations

import asyncio
import json
import logging
import logging.config

import pytest
from conftest import ADMIN_KEY, LEAD_KEY, TEST_KEY, auth
from test_console_login import CONSOLE

from meritorder import accounts, cli, logs, trail
from meritorder.store import hash_key


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(accounts, "SCRYPT_N", 2**10)


@pytest.fixture
def durable(gateway):
    gateway.store.kind = "postgres"  # keys and accounts need a durable store; in memory, this one stands in for it
    return gateway


async def events(client, **params) -> list[dict]:
    r = await client.get("/v1/admin/audit", params=params, headers=auth(ADMIN_KEY))
    assert r.status_code == 200, r.text
    return r.json()["events"]


async def test_keys_people_and_config_are_recorded(client, durable, caplog):
    caplog.set_level(logging.INFO, "meritorder.audit")
    agent = {**auth(ADMIN_KEY), "user-agent": "curl/8"}
    made = (await client.post("/v1/admin/keys", json={"user": "sam", "role": "admin", "expires_days": None}, headers=agent)).json()
    await client.patch("/v1/admin/users/sam", json={"role": "user", "budget_usd_month": 5}, headers=auth(ADMIN_KEY))
    await client.delete(f"/v1/admin/keys/{made['id']}", headers=auth(ADMIN_KEY))
    got = await events(client)
    assert [e["action"] for e in got] == ["key.revoke", "person.change", "key.create"]
    revoke, change, create = got
    assert (create["actor"], create["actor_role"], create["via"], create["target"], create["outcome"]) == ("root", "admin", "key", "sam", "ok")
    assert create["user_agent"] == "curl/8" and create["ip"] and create["request_id"]
    assert create["detail"]["made_key"] == made["id"] and create["detail"]["role"] == "admin"
    assert {c["path"]: (c["from"], c["to"]) for c in change["detail"]["changes"]}.items() >= \
        {"role": ("admin", "user"), "budget_usd_month": (None, 5.0)}.items()
    assert revoke["detail"]["person"] == "sam"
    alerts = await durable.state.recent_alerts()
    assert alerts[0]["text"].startswith("root made an admin key for sam that never expires") and alerts[0]["level"] == "critical"
    assert made["api_key"] not in json.dumps(got) and made["api_key"] not in caplog.text
    assert [r.fields["action"] for r in caplog.records if r.name == "meritorder.audit"] == ["key.create", "person.change", "key.revoke"]


async def test_refused_changes_are_recorded_too(client, durable):
    assert (await client.post("/v1/admin/keys", json={"user": "eve", "role": "admin"}, headers=auth(TEST_KEY))).status_code == 403
    assert (await client.patch("/v1/admin/users/x", json={"role": "admin"})).status_code == 401
    anon, denied = await events(client)
    assert (denied["actor"], denied["outcome"], denied["status"], denied["action"]) == ("alice", "denied", 403, "key.create")
    assert (anon["actor"], anon["outcome"], anon["action"]) == (None, "denied", "person.change")


async def test_reading_and_checking_arent_changes(client, durable):
    await client.get("/v1/admin/keys", headers=auth(ADMIN_KEY))
    await client.post("/v1/admin/config/validate", json={"yaml": "a: 1"}, headers=auth(ADMIN_KEY))
    await client.post("/v1/chat/completions", json={"model": "small", "messages": [{"role": "user", "content": "hi"}]}, headers=auth(TEST_KEY))
    assert await events(client) == []


async def test_every_changing_route_on_a_watched_path_has_a_name(gateway, client):
    """A new one is recorded anyway, as "POST /v1/admin/…"; this is the reminder to name it, or to say here why not."""
    plain = {"/v1/admin/load-tests", "/v1/admin/load-tests/{run_id}/cancel", "/v1/admin/evals/runs", "/v1/admin/evals/runs/{run_id}",
             "/v1/admin/evals/runs/{run_id}/cancel", "/v1/admin/evals/runs/{run_id}/apply", "/v1/admin/evals", "/v1/admin/router/train",
             "/v1/admin/levels/dismiss", "/v1/admin/quality/refresh", "/v1/admin/prices/refresh", "/auth/two-factor/setup"}
    spec = (await client.get("/openapi.json")).json()["paths"]
    for path, methods in spec.items():
        for m in set(methods) - {"get", "head", "parameters"}:
            if path.startswith(trail.WATCHED) and not path.startswith("/scim/") and path not in trail.CHANGES_NOTHING | plain:
                assert (m.upper(), path) in trail.ACTIONS, f"{m.upper()} {path} has no name in trail.ACTIONS"


async def test_a_saved_config_says_what_changed(client, durable):
    doc = (await client.get("/v1/admin/config/source", headers=auth(ADMIN_KEY))).json()["document"]
    doc["auth"].pop("static_keys")
    doc["safeguards"] = {**(doc.get("safeguards") or {}), "org_budget_usd_month": 123}
    r = await client.put("/v1/admin/config", json={"document": doc, "comment": "cap it"}, headers=auth(ADMIN_KEY))
    assert r.status_code == 200, r.text
    e = (await durable.store.audit_events(action="config."))[0]
    assert e["detail"]["comment"] == "cap it" and e["detail"]["version"] == r.json()["version"]
    assert [c for c in e["detail"]["changes"] if c["path"] == "safeguards.org_budget_usd_month"][0]["to"] == 123
    assert "changed auth, safeguards in the configuration" in (await durable.state.recent_alerts())[0]["text"]


async def test_sign_ins_and_a_burst_of_failures(client, durable):
    link = (await client.post("/v1/admin/invites", json={"email": "pat@example.com"}, headers=auth(ADMIN_KEY))).json()["token"]
    pw = "correct horse battery staple"
    assert (await client.post("/auth/invite/accept", json={"token": link, "password": pw}, headers=CONSOLE)).status_code == 200
    assert (await client.post("/auth/login", json={"email": "pat@example.com", "password": pw}, headers=CONSOLE)).status_code == 200
    for _ in range(trail.FAILED_SIGN_INS):
        await client.post("/auth/login", json={"email": "pat@example.com", "password": "wrong wrong wrong"}, headers=CONSOLE)
    got = await events(client, actor="pat@example.com")
    assert [e["outcome"] for e in got if e["action"] == "sign_in.console"] == ["denied"] * trail.FAILED_SIGN_INS + ["ok"]
    assert got[-1]["action"] == "account.link_used" and got[-1]["detail"]["made_by"] == "root"
    assert pw not in json.dumps(got) and link not in json.dumps(await events(client)) and "wrong wrong" not in json.dumps(got)
    texts = [a["text"] for a in await durable.state.recent_alerts()]
    assert sum("for pat@example.com in 10 minutes" in t for t in texts) == 1


async def test_scim_says_who_became_an_admin(client, durable, monkeypatch):
    from meritorder.config import OIDCConfig

    monkeypatch.setenv("MERITORDER_SCIM_TOKEN", "scim-token")
    durable.cfg.auth.oidc = OIDCConfig(issuer="https://idp.example", client_id="c", role_from_groups={"g-admins": "admin"})
    h = auth("scim-token")
    assert (await client.post("/scim/v2/Users", json={"externalId": "oid-1", "userName": "kim@example.com"}, headers=h)).status_code == 201
    r = await client.post("/scim/v2/Groups", json={"displayName": "Admins", "externalId": "g-admins", "members": [{"value": "oid-1"}]}, headers=h)
    assert r.status_code == 201
    await client.delete("/scim/v2/Users/oid-1", headers=h)
    await client.post("/scim/v2/Users", json={"externalId": "x"}, headers=auth("wrong"))
    bad, removed, group, user = await events(client)
    assert (user["actor"], user["via"], user["action"], user["target"]) == ("SCIM", "scim", "scim.user", "oid-1")
    assert group["action"] == "scim.group" and group["detail"]["made_admin"] == ["oid-1"] and group["detail"]["people"][0]["role"] == "admin"
    assert removed["action"] == "scim.user_removed" and bad["outcome"] == "denied" and bad["actor"] is None
    assert "SCIM made oid-1 an admin" in (await durable.state.recent_alerts())[0]["text"]


async def test_only_admins_read_it_and_it_exports_in_order(client, durable):
    for name in ("a", "b", "c"):
        await client.post("/v1/admin/keys", json={"user": name}, headers=auth(ADMIN_KEY))
    for path in ("/v1/admin/audit", "/v1/admin/audit/export"):
        assert (await client.get(path, headers=auth(LEAD_KEY))).status_code == 403
    page = (await client.get("/v1/admin/audit", params={"limit": 2}, headers=auth(ADMIN_KEY))).json()
    rest = (await client.get("/v1/admin/audit", params={"limit": 2, "before": page["next"]}, headers=auth(ADMIN_KEY))).json()
    assert [e["target"] for e in page["events"] + rest["events"]] == ["c", "b", "a"] and rest["next"] is None
    lines = (await client.get("/v1/admin/audit/export", headers=auth(ADMIN_KEY))).text.splitlines()
    rows = [json.loads(x) for x in lines]
    assert [r["target"] for r in rows] == ["a", "b", "c"]
    again = (await client.get("/v1/admin/audit/export", params={"after": rows[1]["id"]}, headers=auth(ADMIN_KEY))).text.splitlines()
    assert [json.loads(x)["target"] for x in again] == ["c"]


async def test_postgres_refuses_to_change_or_remove_events(client, durable):
    await client.post("/v1/admin/keys", json={"user": "a"}, headers=auth(ADMIN_KEY))
    pool = getattr(durable.store, "pool", None)
    if pool is None:
        pytest.skip("in memory")
    async with pool.acquire() as c:
        for sql in ("UPDATE audit_events SET actor='x'", "DELETE FROM audit_events"):
            with pytest.raises(Exception, match="only be added"):
                await c.execute(sql)


async def test_a_failing_store_doesnt_fail_the_change(client, durable, monkeypatch, caplog):
    caplog.set_level(logging.INFO, "meritorder.audit")

    async def down(event):
        raise OSError("no database")

    monkeypatch.setattr(durable.store, "add_audit_event", down)
    assert (await client.post("/v1/admin/keys", json={"user": "a"}, headers=auth(ADMIN_KEY))).status_code == 201
    assert any(getattr(r, "fields", {}).get("action") == "key.create" for r in caplog.records) and "only copy" in caplog.text


async def test_a_refused_request_can_be_looked_up(client, gateway, caplog):
    caplog.set_level(logging.INFO, "meritorder.requests")
    body = {"model": "no-such-model", "messages": [{"role": "user", "content": "my secret plan"}]}
    r = await client.post("/v1/chat/completions", json=body, headers=auth(TEST_KEY))
    assert r.status_code >= 400
    rid = r.headers["x-meritorder-request-id"]
    bad = await client.post("/v1/messages", json=body, headers=auth("mo-nope"))
    assert bad.status_code == 401
    await asyncio.gather(*gateway.refusals.tasks)
    got = (await client.get("/v1/admin/refusals", params={"id": rid}, headers=auth(ADMIN_KEY))).json()["refusals"]
    assert len(got) == 1 and (got[0]["user_id"], got[0]["path"], got[0]["status"]) == ("alice", "/v1/chat/completions", r.status_code)
    assert "no-such-model" in got[0]["reason"] and "secret plan" not in json.dumps(got) + caplog.text and "mo-nope" not in caplog.text
    everyone = (await client.get("/v1/admin/refusals", headers=auth(ADMIN_KEY))).json()["refusals"]
    assert [x["status"] for x in everyone] == [401, r.status_code] and everyone[0]["user_id"] is None
    lead = (await client.get("/v1/admin/refusals", headers=auth(LEAD_KEY))).json()["refusals"]
    assert all(x["team"] for x in lead)  # their team's only: never the ones from nobody known
    assert (await client.get("/v1/admin/refusals", headers=auth(TEST_KEY))).status_code == 403


async def test_a_flood_of_refusals_is_only_counted(client, gateway, monkeypatch):
    monkeypatch.setattr(trail.time, "time", lambda: 1000.0)
    for _ in range(trail.REFUSED_PER_SECOND + 15):
        gateway.refusals.add(401, "authentication_error", "no")
    await asyncio.gather(*gateway.refusals.tasks)
    assert len(await gateway.state.recent_refusals(1000)) == trail.REFUSED_PER_SECOND


async def test_every_answer_has_an_id(client):
    assert (await client.get("/healthz")).headers["x-meritorder-request-id"]
    r = await client.post("/v1/chat/completions", json={"model": "small", "messages": [{"role": "user", "content": "hi"}]}, headers=auth(TEST_KEY))
    assert r.status_code == 200 and len(r.headers.get_list("x-meritorder-request-id")) == 1


async def test_the_command_line_is_recorded(durable, caplog):
    await cli._trail(durable.store, "key.revoke", "k1")
    e = (await durable.store.audit_events())[0]
    assert e["via"] == "cli" and e["actor"].startswith("command line (") and e["target"] == "k1"


def test_changes_between_configs():
    a = {"teams": {"eng": {"budget_usd_month": 10, "models": ["x"]}}, "same": 1}
    b = {"teams": {"eng": {"budget_usd_month": 20, "models": ["y"]}, "ops": {"a": 1}}, "same": 1}
    got = {c["path"]: (c["from"], c["to"]) for c in trail.changes(a, b)}
    assert got == {"teams.eng.budget_usd_month": (10, 20), "teams.eng.models": ("…", "…"), "teams.ops.a": (None, 1)}
    assert len(trail.changes({}, {str(i): i for i in range(200)})) == 61


def test_log_lines(monkeypatch):
    rec = logging.LogRecord("x", logging.INFO, "f", 1, "did %s", ("it",), None)
    rec.fields = {"actor": "a", "ip": None}
    out = json.loads(logs.JsonLines().format(rec))
    assert out["message"] == "did it" and out["actor"] == "a" and out["level"] == "INFO" and "request_id" not in out
    assert logs.Text("%(message)s").format(rec) == 'did it {"actor": "a"}'
    monkeypatch.delenv("MERITORDER_LOG_FORMAT", raising=False)
    assert logs.uvicorn_options() == {}
    monkeypatch.setenv("MERITORDER_LOG_FORMAT", "json")
    logging.config.dictConfig(logs.uvicorn_options()["log_config"])
    try:
        assert isinstance(logging.getLogger("uvicorn.access").handlers[0].formatter, logs.JsonLines)
    finally:
        for n in ("uvicorn", "uvicorn.access"):
            logging.getLogger(n).handlers.clear()
            logging.getLogger(n).propagate = True


async def test_a_setup_key_in_the_console_raises_an_alert(client, durable):
    from meritorder.config import OIDCConfig

    durable.cfg.auth.oidc = OIDCConfig(issuer="https://idp.example", client_id="c")
    assert hash_key(ADMIN_KEY) in durable.authn.static
    assert (await client.post("/auth/login", json={"api_key": ADMIN_KEY}, headers=CONSOLE)).status_code == 200
    assert "setup key from the configuration" in (await durable.state.recent_alerts())[0]["text"]
