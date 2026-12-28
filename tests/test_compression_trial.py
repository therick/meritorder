"""Whether compression helps (decision 116): sessions held out at random, and the report that compares them."""

import math
import random
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from conftest import ADMIN_KEY, LEAD_KEY, TEST_KEY, auth, ledger, ledger_row
from pydantic import ValidationError

from meritorder import cli, compression_trial, outcomes
from meritorder.app import build_gateway
from meritorder.compression import ARM_TAG, COMPRESSED, HELD_OUT, SHARE_TAG, CompressionConfig, draw_arm
from meritorder.compression_trial import MIN_SESSIONS, SETTLED, ratio, report

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
SINCE = NOW - timedelta(days=30)
LOG = "\x1b[32mok\x1b[0m   \n" * 3 + "Downloading... 50%\n" * 400 + "2 failed, 10 passed"


# ------------------------------------------------------------------ the draw


def test_the_draw_is_fixed_random_and_only_grows_with_the_share():
    keys = [f"5:alice:{uuid.UUID(int=i)}" for i in range(20_000)]
    small = {k for k in keys if draw_arm("eng", k, 0.1) == HELD_OUT}
    assert small == {k for k in keys if draw_arm("eng", k, 0.1) == HELD_OUT}
    assert 0.09 < len(small) / len(keys) < 0.11
    large = {k for k in keys if draw_arm("eng", k, 0.5) == HELD_OUT}
    assert small < large and 0.48 < len(large) / len(keys) < 0.52
    assert not [k for k in keys if draw_arm("eng", k, 0) == HELD_OUT]
    assert small != {k for k in keys if draw_arm("ops", k, 0.1) == HELD_OUT}
    assert draw_arm("eng", "half an emoji \ud83d", 0.5) in (HELD_OUT, COMPRESSED)


def test_the_share_is_at_most_half():
    assert CompressionConfig().holdout == 0 and not CompressionConfig(holdout=0.5).on
    for bad in (-0.1, 0.51):
        with pytest.raises(ValidationError):
            CompressionConfig(holdout=bad)


def named(arm: str, share: float = 0.5, user: str = "alice") -> str:
    """A session id that draws this arm."""
    return next(s for i in range(1000) if draw_arm("default", f"{len(user)}:{user}:{(s := f'sess-{i}')}", share) == arm)


def turn(results: int = 1, text: str = LOG) -> dict:
    messages: list = [{"role": "user", "content": "run the tests"}]
    for i in range(results):
        messages += [{"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "bash", "input": {"command": "pytest"}}]},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": text}]}]
    return {"model": "big", "max_tokens": 10, "messages": messages}


@pytest.fixture
def sent(gateway, monkeypatch):
    """The gateway with rules on and half its sessions held out; what each request sent upstream."""
    gateway.cfg.team("default").compression = CompressionConfig(enabled=True, min_chars=200, max_chars=2000, holdout=0.5)
    bodies = []
    for b in gateway.backends.values():
        monkeypatch.setattr(b, "send", lambda body, *a, _send=b.send, **kw: (bodies.append(body), _send(body, *a, **kw))[1])
    return bodies


async def post(client, body, session, **headers):
    named_as = {"x-session-id": session} if session else {}
    r = await client.post("/v1/messages", headers={**auth(TEST_KEY), **named_as, **headers}, json=body)
    assert r.status_code == 200, r.text


async def test_a_held_out_session_goes_uncompressed_on_every_turn(gateway, client, sent):
    for arm in (HELD_OUT, COMPRESSED):
        sent.clear()
        for n in (1, 2, 3):
            await post(client, turn(n), named(arm))
        for body in sent:
            results = [b["content"] for m in body["messages"] if isinstance(m["content"], list) for b in m["content"] if b["type"] == "tool_result"]
            whole = [r if isinstance(r, str) else r[0]["text"] for r in results]
            assert all((LOG == t) is (arm == HELD_OUT) for t in whole) and whole
    rows = await ledger(gateway)
    assert [r["tags"][ARM_TAG] for r in rows] == [HELD_OUT] * 3 + [COMPRESSED] * 3 and {r["tags"][SHARE_TAG] for r in rows} == {"0.5"}
    assert [r["tags"].get("compression") for r in rows] == [None] * 3 + ["rules"] * 3


async def test_every_request_of_the_session_is_tagged(gateway, client, sent):
    """Also those with nothing to compress, and a subagent's or a side request's under the same session."""
    s = named(COMPRESSED)
    await post(client, {"model": "big", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}, s)
    await post(client, turn(), s, **{"x-claude-code-agent-id": "sub-1"})
    await post(client, turn(), s, **{"x-claude-code-request-class": "auxiliary"})
    assert [r["tags"][ARM_TAG] for r in await ledger(gateway)] == [COMPRESSED] * 3


async def test_another_gateway_draws_the_same(gateway, client, sent, cfg):
    other = build_gateway(cfg, store=gateway.store, state=gateway.state)
    other.cfg.team("default").compression = gateway.cfg.team("default").compression
    import httpx

    from meritorder.app import create_app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=other)), base_url="http://two") as two:
        for i in range(12):
            await post(client, turn(1), f"s-{i}")
            await post(two, turn(2), f"s-{i}")
    await other.drain()
    arms: dict[str, set] = {}
    for r in await ledger(gateway):
        arms.setdefault(r["session_id"], set()).add(r["tags"][ARM_TAG])
    assert len(arms) == 12 and all(len(a) == 1 for a in arms.values()) and {a for s in arms.values() for a in s} == {HELD_OUT, COMPRESSED}


async def test_clients_and_keys_cant_set_the_tags(gateway, client, sent):
    s = named(COMPRESSED)
    await post(client, turn(), s, **{"x-meritorder-tags": f"{ARM_TAG}={HELD_OUT},{SHARE_TAG}=0.01,project=x"})
    gateway.cfg.team("default").compression.holdout = 0
    await post(client, turn(), s, **{"x-meritorder-tags": f"{ARM_TAG}={HELD_OUT},{SHARE_TAG}=0.01"})
    first, second = await ledger(gateway)
    assert (first["tags"][ARM_TAG], first["tags"][SHARE_TAG], first["tags"]["project"]) == (COMPRESSED, "0.5", "x")
    assert ARM_TAG not in second["tags"] and SHARE_TAG not in second["tags"]


async def test_sessions_nobody_named_and_teams_without_compression_take_no_part(gateway, client, sent):
    for i in range(6):  # no session header: the id is a guess from the first prompt
        await post(client, {**turn(), "system": f"assistant {i}"}, None)
    assert LOG not in str(sent) and all(ARM_TAG not in r["tags"] for r in await ledger(gateway))
    gateway.cfg.team("default").compression = CompressionConfig(holdout=0.5)
    await post(client, turn(), named(HELD_OUT))
    assert ARM_TAG not in (await ledger(gateway))[-1]["tags"]


async def test_model_based_compression_is_held_out_too(gateway, monkeypatch):
    asked = []

    class Compressor:
        async def compress(self, team, cfg, items):
            asked.append(items)
            return {t: "short" for t, _ in items}, {}

    gateway.compressor = Compressor()
    team = gateway.cfg.team("default")
    team.compression = CompressionConfig(model={"enabled": True, "min_chars": 100}, holdout=0.5)
    body = turn()
    assert (await gateway.compress(body, "anthropic", team, held_out=True))[0] is body and not asked
    assert "short" in str((await gateway.compress(body, "anthropic", team))[0]) and asked
    gateway.compressor = None


async def test_outcome_signals_read_the_result_as_the_client_sent_it(gateway, client, sent, monkeypatch):
    """Compression can't change what the tests seem to say: the outcome is read from the request before it's compressed."""
    gateway.cfg.routing.learned.mode = "shadow"
    seen = []
    real = outcomes.update
    monkeypatch.setattr(outcomes, "update", lambda state, body, *a: (seen.append(str(body)), real(state, body, *a))[1])
    text = "FAILED tests/test_a.py::test_total\n1 failed, 2 passed\n" + "Downloading... 50%\n" * 400  # the rules shorten this
    for arm in (HELD_OUT, COMPRESSED):
        s = named(arm)
        await post(client, {"model": "auto", "max_tokens": 5, "messages": [{"role": "user", "content": "run the tests"}]}, s)
        await post(client, {**turn(1, text), "model": "auto"}, s)
    await gateway.drain()
    assert len(seen) == 2 and seen[0] == seen[1] and "repeated" not in seen[1] and "repeated" in str(sent[-1])


# ------------------------------------------------------------------ the statistics


def session(i: int, arm: str, cost: float = 1.0, share: float = 0.5, **kw) -> dict:
    return {"team": "eng", "user_id": "u", "session_id": f"s{i}", "start": NOW - timedelta(days=2), "arms": [arm], "share": str(share), "turns": 4,
            "cost": cost, "input_tokens": 10, "cache_read_tokens": 80, "cache_write_tokens": 10, "output_tokens": 5, **kw}


def task(i: int, bad: bool = False, n: int = 0, **kw) -> dict:
    return {"request_id": f"r{i}-{n}", "team": "eng", "user_id": "u", "session_id": f"s{i}", "status": 200, "floor_raised": 3 if bad else None,
            "retried": False, "coding": None, **kw}


def arms(n: int, seed: int = 1, effect: float = 1.0, fails: tuple[float, float] = (0.05, 0.05), share: float = 0.5):
    rng = random.Random(seed)
    s, t = [], []
    for i in range(n):
        held = rng.random() < share
        s.append(session(i, HELD_OUT if held else COMPRESSED, rng.lognormvariate(0, 1) * (1 if held else effect), share))
        t += [task(i, rng.random() < fails[1 if held else 0], k) for k in range(rng.randint(1, 3))]
    return s, t


def test_ratio_matches_the_textbook_mean_and_clusters_by_session():
    xs = [1.0, 2.0, 4.0, 9.0]
    mean, se = ratio([(1, x, 1) for x in xs])
    assert mean == 4 and se == pytest.approx(math.sqrt(sum((x - 4) ** 2 for x in xs)) / 4)
    assert ratio([(3, x, 1) for x in xs]) == pytest.approx((mean, se))  # a common weight changes nothing
    assert ratio([]) is None and ratio([(1, 0, 0)]) is None
    # Ten sessions of ten tasks that all go the same way say as much as ten tasks, not a hundred.
    assert ratio([(1, 10 * (i % 2), 10) for i in range(10)])[1] == pytest.approx(ratio([(1, i % 2, 1) for i in range(10)])[1])


def test_no_verdict_before_there_are_enough_sessions():
    s, t = arms(2 * MIN_SESSIONS - 40, effect=0.01)  # a huge difference, still too few
    v = report(s, t, SINCE, NOW, True)["all"]["verdict"]
    assert v["code"] == "not_enough" and "Not enough data yet" in v["text"] and f"at least {MIN_SESSIONS}" in v["text"]
    assert report([], [], SINCE, NOW, True)["all"]["verdict"]["code"] == "not_enough"
    only = report([session(i, COMPRESSED) for i in range(500)], [], SINCE, NOW, True)["all"]
    assert only["verdict"]["code"] == "not_enough" and "0 held-out" in only["verdict"]["text"] and only["change"]["cost"] is None


def test_verdicts_follow_the_evidence():
    helps = report(*arms(4000, effect=0.7), SINCE, NOW, True)["all"]
    assert helps["verdict"]["code"] == "helps" and helps["change"]["cost"]["high"] < 0
    assert -0.4 < helps["change"]["cost"]["change"] < -0.2 and "succeed as often" in helps["verdict"]["text"]
    dearer = report(*arms(4000, effect=1.5), SINCE, NOW, True)["all"]["verdict"]
    assert dearer["code"] == "hurts" and "more" in dearer["text"]
    worse = report(*arms(4000, effect=0.7, fails=(0.3, 0.05)), SINCE, NOW, True)["all"]["verdict"]
    assert worse["code"] == "hurts" and (worse["cost"], worse["success"]) == ("less", "worse") and "less often" in worse["text"]
    s, _ = arms(4000, effect=0.7)
    assert report(s, [], SINCE, NOW, False)["all"]["verdict"]["success"] == "not_recorded"
    few = report(s, [task(i) for i in range(50)], SINCE, NOW, True)["all"]["verdict"]
    assert (few["code"], few["success"]) == ("cheaper", "not_enough")


def test_equal_arms_rarely_get_a_verdict():
    codes = [report(*arms(400, seed=i), SINCE, NOW, True)["all"]["verdict"]["cost"] for i in range(200)]
    assert codes.count("unclear") >= 193  # about 1 in 100 by chance


def test_no_failures_at_all_isnt_proof():
    s = [session(i, HELD_OUT if i % 2 else COMPRESSED) for i in range(240)]
    d = report(s, [task(i) for i in range(240)], SINCE, NOW, True)["all"]
    assert d["change"]["success"]["change"] == 0 and d["change"]["success"]["low"] < -0.02 and d["verdict"]["success"] == "unclear"


def test_one_huge_session_doesnt_decide():
    s = [session(i, HELD_OUT if i % 2 else COMPRESSED, 1 + (i % 7) / 10) for i in range(400)]
    s[1]["cost"] = 100_000.0  # a held-out one
    d = report(s, [], SINCE, NOW, True)["all"]
    assert d["arms"][HELD_OUT]["cost"] > 100 and d["arms"][HELD_OUT]["over_cap"] == 1 and d["verdict"]["cost"] == "unclear"


def test_different_shares_pool_without_bias():
    """A cheap team holding out half and a dear one a twentieth: unweighted, held-out sessions would look cheaper."""
    s = [session(i, HELD_OUT if i % 2 else COMPRESSED, 1.0, 0.5, team="cheap") for i in range(2000)]
    s += [session(i, HELD_OUT if i % 20 == 0 else COMPRESSED, 50.0, 0.05, team="dear") for i in range(2000)]
    rep = report(s, [], SINCE, NOW, True)
    assert abs(rep["all"]["change"]["cost"]["change"]) < 0.02 and [t["team"] for t in rep["teams"]] == ["cheap", "dear"]


def test_sessions_are_chosen_by_when_they_began():
    s = [session(1, COMPRESSED), session(2, COMPRESSED, start=NOW - SETTLED / 2), session(3, HELD_OUT, start=SINCE - timedelta(hours=1)),
         session(4, HELD_OUT, arms=[COMPRESSED, HELD_OUT]), session(5, HELD_OUT, arms=["", HELD_OUT]), session(6, HELD_OUT, share="x")]
    rep = report(s, [task(1, status=500), task(1, status=499, n=1), task(2, n=2)], SINCE, NOW, True)
    assert rep["left_out"] == {"running": 1, "earlier": 1, "changed": 3}
    a = rep["teams"][0]["arms"]
    assert (a[COMPRESSED]["sessions"], a[HELD_OUT]["sessions"], a[COMPRESSED]["tasks"]) == (1, 0, 1)
    assert a[COMPRESSED]["signals"]["interrupted"] == 1 and "abandoned" not in a[COMPRESSED]["signals"]


# ------------------------------------------------------------------ the store, the API and the CLI


async def record(store, session_id, arm, ago_hours, cost=1.0, team="default", user="alice", status=200, share="0.5"):
    tags = {ARM_TAG: arm, SHARE_TAG: share} if arm else {}
    await store.record(ledger_row(ts=datetime.now(UTC) - timedelta(hours=ago_hours), session_id=session_id, team=team, user_id=user, tags=tags,
                                  actual_cost=cost, input_tokens=10, cache_read_tokens=20, cache_write_tokens=5, output_tokens=3, status=status))


async def test_sessions_from_the_ledger(store):
    if hasattr(store, "ensure_partitions"):
        await store.ensure_partitions()
    now = datetime.now(UTC)
    await record(store, "a", COMPRESSED, 10)
    await record(store, "a", COMPRESSED, 9, 2.0)
    await record(store, "a", COMPRESSED, 8, 0.0, status=529)  # a failed try is no turn
    await record(store, "a", HELD_OUT, 9, user="bob")  # another person's session of the same name
    await record(store, "changed", None, 9)
    await record(store, "changed", HELD_OUT, 8)
    await record(store, "running", COMPRESSED, 30)
    await record(store, "running", COMPRESSED, 20)
    await record(store, "never", None, 9)
    await record(store, "other", HELD_OUT, 9, team="ops")
    rows = {(r["user_id"], r["session_id"]): r for r in await store.trial_sessions(now - timedelta(hours=24), now)}
    assert set(rows) == {("alice", "a"), ("bob", "a"), ("alice", "changed"), ("alice", "running"), ("alice", "other")}
    a = rows[("alice", "a")]
    assert (a["turns"], a["cost"], a["arms"], a["share"]) == (2, 3.0, [COMPRESSED], "0.5")
    assert (a["input_tokens"], a["cache_read_tokens"], a["cache_write_tokens"], a["output_tokens"]) == (30, 60, 15, 9)
    assert rows[("alice", "changed")]["arms"] == ["", HELD_OUT] and rows[("alice", "running")]["start"] < now - timedelta(hours=24)
    assert {r["team"] for r in await store.trial_sessions(now - timedelta(hours=24), now, "ops")} == {"ops"}


async def test_leads_see_only_their_team(gateway, client):
    if hasattr(gateway.store, "ensure_partitions"):
        await gateway.store.ensure_partitions()
    await record(gateway.store, "a", COMPRESSED, 10, 1.0)
    await record(gateway.store, "b", HELD_OUT, 10, 7.0, team="ops", user="root")
    admin = (await client.get("/v1/reports/compression", headers=auth(ADMIN_KEY))).json()
    assert [t["team"] for t in admin["teams"]] == ["default", "ops"] and admin["all"]["arms"][HELD_OUT]["cost"] == 7
    assert admin["all"]["verdict"]["code"] == "not_enough" and admin["recording"] is False
    lead = (await client.get("/v1/reports/compression?days=7", headers=auth(LEAD_KEY))).json()
    assert lead["team"] == "default" and lead["all"] is None and [t["team"] for t in lead["teams"]] == ["default"]
    assert "ops" not in str(lead) and lead["settings"] == [{"team": "default", "on": False, "holdout": 0.0}]
    assert (await client.get("/v1/reports/compression", headers=auth(TEST_KEY))).status_code == 403


def test_cli_prints_the_comparison(monkeypatch, capsys):
    def answer(rep):
        import httpx

        monkeypatch.setattr(cli.httpx, "get", lambda url, **kw: httpx.Response(200, json={**rep, "days": kw["params"]["days"]}))

    settings = {"settings": [{"team": "eng", "on": True, "holdout": 0.5}, {"team": "ops", "on": False, "holdout": 0.2}]}
    args = ["usage", "--compression", "--gateway", "http://gw", "--key", "k"]
    answer({**report(*arms(4000, effect=0.7), SINCE, NOW, True), **settings})
    cli.main([*args, "--days", "14"])
    out = capsys.readouterr().out
    assert "last 14 days (held out now: eng 50%)" in out and "eng: Compressed sessions cost" in out and "all teams:" in out
    assert "tasks that succeeded" in out and "points" in out
    answer({**report([], [], SINCE, NOW, True), **settings})
    cli.main(args)
    assert "no finished sessions" in capsys.readouterr().out
    answer({**report([session(1, COMPRESSED)], [], SINCE, NOW, True, pooled=False), "settings": []})
    cli.main(args)
    out = capsys.readouterr().out
    assert "held out now: none" in out and "Not enough data yet" in out and "all teams" not in out


def test_the_report_and_the_draw_agree_on_names():
    assert compression_trial.ARMS == (COMPRESSED, HELD_OUT)
