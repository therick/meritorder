"""Settings for the whole organization: team defaults and rules, backend order, discounts, charge-back tags, the configuration as
a file, and where requests may go (decision 127)."""

from __future__ import annotations

import copy
import time
import uuid

import pytest
import yaml
from conftest import ADMIN_KEY, TEST_CONFIG, TEST_KEY, auth
from test_cli import LiveGateway, isolated  # noqa: F401

from meritorder import cli
from meritorder.auth import Principal
from meritorder.config import build_config
from meritorder.store import hash_key

SCIM = {"authorization": "Bearer scim-secret", "content-type": "application/scim+json"}
ENTERPRISE = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"


def built(**changes):
    raw = copy.deepcopy(TEST_CONFIG)
    for path, value in changes.items():
        at = raw
        *parents, last = path.split("__")
        for p in parents:
            at = at.setdefault(p, {})
        at[last] = value
    return build_config(raw)


async def chat(client, key=TEST_KEY, model="small", **headers):
    return await client.post("/v1/chat/completions", json={"model": model, "max_tokens": 20, "messages": [{"role": "user", "content": "hi"}]},
                             headers={**auth(key), **headers})


def test_team_defaults_and_rules():
    cfg = built(teams={"default": {}, "eng": {"max_session_usd": 99, "rate_limits": {"user_rpm": 7}}},
                team_defaults={"max_session_usd": 20, "user_budget_usd_month": 100, "rate_limits": {"user_rpm": 60, "user_tpm": 5000}},
                team_rules={"data_policy": {"zero_retention": "required"}, "allowed_backends": ["*", "!openrouter*"]})
    eng, other, unlisted = cfg.team("eng"), cfg.team("default"), cfg.team("nowhere")
    assert (eng.max_session_usd, eng.user_budget_usd_month, eng.rate_limits.user_rpm, eng.rate_limits.user_tpm) == (99, 100, 7, 5000)
    assert (other.max_session_usd, other.rate_limits.user_rpm) == (20, 60)
    for t in (eng, other, unlisted):
        assert t.data_policy.zero_retention == "required" and not t.allows_backend("openrouter-free"), t.name
    bare = built(teams={"eng": {}}, team_rules={"max_session_usd": 5})
    assert bare.team("nowhere").max_session_usd == 5  # with no team called default, rules still hold
    raw = copy.deepcopy(TEST_CONFIG)
    del raw["teams"]
    assert build_config({**raw, "team_rules": {"max_session_usd": 5}}).team("default").max_session_usd == 5


@pytest.mark.parametrize(("changes", "why"), [
    ({"teams": {"eng": {"max_session_usd": 99}}, "team_rules": {"max_session_usd": 5}}, "teams.eng.max_session_usd: fixed for every team"),
    ({"teams": {"eng": {"rate_limits": {"user_rpm": 9}}}, "team_rules": {"rate_limits": {"user_rpm": 5}}}, "teams.eng.rate_limits.user_rpm"),
    ({"team_defaults": {"max_session_usd": 9}, "team_rules": {"max_session_usd": 5}}, "team_defaults.max_session_usd: also in team_rules"),
    ({"team_rules": {"max_sesion_usd": 5}}, "settings teams don't: max_sesion_usd"),
    ({"team_rules": {"data_policy": {"zero_retentoin": "required"}}}, "settings teams don't: data_policy.zero_retentoin"),
    ({"team_rules": {"name": "x"}}, "settings teams don't: name"),
    ({"team_rules": {"max_session_usd": -5}}, "max_session_usd"),
    ({"teams": {"eng": {"tags": {"load_test": "1"}}}}, "can't be named load_test"),
])
def test_what_cant_be(changes, why):
    with pytest.raises(ValueError, match=why.replace(".", r"\.")):
        built(**changes)


def two_homes(**more):
    """One model on three backends at one price."""
    price = {"input": 0.2, "output": 1.0, "cache_read": 0.02}
    mock = {"kind": "mock", "format": "openai", "mock_latency_ms": 0}
    return built(backends={**TEST_CONFIG["backends"], "foundry": mock, "bedrock-a": mock, "bedrock-b": mock},
                 models={**TEST_CONFIG["models"], "small": {"quality": {"coding": 3, "general": 3},
                                                             "routes": [{"backend": b, "model": "s", "price": price} for b in ("bedrock-a", "foundry", "bedrock-b")]}}, **more)


def order_of(cfg, team="default", session=None, requested="small", tokens=100):
    from meritorder.backends import build_backends
    from meritorder.router import Router

    backends = build_backends(cfg)
    d = Router(cfg, backends).decide(requested, cfg.team(team), {"messages": [{"role": "user", "content": "hi"}]}, {}, session, tokens, session is None, {}, time.time())
    return [c.backend.name for c in d.candidates], d.reason


def test_backend_order():
    cfg = two_homes(routing={"backend_order": ["foundry", "bedrock-b"]}, teams={"default": {}, "aws": {"backend_order": ["bedrock-*"]}, "price": {"backend_order": ["*"]}})
    assert order_of(cfg)[0] == ["foundry", "bedrock-b", "bedrock-a"]
    assert order_of(cfg, "aws")[0][-1] == "foundry"
    assert "backend_order" in order_of(cfg)[1]
    assert order_of(two_homes())[0] == order_of(cfg, "price")[0]


def test_backend_order_leaves_a_warm_session_where_it_is():
    from meritorder.sessions import Session

    cfg = two_homes(routing={"backend_order": ["foundry"]})
    warm = Session(id="s", model="small", backend="bedrock-a", turns=5, last_seen=time.time(), prefix_tokens=49_000, warm_until={"bedrock-a:s": time.time() + 200})
    assert order_of(cfg, session=warm, tokens=50_000)[0][0] == "bedrock-a"
    cold = Session(id="s", model="small", backend="bedrock-a", turns=5, last_seen=time.time() - 86400, prefix_tokens=49_000)
    assert order_of(cfg, session=cold, tokens=50_000)[0][0] == "foundry"


def test_a_discount_is_what_routing_and_the_ledger_count():
    cfg = built(backends={"mock-anthropic": {"kind": "mock", "format": "anthropic", "discount_pct": 10},
                          "mock-openai": {"kind": "mock", "format": "openai", "discount_pct": 20, "purchase_fee_pct": 5}})
    price = cfg.model("big").routes[0].price
    assert (round(price.input, 6), round(price.output, 6), round(price.cache_read, 6)) == (2.7, 13.5, 0.27)
    assert round(cfg.model("small").routes[0].price.input, 6) == round(0.2 * 1.05 * 0.8, 6)


async def test_charge_back_tags_come_from_the_team_and_the_directory(client, gateway, monkeypatch):
    monkeypatch.setenv("MERITORDER_SCIM_TOKEN", "scim-secret")
    gateway.store.kind = "postgres"
    gateway.cfg.team("default").tags = {"cost_center": "4711", "unit": "retail"}
    await client.post("/scim/v2/Users", headers=SCIM, json={"externalId": "oid-pat", "userName": "pat@example.com", "active": True,
                                                            ENTERPRISE: {"department": "Design", "costCenter": "0815", "manager": {"value": "x"}}})
    assert (await gateway.store.get_user("oid-pat"))["attributes"] == {"department": "Design", "cost_center": "0815"}
    key = (await client.post("/v1/admin/keys", json={"user": "oid-pat", "tags": {"cost_center": "1", "app": "x"}}, headers=auth(ADMIN_KEY))).json()["api_key"]
    r = await chat(client, key, **{"x-meritorder-tags": "cost_center=9999,unit=me,story=S-1"})
    assert r.status_code == 200
    await chat(client, TEST_KEY)
    await gateway.drain()
    rows = {x["user_id"]: {k: v for k, v in x["tags"].items() if k not in ("task", "work", "work_by")} for x in (await client.get("/v1/reports/requests", headers=auth(ADMIN_KEY))).json()["rows"]}
    assert rows["oid-pat"] == {"cost_center": "0815", "unit": "retail", "department": "Design", "app": "x", "story": "S-1"}
    assert rows["alice"] == {"cost_center": "4711", "unit": "retail"}

    async def patch(*ops):
        assert (await client.patch("/scim/v2/Users/oid-pat", headers=SCIM, json={"Operations": list(ops)})).status_code == 200
        return (await gateway.store.get_user("oid-pat"))["attributes"]

    # as Entra writes them: a path, one long name in a value, and a removal
    assert (await patch({"op": "Replace", "path": f"{ENTERPRISE}:department", "value": "Research"}))["department"] == "Research"
    assert (await patch({"op": "Add", "value": {f"{ENTERPRISE}:costCenter": "0042"}}))["cost_center"] == "0042"
    assert await patch({"op": "Remove", "path": f"{ENTERPRISE}:department"}) == {"cost_center": "0042"}


async def test_one_request_by_the_id_its_caller_got(client, gateway):
    rid = (await chat(client)).headers["x-meritorder-request-id"]
    await chat(client)
    await gateway.drain()
    rows = (await client.get("/v1/reports/requests", params={"id": rid}, headers=auth(ADMIN_KEY))).json()["rows"]
    assert [r["id"] for r in rows] == [rid]
    assert (await client.get("/v1/reports/requests", params={"id": str(uuid.uuid4())}, headers=auth(ADMIN_KEY))).json()["rows"] == []
    assert (await client.get("/v1/reports/requests", params={"id": "nonsense"}, headers=auth(ADMIN_KEY))).status_code == 422


async def test_the_file_decides(client, gateway, monkeypatch):
    gateway.store.kind = "postgres"
    doc = copy.deepcopy(TEST_CONFIG)
    doc["auth"] = {}
    await gateway.store.save_config(doc, "root", "earlier")
    monkeypatch.setenv("MERITORDER_CONFIG_SOURCE", "file")
    assert await gateway.store.active_config() is None
    for call in (client.put("/v1/admin/config", json={"document": doc}, headers=auth(ADMIN_KEY)),
                 client.post("/v1/admin/config/versions/1/restore", json={}, headers=auth(ADMIN_KEY))):
        r = await call
        assert r.status_code == 409 and "comes from its file" in r.json()["detail"], r.text
    assert (await client.get("/v1/admin/config/source", headers=auth(ADMIN_KEY))).json()["version"] is None


def test_requests_go_only_to_listed_hosts(monkeypatch):
    evil = {**TEST_CONFIG["backends"], "anthropic": {"format": "anthropic", "base_url": "https://api.anthropic.com.evil.example/v1", "auth": {"value_env": "X"}}}
    built(backends=evil)
    monkeypatch.setenv("MERITORDER_UPSTREAM_HOSTS", "api.anthropic.com, *.openai.azure.com")
    with pytest.raises(ValueError, match="evil.example, which isn't in MERITORDER_UPSTREAM_HOSTS"):
        built(backends=evil)
    good = {**evil, "anthropic": {**evil["anthropic"], "base_url": "https://api.anthropic.com"}}
    built(backends=good)
    with pytest.raises(ValueError, match="mcp.servers.x.url goes to tools.example"):
        built(backends=good, mcp={"servers": {"x": {"url": "https://tools.example/mcp"}}})
    for where, changes in {
        "billing.sources.a.base_url": {"billing": {"sources": {"a": {"type": "anthropic", "base_url": "https://bills.example", "auth": {"value_env": "X"}}}}},
        "auth.oidc.issuer": {"auth__oidc": {"issuer": "https://login.example/v2.0", "client_id": "x"}},
    }.items():
        with pytest.raises(ValueError, match=f"{where} goes to"):
            built(backends=good, **changes)
    with pytest.raises(ValueError, match="region isn't a region"):
        built(backends={**good, "v": {"format": "anthropic", "flavor": "vertex", "project": "p", "region": "evil.example/#"}})


def test_the_configuration_as_a_file(cfg, capsys, tmp_path, monkeypatch):
    with LiveGateway(cfg) as g:
        g.gw.store.kind = "postgres"
        g.gw.file_raw = {**copy.deepcopy(TEST_CONFIG), "auth": {"static_keys": [{"key_env": "MO_ADMIN", "user": "root", "team": "ops", "role": "admin"}]}}
        monkeypatch.setenv("MO_ADMIN", ADMIN_KEY)
        at, path = ["--gateway", g.url, "--key", ADMIN_KEY], tmp_path / "gateway.yaml"
        cli.main(["config", "export", str(path), *at])
        doc = yaml.safe_load(path.read_text())
        cli.main(["config", "diff", str(path), *at])
        assert "no differences" in capsys.readouterr().out
        doc["team_rules"] = {"max_session_usd": 50}
        path.write_text("# reviewed in Git\n" + yaml.safe_dump(doc, sort_keys=True))
        cli.main(["config", "diff", str(path), *at])
        out = capsys.readouterr().out
        assert "+team_rules:" in out and "+  max_session_usd: 50" in out and "reviewed" not in out
        cli.main(["config", "apply", str(path), "--yes", "--comment", "cap sessions", *at])
        assert "saved as version 1" in capsys.readouterr().out
        assert g.gw.cfg.team("default").max_session_usd == 50
        g.gw.authn.static[hash_key("mo-a-lead")] = Principal("lee", "default", "team_lead")
        doc["team_rules"] = {"nonsense": 1}
        path.write_text(yaml.safe_dump(doc))
        with pytest.raises(SystemExit, match="isn't valid: .*nonsense"):
            cli.main(["config", "apply", str(path), "--yes", *at])
        with pytest.raises(SystemExit, match="403"):
            cli.main(["config", "export", "--gateway", g.url, "--key", "mo-a-lead"])


def test_every_teams_webhook_may_read_only_a_webhook_variable():
    from meritorder.configstore import secret_problems

    assert secret_problems({"team_defaults": {"alert_webhook_env": "MERITORDER_TEAM_WEBHOOK_ALL"}}) == []
    assert "may not read" in secret_problems({"team_rules": {"alert_webhook_env": "MERITORDER_DATABASE_URL"}})[0]
