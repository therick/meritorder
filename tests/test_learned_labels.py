"""The learned router's labels and training set, after the second audit: one caller's share of a training run, what
counts as a raised floor or a session given up on, the success layer going stale, old model versions, and request
fields the features read."""

from __future__ import annotations

import copy
import random
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import yaml
from conftest import TEST_CONFIG, TEST_KEY
from learned_synth import HEADERS, LR, SCORES, probe, request, rows

from meritorder import learned_jobs, success
from meritorder.app import build_gateway, create_app
from meritorder.classifier import classify
from meritorder.config import build_config, load_config
from meritorder.configstore import load_active
from meritorder.learned import KEY_ENV, KEY_SETTING, LearnedRouter, Model, features
from meritorder.learned_jobs import abandoned, fair_share, failed, share_cap, signals, train
from meritorder.sessions import session_id
from meritorder.state import MemoryState
from meritorder.store import MemoryStore, share_floor


@pytest.fixture(autouse=True)
def no_feature_key_env(monkeypatch):
    monkeypatch.delenv(KEY_ENV, raising=False)


def auth(key=TEST_KEY):
    return {"authorization": f"Bearer {key}"}


async def make_gw(tmp_path, learned: dict, routing: dict | None = None):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["routing"] = {"learned": learned, **(routing or {})}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    gw = build_gateway(load_config(path), store=MemoryStore(), state=MemoryState())
    gw.file_raw = raw
    await load_active(gw)
    return gw


def app_client(gw):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw), raise_app_exceptions=False), base_url="http://test")


async def chat(client, messages, headers=None, model="auto", **extra):
    return await client.post("/v1/chat/completions", headers={**auth(), **(headers or {})}, json={"model": model, "messages": messages, **extra})


async def newest_row(gw) -> dict:
    await gw.drain()
    return (await gw.store.route_features(datetime.now(UTC) - timedelta(days=1)))[-1]


def plain_cfg(learned=None):
    routed = {**SCORES, "cheap": 2.0}
    price = {"cheap": 0.1, "mid": 1.0, "strong": 3.0, "best": 10.0}
    backends = {n: {"format": "openai", "base_url": f"https://{n}.example/v1"} for n in routed}
    models = {n: {"quality": {"coding": s, "general": s},
                  "routes": [{"backend": n, "model": n, "price": {"input": price[n], "output": 5 * price[n]}}]} for n, s in routed.items()}
    return build_config({"backends": backends, "models": models, "quality": {"source": "config"},
                         "routing": {"learned": learned or {"mode": "route"}}}, prices_data={}, quiet=True)


TOOL_TURN = [{"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
             {"role": "tool", "tool_call_id": "c1", "content": "ok"}]


# ---------------------------------------------------------------- a hint the task started with raises nothing


@pytest.mark.parametrize("model", ["auto", "small"])
async def test_the_same_hint_on_every_request_isnt_a_raised_floor(tmp_path, model):
    """A client that sends X-Route-Hint: smart on every request: the task's level already has it (or a named model left it
    unused). Its next turn raised nothing."""
    gw = await make_gw(tmp_path, {"mode": "shadow"})
    async with app_client(gw) as client:
        h = {"x-session-id": "hint-1", "x-route-hint": "smart"}
        msgs = [{"role": "user", "content": "write a python function that parses dates"}]
        assert (await chat(client, msgs, h, model)).status_code == 200
        assert (await newest_row(gw))["floor_raised"] is None
        assert (await chat(client, msgs + TOOL_TURN, h, model)).status_code == 200
        row = await newest_row(gw)
    assert row["floor_raised"] is None
    assert failed(signals(row, set())) == 0.0


async def test_a_hint_the_task_didnt_start_with_is_a_raised_floor(tmp_path):
    gw = await make_gw(tmp_path, {"mode": "shadow"})
    async with app_client(gw) as client:
        msgs = [{"role": "user", "content": "write a python function that parses dates"}]
        assert (await chat(client, msgs, {"x-session-id": "hint-2"})).status_code == 200
        first = await newest_row(gw)
        assert first["floor_raised"] is None
        assert (await chat(client, msgs + TOOL_TURN, {"x-session-id": "hint-2", "x-route-hint": "smart"})).status_code == 200
        row = await newest_row(gw)
        assert row["floor_raised"] == first["rules_level"] + 1
        # The next task starts with the hint: the turn after it raises nothing again.
        nxt = msgs + TOOL_TURN + [{"role": "assistant", "content": "done"}, {"role": "user", "content": "now add tests for it"}]
        h = {"x-session-id": "hint-2", "x-route-hint": "smart"}
        assert (await chat(client, nxt, h)).status_code == 200
        assert (await chat(client, nxt + TOOL_TURN, h)).status_code == 200
        assert (await newest_row(gw))["floor_raised"] is None


# ---------------------------------------------------------------- fields the features read are objects, or a 400


@pytest.mark.parametrize("mode", ["off", "shadow"])
@pytest.mark.parametrize("path, body, field", [
    ("/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}], "reasoning": "high"}, "reasoning"),
    ("/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}], "output_config": "terse"}, "output_config"),
    ("/v1/messages", {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 50, "output_config": ["high"]}, "output_config"),
    ("/v1/messages", {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 50, "reasoning": 3}, "reasoning"),
    ("/v1/responses", {"input": "hi", "reasoning": "high"}, "reasoning"),
    ("/v1/responses", {"input": "hi", "output_config": True}, "output_config"),
])
async def test_reasoning_and_output_config_must_be_objects(tmp_path, mode, path, body, field):
    gw = await make_gw(tmp_path, {"mode": mode})
    async with app_client(gw) as client:
        for model in ("auto", "small"):
            r = await client.post(path, headers=auth(), json={"model": model, **body})
            assert r.status_code == 400, r.text
            assert f"'{field}' must be an object" in r.text
        ok = {k: v for k, v in body.items() if k not in ("reasoning", "output_config")}
        assert (await client.post(path, headers=auth(), json={"model": "auto", **ok, "reasoning": {"effort": "low"}})).status_code == 200
    await gw.drain()


def test_a_request_the_features_cant_be_read_from_leaves_the_rules_in_charge():
    """consult never raises: whatever a body holds, the rules decide and the reason says why."""
    cfg = plain_cfg()
    lr = LearnedRouter(Model(train(rows(1200), cfg, LR.fv, datetime.now(UTC))["doc"], 1), "test-feature-key")
    body, rules, _ = probe("plain")
    for bad in ({**body, "tools": 5}, {**body, "messages": 7}):
        call = lr.consult(rules, bad, HEADERS, 50, "anthropic", cfg.routing.learned, cfg.routing.levels)
        assert call.outcome == "failed" and not call.used and call.prediction is None
        assert "so the rules decide" in call.note
    # Non-object effort fields don't break the features either (batch lines aren't checked at the door).
    f = features(rules, {**body, "reasoning": "high", "output_config": "terse"}, HEADERS, 50, "anthropic", LR.seed)
    assert not [t for t in f.tags if t.startswith("effort:")]


# ---------------------------------------------------------------- one caller's share of a training run


def poison_rows(n: int, start: datetime, span_seconds: float, seed: int = 5) -> list[dict]:
    """One user of one team: ordinary 'fix the bug in <file>' requests to the named model `best`, each followed by a
    raised floor."""
    rng = random.Random(seed)
    out = []
    for i in range(n):
        body = request("plain", rng)
        rules = classify(body, {}, 50)
        f = features(rules, body, HEADERS, 50, "anthropic", LR.seed)
        out.append({"request_id": uuid.UUID(int=rng.getrandbits(128)), "ts": start + timedelta(seconds=span_seconds * i / n), "team": "attackers",
                    "user_id": "mallory", "session_id": f"m{i}", "thread": f"m{i}", "fv": LR.fv, "task": f.task, "rules_level": f.rules,
                    "text_features": f.text, "tags": f.tags, "auto": False, "served_model": "best", "served_score": 5.0,
                    "refused_scores": [], "status": 200, "retried": False, "floor_raised": 4, "learned": None})
    return out


def test_one_users_traffic_doesnt_move_the_level_of_every_teams_requests():
    now = datetime.now(UTC)
    honest = rows(2400)  # team "eng", 2,400 users
    mixed = sorted(honest + poison_rows(600, honest[0]["ts"], 24000), key=lambda r: r["ts"])  # a fifth of the rows, one user
    _, rules, f = probe("plain")  # another team's ordinary "fix the bug in X where Y is wrong": truly level 3
    assert rules.level == 3
    cfg = plain_cfg()
    result = train(mixed, cfg, LR.fv, now)
    shares = result["metrics"]["shares"]
    assert shares["read"] == 3000 and shares["dropped"] > 500 and shares["user"]["most"] is not None
    kept = result["metrics"]["requests"]
    assert kept == 3000 - shares["dropped"]
    after = Model(result["doc"], 2).predict(f)
    assert after.level == 3, (after.level, after.confidence, after.difficulty)
    body, _, _ = probe("plain")
    call = LearnedRouter(Model(result["doc"], 2), "test-feature-key").consult(rules, body, HEADERS, 50, "anthropic", cfg.routing.learned,
                                                                               cfg.routing.levels)
    assert not call.used
    # With the limits off (the setting an operator would have to choose), the same rows move it: the limit is what held.
    off = plain_cfg({"mode": "route", "max_user_share": 1, "max_team_share": 1})
    unbounded = Model(train(mixed, off, LR.fv, now)["doc"], 3).predict(f)
    assert unbounded.level > 3


def test_shares_hold_among_the_requests_and_among_the_labelled_ones():
    class S:
        max_user_share, max_team_share = 0.05, 0.5

    def row(user, team, bad=False):
        return {"user_id": user, "team": team, "bad": bad}

    # 100 users with 10 requests each, one of them labelled; one user with 1,000, every one labelled.
    items = [row(f"u{i}", "eng", j == 0) for j in range(10) for i in range(100)] + [row("loud", "ops", True) for _ in range(1000)]
    kept, info = fair_share(items, S, signal=lambda r: r["bad"])
    loud = [r for r in kept if r["user_id"] == "loud"]
    assert len([r for r in kept if r["user_id"] != "loud"]) == 1000  # nobody else lost a request
    assert len(loud) <= 0.05 * len(kept) + 1
    assert len(loud) <= 0.05 * sum(r["bad"] for r in kept) + 1  # the labels: 100 from everyone else, so about 5 from it
    assert info["read"] == 2000 and info["dropped"] == 2000 - len(kept) and info["user"]["most_labelled"] == 5
    # A caller cut for its labels keeps them in proportion: its own failure rate isn't changed by the cut.
    mixed = [row(f"u{i}", "eng", j == 0) for j in range(10) for i in range(100)] + [row("loud", "ops", j % 2 == 0) for j in range(400)]
    kept, _ = fair_share(mixed, S, signal=lambda r: r["bad"])
    loud = [r for r in kept if r["user_id"] == "loud"]
    assert 0.3 < sum(r["bad"] for r in loud) / len(loud) < 0.7
    # Teams: no team over half, when there are enough of them for that to mean something.
    teams = [row(f"a{i}", "big") for i in range(900)] + [row(f"b{i}", t) for t in ("t1", "t2", "t3", "t4") for i in range(25)]
    kept, info = fair_share(teams, S)
    assert sum(r["team"] == "big" for r in kept) == 100 and info["team"]["most"] == 100  # as many as the other four together


def test_few_callers_are_never_cut_below_twice_an_equal_share():
    """A small organization still trains: one or two users (or teams) aren't limited, and with a few the limit is twice an
    equal share, not a share nobody could meet."""
    assert share_floor(0.05, 1) is None and share_floor(0.05, 2) is None
    assert share_floor(0.05, 4) == 0.5 and share_floor(0.05, 10) == 0.2 and share_floor(0.05, 100) == 0.05
    assert share_floor(1, 100) is None
    assert share_cap([5000], 0.05) is None
    assert share_cap([5000, 20], 0.05) is None
    assert share_cap([900, 50, 30, 15, 5], 0.05) == 66  # five users: 40% each at most (66 of the 166 kept)
    assert share_cap([10] * 100, 0.05) is None  # everyone within the share: nothing to cut
    one = [{"user_id": "solo", "team": "default"} for _ in range(500)]
    assert fair_share(one, plain_cfg().routing.learned)[0] is one


async def test_the_newest_rows_of_one_user_dont_fill_the_training_window(store):
    """train_requests keeps the newest rows; each user's and team's share is bounded before that cut."""
    t0 = datetime.now(UTC) - timedelta(days=1)
    for r in rows(300, start=t0):
        await store.record_route_features({**r, "team": f"team{int(r['user_id'][1:]) % 5}"})
    for r in poison_rows(1000, t0 + timedelta(hours=2), 600):  # all newer than everyone else's
        await store.record_route_features(r)
    since = datetime.now(UTC) - timedelta(days=30)
    unbounded = await store.route_features(since, fv=LR.fv, limit=1000)
    assert {r["user_id"] for r in unbounded} == {"mallory"}
    got = await store.route_features(since, fv=LR.fv, limit=1000, user_share=0.05, team_share=0.5)
    by_user = {u: sum(r["user_id"] == u for r in got) for u in {r["user_id"] for r in got}}
    assert by_user["mallory"] == 50 and len(by_user) == 301 and len(got) == 350  # 5% of the limit, and everyone else's
    assert [r["ts"] for r in got] == sorted(r["ts"] for r in got)
    assert all(len(r["text_features"]) > 0 for r in got)  # read whole, hashed words included
    # A team's share, with six teams: the attackers' 1,000 newest rows are 500 of the limit at most.
    teams = await store.route_features(since, fv=LR.fv, limit=1000, team_share=0.5)
    assert sum(r["team"] == "attackers" for r in teams) == 500 and len(teams) == 800
    # One user alone is never cut: there's nobody for the share to be of.
    alone = await store.route_features(t0 + timedelta(hours=1, minutes=59), fv=LR.fv, limit=1000, user_share=0.05, team_share=0.5)
    assert len(alone) == 1000 and {r["user_id"] for r in alone} == {"mallory"}


async def test_training_reads_within_the_shares():
    store, state = MemoryStore(), MemoryState()
    cfg = plain_cfg({"mode": "shadow", "train_requests": 1000})
    await store.set_setting(KEY_SETTING, "test-feature-key")
    t0 = datetime.now(UTC) - timedelta(days=1)
    for r in rows(900, start=t0):
        await store.record_route_features(r)
    for r in poison_rows(1000, t0 + timedelta(hours=5), 600):
        await store.record_route_features(r)
    out = await learned_jobs.train_and_save(cfg, store, state, "test", dry_run=True)
    assert out["metrics"]["shares"]["read"] == 950  # 50 of the caller's 1,000, and the 900 it would have pushed out
    assert out["metrics"]["requests"] > 900


# ---------------------------------------------------------------- stateless calls aren't sessions given up on


def test_templated_calls_without_a_session_arent_given_up_on():
    """A service (one key) fills one template with a different record in each stateless call. No session header, so each
    call is a session of its own by fingerprint, minutes apart, with mostly the same words."""
    template = ("Classify the support ticket below into one of: billing, shipping, returns, account, other. "
                "Answer with the category only.\n\nTicket: {}")
    t0 = datetime.now(UTC)
    data = []
    for i in range(200):
        body = {"messages": [{"role": "user", "content": template.format(f"order {1000 + i} arrived late and the box was damaged, ref {i * 7919}")}]}
        sid, source = session_id({}, body, "openai", "svc-tickets")
        assert source == "fingerprint" and sid.startswith(learned_jobs.FINGERPRINT)
        rules = classify(body, {}, 60)
        f = features(rules, body, {"user-agent": "python-httpx/0.28"}, 60, "openai", LR.seed)
        data.append({"request_id": uuid.UUID(int=i + 1), "ts": t0 + timedelta(seconds=20 * i), "user_id": "svc-tickets", "session_id": sid,
                     "thread": sid, "text_features": f.text, "tags": f.tags, "status": 200, "task": f.task, "rules_level": f.rules,
                     "served_score": 3.0, "refused_scores": []})
    assert len({r["session_id"] for r in data}) == 200
    assert abandoned(data) == set()
    assert all(o.y == 0 for o in learned_jobs.observations(data))
    # The same calls in sessions the client named are what the signal is for: a person who left and asked again.
    named = [{**r, "session_id": f"chat-{i}", "thread": f"chat-{i}"} for i, r in enumerate(data[:3])]
    assert abandoned(named) == {str(r["request_id"]) for r in named[:2]}
    # A named session isn't given up on because a stateless call with the same words came after it.
    assert abandoned([named[0], data[1]]) == set()


# ---------------------------------------------------------------- the success layer goes stale like the learned model


def success_layer(key: LearnedRouter, when: datetime, levels=None) -> success.SuccessModel:
    hard = success.triage_buckets("rewrite the billing reconciliation job so that refunds post before chargebacks", key.seed)
    rng = random.Random(3)
    exs = []
    for i in range(600):
        text = hard if i % 2 == 0 else success.triage_buckets(f"rename variable number {i % 7} in the parser module please", key.seed)
        exs.append(success.Example("coding", "mid", 0.85, 0.0 if i % 2 == 0 and rng.random() < 0.8 else 1.0, "eng", "", "", text, float(i)))
    result = success.train(exs, key.fv, when, levels=levels)
    assert result["better"]
    return success.SuccessModel(result["doc"], 7)


def test_a_stale_success_layer_falls_back_to_the_prior_and_says_why():
    from test_cost_per_success import build

    cfg = build(routing={"model_choice": "expected_cost"})[1]
    mid, levels = cfg.model("mid"), cfg.routing.levels
    old_key, new_key = LearnedRouter(key="old-feature-key"), LearnedRouter(key="new-feature-key")
    now = datetime.now(UTC)
    opening = "rewrite the billing reconciliation job so that refunds post before chargebacks"
    d = success.Difficulty(3.0)

    def chance(model, fv, rules, max_age=30.0, key=old_key):
        ctx = success.TaskContext("eng", None, None, success.triage_buckets(opening, key.seed))
        return success.Predictor(model, current=lambda: (fv, rules, max_age)).chance(mid, "coding", d, ctx, "route", 0.7)

    fresh = success_layer(old_key, now - timedelta(days=2), levels)
    used = chance(fresh, old_key.fv, levels)
    assert used.fitted is not None and used.p == used.fitted and used.p < used.prior - 0.1 and not used.note
    # Another feature key: its buckets are another key's, so what it learned about a prompt lands on other prompts.
    other = chance(fresh, new_key.fv, levels, key=new_key)
    assert other.fitted is None and other.p == pytest.approx(sigmoid_of(mid, d))
    assert "stale (its features were hashed differently" in other.note and "v7" in other.note
    assert "benchmark" in other.why() and "stale" in other.why()
    # Other level rules: its calibration is of the prior at the levels the old rules gave.
    moved = plain_cfg().routing.levels.model_copy(update={"coding": 2})
    assert "the level rules changed" in chance(fresh, old_key.fv, moved).note
    # Too old, by the learned router's own limit; no limit, no staleness by age.
    aged = success_layer(old_key, now - timedelta(days=400), levels)
    late = chance(aged, old_key.fv, levels)
    assert late.fitted is None and "fitted 400 days ago, more than the 30 allowed" in late.note
    assert chance(aged, old_key.fv, levels, max_age=None).fitted is not None
    # Shadow mode records nothing from a stale layer either; off never looks.
    ctx = success.TaskContext("eng", None, None, [])
    stale = success.Predictor(aged, current=lambda: (old_key.fv, levels, 30.0))
    assert stale.chance(mid, "coding", d, ctx, "shadow", 0.7).fitted is None
    assert not stale.chance(mid, "coding", d, ctx, "off", 0.7).note
    assert stale.stale() and success.Predictor(fresh, current=lambda: (old_key.fv, levels, 30.0)).stale() is None
    # A layer fitted before the rules were recorded with it is checked on its key and age only.
    unrecorded = success_layer(old_key, now - timedelta(days=2))
    assert unrecorded.rules_hash == "" and unrecorded.stale(moved, old_key.fv, now, 30.0) is None
    assert unrecorded.stale(moved, new_key.fv, now, 30.0)


def sigmoid_of(model, d: success.Difficulty) -> float:
    from meritorder.learned import sigmoid

    return sigmoid(success.prior_logit(model.chances["coding"], d.value))


async def test_the_gateways_success_layer_is_checked_against_its_key_and_rules(tmp_path):
    gw = await make_gw(tmp_path, {"mode": "shadow"}, {"success": {"mode": "route"}})
    assert gw.learned.key_loaded
    now = datetime.now(UTC)

    async def save(layer: success.SuccessModel, version: int):
        await gw.store.set_setting(success.SETTING, layer.doc)
        await gw.store.set_setting(success.VERSION_SETTING, {"version": version, "better": True, "at": now.isoformat(), "metrics": {}})
        await gw.load_success(version)

    await save(success_layer(gw.learned, now - timedelta(days=1), gw.cfg.routing.levels), 1)
    assert gw.router.success.model.version == 1 and gw.router.success.stale() is None
    await save(success_layer(LearnedRouter(key="some-other-key"), now - timedelta(days=1), gw.cfg.routing.levels), 2)
    assert "hashed differently" in gw.router.success.stale()
    await save(success_layer(gw.learned, now - timedelta(days=400), gw.cfg.routing.levels), 3)
    assert "400 days ago" in gw.router.success.stale()
    await gw.drain()


def test_the_success_layers_training_keeps_the_shares_too():
    from test_cost_per_success import build

    cfg = build(routing={"model_choice": "expected_cost"})[1]  # its models have chances of success: strong, mid, weak
    names = {"best": "strong", "strong": "strong", "mid": "mid", "cheap": "weak"}
    honest = [{**r, "served_model": names[r["served_model"]]} for r in rows(1200)]
    loud = [{**r, "served_model": "strong"} for r in poison_rows(600, honest[0]["ts"], 12000)]
    assert len(success.examples(loud, cfg)) == 600  # alone, nothing limits it
    exs = success.examples(sorted(honest + loud, key=lambda r: r["ts"]), cfg)
    mallory = [e for e in exs if e.user == "mallory"]
    assert 0 < len(mallory) <= 0.05 * len(exs) + 1
    assert len(mallory) <= 0.05 * sum(e.y < 1 for e in exs) + 1  # and of the failures: they're what moves a model's ability
    assert len([e for e in exs if e.user != "mallory"]) == len(success.examples(honest, cfg)) == 1200
    # The held-out fifth keeps the shares as well: a caller with half of the newest task starts is cut there.
    late = [success.Example("coding", "strong", 1.0, 0.0, "ops", ts=float(10_000 + 2 * i + 1), user="mallory") for i in range(100)]
    early = [success.Example("coding", "strong", 1.0, 1.0, "eng", ts=float(i), user=f"u{i}") for i in range(800)]
    mixed = early + [success.Example("coding", "strong", 1.0, 1.0, "eng", ts=float(10_000 + 2 * i), user=f"v{i}") for i in range(100)] + late
    assert success.train(mixed, LR.fv)["metrics"]["holdout"]["examples"] == 200
    result = success.train(mixed, LR.fv, shares=cfg.routing.learned)
    assert result["metrics"]["holdout"]["examples"] < 115  # 100 others' and about 5 of the caller's 100


# ---------------------------------------------------------------- old model versions are deleted


async def test_old_model_versions_are_deleted_and_the_one_in_use_never_is(store):
    doc = {"format": 1, "weights": "x" * 100}
    for i in range(1, 8):
        assert await store.save_router_model(doc, {"n": i}, "test", active=i == 2) == i
    assert await store.prune_router_models(3) == 3
    assert [m["version"] for m in await store.router_models(20)] == [7, 6, 5, 2]
    assert await store.router_model_version() == 2 and (await store.router_model(2))["doc"] == doc
    assert await store.router_model(1) is None
    assert await store.prune_router_models(3) == 0
    assert await store.save_router_model(doc, {}, "test", active=True) == 8  # a version number is never used twice
    assert await store.prune_router_models(1) == 4
    assert [m["version"] for m in await store.router_models(20)] == [8]


async def test_training_keeps_the_newest_versions_only():
    store, state = MemoryStore(), MemoryState()
    cfg = plain_cfg({"mode": "shadow", "keep_models": 2})
    await store.set_setting(KEY_SETTING, "test-feature-key")
    for r in rows(1200):
        await store.record_route_features(r)
    versions = [(await learned_jobs.train_and_save(cfg, store, state, "test"))["version"] for _ in range(3)]
    assert versions == [1, 2, 3]
    assert [m["version"] for m in await store.router_models(20)] == [3, 2]
    assert await store.router_model_version() == 3
    assert (await learned_jobs.status(cfg, store, None))["keep_models"] == 2
