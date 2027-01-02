"""What the security review before the pilot found (January 2027), each with the way it went wrong."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import yaml
from conftest import ADMIN_KEY, TEST_CONFIG, TEST_KEY, auth
from test_batch_gpu import lines, run
from test_batch_gpu import setup as gpu_setup  # noqa: F401

from meritorder import stops, trail
from meritorder.app import build_gateway, create_app
from meritorder.auth import AuthError
from meritorder.batches.poller import BatchPoller, WorkerContext
from meritorder.config import build_config, load_config
from meritorder.state import MemoryState
from meritorder.store import MemoryStore, PostgresStore


class Redis(MemoryState):
    """A Redis that can go away."""

    down = False

    async def set_json(self, *a, **kw):
        if self.down:
            raise ConnectionError("redis is away")
        return await super().set_json(*a, **kw)

    async def get_json(self, *a, **kw):
        if self.down:
            raise ConnectionError("redis is away")
        return await super().get_json(*a, **kw)


@pytest.fixture
def make(tmp_path):
    def build(change=None, store=None, state=None):
        raw = copy.deepcopy(TEST_CONFIG)
        if change:
            change(raw)
        p = tmp_path / "meritorder.yaml"
        p.write_text(yaml.safe_dump(raw))
        gw = build_gateway(load_config(p), store=store or MemoryStore(), state=state or Redis())
        gw.file_raw = raw
        gw.store.kind = "postgres"
        return gw, httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw)), base_url="http://test")
    return build


def key_for(raw, key, user, team="default"):
    raw["auth"]["static_keys"].append({"key": key, "user": user, "team": team, "role": "user"})


async def chat(c, key=TEST_KEY, model="small", **headers):
    return (await c.post("/v1/chat/completions", json={"model": model, "max_tokens": 20, "messages": [{"role": "user", "content": "hi"}]},
                         headers={**auth(key), **headers})).status_code


async def stop(c, kind, name="all"):
    return (await c.post("/v1/admin/stops", json={"kind": kind, "name": name}, headers=auth(ADMIN_KEY))).status_code


@pytest.mark.parametrize("between", ["nothing", "everyone revoked", "a new configuration"])
async def test_a_disabled_static_key_stays_out_while_postgres_is_away(make, between):
    gw, c = make()
    await gw.store.upsert_user("alice", "default", "user")
    assert await chat(c) == 200
    assert (await c.patch("/v1/admin/users/alice", json={"disabled": True}, headers=auth(ADMIN_KEY))).status_code == 200
    if between == "everyone revoked":
        gw.authn.forget_everything()
    if between == "a new configuration":
        await gw.apply_config(gw.cfg, None)
    real = gw.store.get_user

    async def away(user_id):
        raise OSError("connection refused")

    gw.store.get_user = away
    assert await chat(c) == 503  # not known to be disabled, and not let in on the file's word
    gw.store.get_user = real
    assert await chat(c) == 401


async def test_a_model_stop_holds_for_a_team_that_isnt_listed(make):
    def change(raw):
        raw["teams"] = {"eng": {}}  # and none called default
        key_for(raw, "mo-ghost-key", "gina", "ghost")
    gw, c = make(change)
    assert await chat(c, "mo-ghost-key") == 200
    assert await stop(c, "model", "small") == 200
    assert await chat(c, "mo-ghost-key") == 403


async def test_a_stop_made_or_lifted_while_redis_is_away_arrives_later(make):
    state, store = Redis(), MemoryStore()
    (gw, c), (other, c2) = make(state=state, store=store), make(state=state, store=store)
    for g in (gw, other):
        await stops.load(g)
    state.down = True
    assert await stop(c, "user", "alice") == 200
    assert "user:alice" in gw.stops.doc  # here at once
    with pytest.raises(ConnectionError):
        await stops.load(gw)
    assert "user:alice" in gw.stops.doc  # and it holds
    state.down = False
    await stops.load(gw)
    await stops.load(other)
    assert await chat(c) == await chat(c2) == 403
    state.down = True
    assert (await c.delete("/v1/admin/stops/user/alice", headers=auth(ADMIN_KEY))).status_code == 200
    state.down = False
    await stops.load(gw)
    await stops.load(other)
    assert await chat(c) == await chat(c2) == 200


async def test_a_gateway_that_restarts_reads_what_redis_missed(make):
    state, store = Redis(), MemoryStore()
    await state.set_json(stops.MIRROR, {})
    await store.set_setting(stops.MIRROR, {"user:alice": {"by": "root", "at": 1, "reason": None, "until": None}})
    gw, c = make(state=state, store=store)
    await stops.load(gw)
    assert await chat(c) == 403 and "user:alice" in await state.get_json(stops.MIRROR)

    async def away(name):
        raise OSError("connection refused")

    store.get_setting = away  # with Postgres away, Redis's copy is used
    gw, c = make(state=state, store=store)
    await stops.load(gw)
    assert await chat(c) == 403


async def test_an_older_copy_never_stays_in_redis(make):
    gw, _ = make()
    new = {"all:all": {"by": "root", "at": 2, "reason": None, "until": None}}
    put = gw.state.set_json

    async def saved_in_between(name, doc, *a, **kw):
        if not doc:  # another gateway saves just before this one writes what it read
            await gw.store.set_setting(stops.MIRROR, new)
            await put(name, new)
        await put(name, doc, *a, **kw)

    gw.state.set_json = saved_in_between
    await stops.load(gw)
    assert await gw.state.get_json(stops.MIRROR) == gw.stops.doc == new


@pytest.mark.parametrize(("kind", "name"), [("all", "all"), ("user", "alice"), ("team", "default"), ("model", "open")])
async def test_batch_work_on_gpus_waits_while_stopped(gpu_setup, kind, name):  # noqa: F811
    gw, vllm, c = gpu_setup()
    b = (await c.post("/v1/messages/batches", headers=auth(), json={"requests": lines(2)})).json()
    assert await stop(c, kind, name) == 200
    gw.store._batches[b["id"]]["created_at"] -= timedelta(hours=13)  # past the time it would go to a provider, too
    await run(gw, 2)
    assert vllm.bodies == [] and {ln["backend"] for ln in await gw.store.batch_lines(b["id"])} == {"gpu"}
    assert (await gw.store.get_batch(b["id"]))["status"] == "in_progress"
    await c.delete(f"/v1/admin/stops/{kind}/{name}", headers=auth(ADMIN_KEY))
    gw.store._batches[b["id"]]["created_at"] += timedelta(hours=13)
    await run(gw)
    assert len(vllm.bodies) == 2 and (await gw.store.get_batch(b["id"]))["status"] == "ended"


async def test_batch_work_isnt_handed_to_a_stopped_provider(gpu_setup):  # noqa: F811
    gw, vllm, c = gpu_setup()
    b = (await c.post("/v1/messages/batches", headers=auth(), json={"requests": lines(2)})).json()
    assert await stop(c, "backend", "mock-openai") == 200 and await stop(c, "backend", "gpu") == 200
    await run(gw)
    assert vllm.bodies == [] and {ln["backend"] for ln in await gw.store.batch_lines(b["id"])} == {"gpu"}


async def test_the_worker_knows_the_stops(gpu_setup):  # noqa: F811
    gw, vllm, c = gpu_setup()
    await c.post("/v1/messages/batches", headers=auth(), json={"requests": lines(2)})
    assert await stop(c, "all") == 200
    ctx = WorkerContext(gw.store, gw.state)
    await ctx.use(gw.cfg)
    assert ctx.stops.why("all")
    for j in gw.store._jobs.values():
        j["next_poll_at"] = datetime.now(UTC) - timedelta(seconds=1)
    await BatchPoller(ctx).run_once()
    assert "stopped by an admin" in next(iter(gw.store._jobs.values()))["provider_status"]
    await ctx.close()


async def test_a_key_isnt_replaced_with_more_rights_than_the_callers(make):
    gw, c = make()
    await gw.store.upsert_user("pat", "default", "admin")
    ends = datetime.now(UTC) + timedelta(days=30)
    admin_id, admin_key = await gw.store.create_key("pat", "default", "admin", "ci", {}, ends)
    _, lead_key = await gw.store.create_key("pat", "default", "team_lead", "laptop", {}, ends)
    path = f"/v1/admin/keys/{admin_id}/rotate"
    assert (await c.post(path, json={}, headers=auth(lead_key))).status_code == 403
    assert (await c.post(path, json={}, headers=auth(admin_key))).status_code == 201


async def test_the_console_opens_while_everything_is_stopped(make):
    gw, c = make()
    assert await stop(c, "all") == 200
    r = await c.post("/auth/login", json={"api_key": ADMIN_KEY}, headers={"x-meritorder-console": "1"})
    assert r.status_code == 200 and await chat(c, ADMIN_KEY) == 403


async def test_a_key_that_looks_like_an_agents_sign_in_is_stopped_too(make):
    key = "mo-mcp-service-key-000000000000"
    gw, c = make(lambda raw: key_for(raw, key, "svc"))
    assert (await gw.authn.authenticate_mcp(auth(key))).user_id == "svc"
    await stop(c, "all")
    with pytest.raises(AuthError, match="stopped by an admin"):
        await gw.authn.authenticate_mcp(auth(key))


async def test_a_cost_centre_for_every_team_keeps_clients_from_naming_their_own(make):
    from meritorder.proxy import request_tags

    gw, _ = make(lambda raw: raw.update(team_defaults={"tags": {"cost_center": "none"}}))
    await gw.store.upsert_user("alice", "default", "user")
    sent = {"x-meritorder-tags": "cost_center=9999,story=S-1"}
    assert request_tags(sent, await gw.authn.authenticate(auth(TEST_KEY))) == {"cost_center": "none", "story": "S-1"}
    await gw.store.set_attributes("alice", {"cost_center": "0815"})  # a static key's person in the directory
    gw.authn.forget_user("alice")
    assert request_tags(sent, await gw.authn.authenticate(auth(TEST_KEY)))["cost_center"] == "0815"


def test_a_secret_in_the_file_never_reaches_the_trail():
    was = {"backends": {"a": {"auth": {"value": "sk-plainly-fake"}, "extra_headers": {"x-auth": "fake-header"}, "base_url": "https://u:fakepw@host/v1"}},
           "auth": {"oidc": {"public_client_secret": "fake-secret"}}}
    now = {"backends": {"a": {"auth": {"value_env": "ANTHROPIC_API_KEY"}, "base_url": "https://host/v1"}}}
    got = {c["path"]: (c["from"], c["to"]) for c in trail.changes(was, now)}
    assert "fake" not in str(got)
    assert got["backends.a.auth.value_env"] == (None, "ANTHROPIC_API_KEY") and got["backends.a.base_url"][1] == "https://host/v1"


def test_batch_buckets_are_named_too(monkeypatch):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"]["bedrock"] = {"format": "anthropic", "flavor": "bedrock-runtime", "region": "us-east-1", "auth": {"type": "aws_sigv4"},
                                  "base_url": "https://bedrock-runtime.us-east-1.amazonaws.com",
                                  "batch": {"bucket": "s3://ours/batches", "role_arn": "arn:aws:iam::123456789012:role/x"}}
    monkeypatch.setenv("MERITORDER_UPSTREAM_HOSTS", "*.amazonaws.com")
    with pytest.raises(ValueError, match="s3://ours \\(backends.bedrock.batch.bucket\\)"):
        build_config(copy.deepcopy(raw))
    monkeypatch.setenv("MERITORDER_UPSTREAM_HOSTS", "*.amazonaws.com,s3://ours")
    build_config(raw)


async def test_people_disabled_before_who_was_kept_stay_disabled():
    from conftest import DATABASE_URL

    from meritorder.store import SCHEMA_V35

    if not DATABASE_URL:
        pytest.skip("needs Postgres")
    from conftest import real_store

    store: PostgresStore = await real_store()
    await store.upsert_user("old", "default", "user")
    await store.upsert_user("fine", "default", "user")
    async with store.pool.acquire() as con:
        await con.execute("UPDATE users SET disabled_at=now(), disabled_by=NULL WHERE id='old'")
        await con.execute(SCHEMA_V35)
    assert (await store.get_user("old"))["disabled_by"] and not (await store.get_user("fine"))["disabled_by"]
    await store.close()
