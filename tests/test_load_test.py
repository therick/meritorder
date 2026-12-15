"""Load tests (loadtest.py): the gateway path for a load test's key (a fake provider, nothing charged, learned or cached),
the run's ramp, recommendation, cancel and lease, the admin API, and a short ramp end to end."""

from __future__ import annotations

import asyncio
import copy
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import yaml

from conftest import ADMIN_KEY, LEAD_KEY, TEST_CONFIG, TEST_KEY, auth
from meritorder import loadtest
from meritorder.app import build_gateway, create_app
from meritorder.backends.mock import LOAD_TEST_BACKEND, LoadTestBackend, fake_profile
from meritorder.config import load_config
from meritorder.configstore import load_active
from meritorder.loadtest import Fake, LoadTestRequest, Sample, StopAt
from meritorder.state import MemoryState
from meritorder.store import MemoryStore

FINANCE_KEY = "mo-finance-key"
REAL = "https://api.provider.test/v1"  # a real-looking API backend: the network guard (conftest) fails any call to it


def lt_config() -> dict:
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"]["provider"] = {"format": "openai", "base_url": REAL}
    raw["models"]["real"] = {"quality": {"coding": 4, "general": 4},
                             "routes": [{"backend": "provider", "model": "real-1", "price": {"input": 5, "output": 25}}]}
    raw["routing"] = {"learned": {"mode": "shadow"}}
    raw["teams"]["default"].update(response_cache={"enabled": True}, exploration={"enabled": True, "share": 0.5},
                                   rate_limits={"user_rpm": 2})
    raw["teams"]["other"] = {}
    raw["auth"]["static_keys"].append({"key": FINANCE_KEY, "user": "fin", "team": "default", "role": "finance"})
    return raw


@pytest.fixture
async def gw(tmp_path):
    raw = lt_config()
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    g = build_gateway(load_config(path), store=MemoryStore(), state=MemoryState())
    g.file_raw = raw
    await load_active(g)
    yield g
    await g.drain()


@pytest.fixture
async def http(gw):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw)), base_url="http://test") as c:
        yield c


async def lt_key(gw, run_id: str = "lt_test", team: str = "default") -> str:
    _, secret = await gw.store.create_key("root", team, "user", name="load test", tags={"load_test": run_id})
    return secret


FAST = {"x-meritorder-fake-ttft-ms": "0", "x-meritorder-fake-tokens-per-second": "2000", "x-meritorder-fake-output-tokens": "5"}


def chat(model: str = "auto", stream: bool = False, text: str = "write a python function that parses dates") -> dict:
    body = {"model": model, "max_tokens": 50, "messages": [{"role": "user", "content": text}]}
    return {**body, "stream": True} if stream else body


async def rows(gw) -> list[dict]:
    await gw.drain()
    return (await gw.store.recent(1000))[::-1]


# ------------------------------------------------------------------ the gateway path


@pytest.mark.parametrize("stream", [False, True])
async def test_load_test_requests_reach_the_fake_cost_nothing_and_teach_nothing(gw, http, monkeypatch, stream):
    calls: dict[str, list] = {k: [] for k in ("send", "worked", "failed", "speed", "features", "judged", "explore", "spend", "health",
                                              "decide_explore", "placement", "learn_tokens", "pauses")}

    async def real_send(*a, **k):
        calls["send"].append(a)
        raise AssertionError("a real backend was called")

    for b in gw.backends.values():
        monkeypatch.setattr(b, "send", real_send)
    monkeypatch.setattr(gw, "backend_worked", lambda *a, **k: calls["worked"].append(a))
    monkeypatch.setattr(gw, "backend_failed", lambda *a, **k: calls["failed"].append(a))
    monkeypatch.setattr(gw.router.speeds, "record", lambda *a, **k: calls["speed"].append(a))
    monkeypatch.setattr(gw, "learn_tokens", lambda *a, **k: calls["learn_tokens"].append(a))
    monkeypatch.setattr(gw.router.pauses, "observe", lambda *a, **k: calls["pauses"].append(a))

    async def features(row):
        calls["features"].append(row)

    async def pick(*a, **k):
        calls["judged"].append(a)

    monkeypatch.setattr(gw.store, "record_route_features", features)
    monkeypatch.setattr(gw.judged, "pick", pick)
    decide = gw.router.decide

    def spy_decide(*a, **k):
        calls["decide_explore"].append(k.get("explore"))
        return decide(*a, **k)

    monkeypatch.setattr(gw.router, "decide", spy_decide)
    record = gw.state.record_request

    async def spy_record(event, health, spend_keys, amount, extra=None):
        calls["spend"].append((spend_keys, amount, extra))
        calls["health"].append(health)
        return await record(event, health, spend_keys, amount, extra)

    monkeypatch.setattr(gw.state, "record_request", spy_record)

    key = await lt_key(gw)
    for path, model in (("/v1/messages", "big"), ("/v1/chat/completions", "small"), ("/v1/chat/completions", "real"),
                        ("/v1/messages", "auto"), ("/v1/messages", "auto")):
        r = await http.post(path, headers={**auth(key), **FAST, "x-session-id": "lt-1"}, json=chat(model, stream))
        assert r.status_code == 200, r.text
        body = r.text
        assert "lorem" in body  # the fake's words
        assert float(r.headers["x-meritorder-gateway-ms"]) >= 0 and r.headers["x-meritorder-replica"]
        assert r.headers.get("x-meritorder-cost-usd", "0.000000") == "0.000000"
    out = await rows(gw)
    assert len(out) == 5
    for row in out:
        assert row["backend"] == LOAD_TEST_BACKEND and row["backend_kind"] == "mock" and row["status"] == 200
        assert row["actual_cost"] == 0 and row["baseline_cost"] == 0 and row["served_api_cost"] == 0 and row["list_cost"] == 0
        assert not any(row[f] for f in row if f.startswith("savings_"))
        assert row["tags"]["load_test"] == "lt_test" and "explore" not in row["tags"]
        assert row["output_tokens"] == 5
    assert {r["served_model"] for r in out} >= {"big", "small", "real"}  # routed as normal, to the real routes' models
    assert not calls["send"] and not calls["worked"] and not calls["failed"]
    assert not calls["speed"] and not calls["features"] and not calls["judged"] and not calls["learn_tokens"] and not calls["pauses"]
    assert calls["decide_explore"] and not any(calls["decide_explore"])
    assert all(keys == [] and not extra for keys, _, extra in calls["spend"])  # no spend counter, no budget
    assert all(h is None for h in calls["health"])  # nothing said of any backend's health
    assert gw.inflight.counts() == {} or not any(gw.inflight.counts().values())
    # The response cache was neither read nor written: the same request from a person goes to the real backend's mock.
    monkeypatch.undo()
    r = await http.post("/v1/messages", headers={**auth(), "x-session-id": "person"}, json=chat("big"))
    assert r.status_code == 200 and r.headers["x-meritorder-backend"] == "mock-anthropic" and "lorem" not in r.text


async def test_load_test_never_reads_the_response_cache(gw, http):
    # A person's answer is cached; the same request on a load test's key still goes to the fake.
    body = chat("big", text="hello cache")
    assert (await http.post("/v1/messages", headers=auth(), json=body)).status_code == 200
    await gw.drain()
    again = await http.post("/v1/messages", headers=auth(), json=body)
    assert again.headers["x-meritorder-backend"] == "response-cache"
    r = await http.post("/v1/messages", headers={**auth(await lt_key(gw)), **FAST}, json=body)
    assert r.status_code == 200 and "lorem" in r.text and r.headers["x-meritorder-backend"] != "response-cache"


async def test_learned_router_rows_are_written_for_people_not_load_tests(gw, http):
    assert (await http.post("/v1/chat/completions", headers={**auth(), "x-session-id": "p"}, json=chat("big"))).status_code == 200
    await gw.drain()
    since = datetime.now(UTC) - timedelta(days=1)
    people = await gw.store.route_features(since)
    assert len(people) == 1  # the learned router is on and records a person's request
    key = await lt_key(gw)
    assert (await http.post("/v1/chat/completions", headers={**auth(key), **FAST, "x-session-id": "lt"}, json=chat("big"))).status_code == 200
    await gw.drain()
    assert len(await gw.store.route_features(since)) == 1


async def test_fake_headers_are_ignored_for_normal_keys(gw, http):
    slow = {"x-meritorder-fake-ttft-ms": "5000", "x-meritorder-fake-output-tokens": "4000"}
    t = time.monotonic()
    r = await http.post("/v1/messages", headers={**auth(), **slow}, json=chat("big", text="ignored headers"))
    assert r.status_code == 200 and time.monotonic() - t < 2
    assert r.headers["x-meritorder-backend"] == "mock-anthropic" and "lorem" not in r.text
    assert "x-meritorder-gateway-ms" not in r.headers and "x-meritorder-replica" not in r.headers
    row = (await rows(gw))[-1]
    assert row["backend"] == "mock-anthropic" and row["actual_cost"] > 0


async def test_rate_limits_skipped_unless_the_test_asks(gw, http):
    key = await lt_key(gw)
    for _ in range(5):  # user_rpm is 2
        assert (await http.post("/v1/messages", headers={**auth(key), **FAST}, json=chat("big"))).status_code == 200
    statuses = [(await http.post("/v1/messages", headers={**auth(key), **FAST, loadtest.LIMITS_HEADER: "apply"},
                                 json=chat("big"))).status_code for _ in range(4)]
    assert 429 in statuses


async def test_load_test_key_works_only_for_chat(gw, http):
    key = await lt_key(gw)
    assert (await http.post("/v1/embeddings", headers=auth(key), json={"model": "embed-small", "input": "x"})).status_code == 403
    r = await http.post("/v1/responses", headers=auth(key), json={"model": "big", "input": "hi"})
    assert r.status_code == 403
    assert (await http.get("/v1/admin/load-tests", headers=auth(key))).status_code == 403


async def test_load_test_key_acts_on_the_chosen_team(gw, http):
    await gw.store.upsert_user("root", "ops", "admin")
    key = await lt_key(gw, team="other")
    r = await http.post("/v1/messages", headers={**auth(key), **FAST}, json=chat("big"))
    assert r.status_code == 200
    assert (await rows(gw))[-1]["team"] == "other"


async def test_reserved_tag_refused_on_key_creation(http):
    r = await http.post("/v1/admin/keys", headers=auth(ADMIN_KEY), json={"user": "bob", "tags": {"load_test": "lt_x"}})
    assert r.status_code == 422 and "reserved" in r.text


async def test_fake_profile_is_clamped_and_paced():
    assert fake_profile({}) == (400, 80, 200)
    assert fake_profile({"x-meritorder-fake-ttft-ms": "-5", "x-meritorder-fake-tokens-per-second": "99999",
                         "x-meritorder-fake-output-tokens": "nope"}) == (0, 2000, 200)
    fake = LoadTestBackend("openai")
    t = time.monotonic()
    resp = await fake.send({"model": "m", "messages": [{"role": "user", "content": "x" * 400}], "stream_options": {"include_usage": True}},
                           True, {"x-meritorder-fake-ttft-ms": "100", "x-meritorder-fake-tokens-per-second": "100",
                                  "x-meritorder-fake-output-tokens": "20"})
    events = [e async for e in resp.events]
    took = time.monotonic() - t
    assert 0.29 <= took < 0.6  # 100 ms + 20 tokens at 100 a second
    assert events[-1].data == "[DONE]" and '"completion_tokens":20' in events[-2].data


# ------------------------------------------------------------------ the run: ramp, verdicts, recommendation


def sample(latency: float, ok: bool = True, error: str | None = None, replica: str = "a") -> Sample:
    return Sample(ok, error, latency, None, 1.0, replica, 200 if ok else 500)


def test_ramp_steps_and_verdicts():
    assert [loadtest.next_concurrency(c, 256) for c in (1, 2, 4, 6, 9, 200)] == [2, 3, 6, 9, 14, 256]
    fake = Fake(ttft_ms=100, tokens_per_second=100, output_tokens=100)  # the fake's own time: 1,100 ms
    held = loadtest.summarize(4, 10, [sample(1120) for _ in range(98)] + [sample(1150)] * 2, fake)
    assert held["added_ms"]["p99"] == 50.0 and held["rps"] == 10.0 and loadtest.verdict(held, StopAt()) is None
    slow = loadtest.summarize(8, 10, [sample(1500) for _ in range(100)], fake)
    assert loadtest.verdict(slow, StopAt(p99_added_ms=250)) == "latency"
    errs = loadtest.summarize(8, 10, [sample(1120)] * 90 + [sample(5, False, "server")] * 10, fake)
    assert loadtest.verdict(errs, StopAt()) == "errors"
    limited = loadtest.summarize(8, 10, [sample(1120)] * 90 + [sample(5, False, "rate_limited")] * 10, fake)
    assert loadtest.verdict(limited, StopAt()) == "rate_limits" and limited["errors"]["rate_limited"] == 10


def test_recommendation_math():
    steps = [{"concurrency": 4, "rps": 40.0, "requests": 400, "ok": 400, "errors": {"rate_limited": 0}, "added_ms": {"p99": 20},
              "replicas": {"a": 200, "b": 200}, "broke": None},
             {"concurrency": 6, "rps": 60.0, "requests": 600, "ok": 600, "errors": {"rate_limited": 0}, "added_ms": {"p99": 90},
              "replicas": {"a": 300, "b": 300}, "broke": None},
             {"concurrency": 9, "rps": 61.0, "requests": 610, "ok": 610, "errors": {"rate_limited": 0}, "added_ms": {"p99": 900},
              "replicas": {"a": 305, "b": 305}, "broke": "latency"}]
    cap = loadtest.capacity(steps, "ramp", "latency")
    assert cap == {"rps": 60.0, "concurrency": 6, "replicas": 2, "per_replica_rps": 30.0, "limited_by": "latency"}
    peak = {"at": datetime(2026, 12, 11, 15, 42, tzinfo=UTC), "requests": 3000}  # 50 a second
    rec = loadtest.recommend(cap, steps, peak, "default", "ramp", "latency")
    assert rec["peak_rps"] == 50.0 and rec["peak_at"] == "2026-12-11T15:42:00+00:00" and rec["peak_window_days"] == 7
    assert rec["replicas_needed"] == 4 and rec["replicas_now"] == 2 and rec["headroom"] == 2.0  # ceil(50 * 2 / 30)
    assert any("At 9 clients" in n for n in rec["notes"]) and any("add a replica and run again" in n for n in rec["notes"])
    assert not any("capacity" in n and "busiest minute" in n for n in rec["notes"])  # the page says that itself
    quiet = loadtest.recommend(cap, steps, None, "default", "ramp", "latency")
    assert quiet["replicas_needed"] == 2 and quiet["peak_rps"] == 0 and quiet["peak_at"] is None  # never fewer than two
    assert loadtest.capacity([{**steps[0], "broke": "errors"}], "ramp", "errors") is None
    assert loadtest.capacity([steps[0]], "steady", "time")["limited_by"] == "time"
    assert loadtest.capacity([{**steps[0], "broke": "latency"}], "steady", "latency") is None


def test_request_validation():
    with pytest.raises(ValueError):
        LoadTestRequest(start_concurrency=10, max_concurrency=5)
    with pytest.raises(ValueError):
        LoadTestRequest(max_concurrency=5000)
    with pytest.raises(ValueError):
        LoadTestRequest(fake={"ttft_ms": 20000})
    with pytest.raises(ValueError):
        LoadTestRequest(mode="ramp", duration_seconds=45)
    assert LoadTestRequest(mode="steady", duration_seconds=45).duration_seconds == 45


async def queued(store, request: dict | None = None) -> dict:
    run = await store.create_load_test({"id": loadtest.new_run_id(), "created_by": "root", "team": "default",
                                        "request": LoadTestRequest(**(request or {})).model_dump()})
    return await store.claim_load_test() if run else None


async def test_ramp_stops_at_the_first_step_that_breaks(monkeypatch):
    store = MemoryStore()
    run = await queued(store)
    seen = []

    async def fake_step(http, pool, c, seconds, req, stop, done):
        seen.append(c)
        latency = scheduled + (40 if c < 9 else 600)  # 9 clients is where it breaks
        out = [Sample(True, None, latency, None, 2.0, f"r{i % 2}", 200) for i in range(c * 10)]
        done.extend(out)
        return out, 10.0

    req = LoadTestRequest.model_construct(**{**LoadTestRequest().model_dump(), "fake": Fake(), "stop_at": StopAt(),
                                             "start_concurrency": 4, "max_concurrency": 64, "step_seconds": 0, "duration_seconds": 60})
    scheduled = loadtest.scheduled_ms(req.fake)
    monkeypatch.setattr(loadtest, "run_step", fake_step)
    row = await loadtest.execute(store, run, "http://unused", "k", client=httpx.AsyncClient(), req=req,
                                 peak={"at": datetime.now(UTC), "requests": 600})
    assert row["status"] == "done" and seen == [4, 6, 9]
    res = row["results"]
    assert [s["broke"] for s in res["steps"]] == [None, None, "latency"]
    assert res["capacity"]["concurrency"] == 6 and res["capacity"]["limited_by"] == "latency" and res["capacity"]["replicas"] == 2
    assert res["recommendation"]["replicas_needed"] == 7  # 10 a second at the peak, twice over, at 3 a second a replica


async def test_ramp_stops_at_max_concurrency_and_time(monkeypatch):
    store = MemoryStore()

    async def fake_step(http, pool, c, seconds, req, stop, done):
        out = [Sample(True, None, loadtest.scheduled_ms(req.fake) + 5, None, 1.0, "r", 200) for _ in range(c)]
        return out, 0.0

    monkeypatch.setattr(loadtest, "run_step", fake_step)
    base = {**LoadTestRequest().model_dump(), "fake": Fake(), "stop_at": StopAt()}
    req = LoadTestRequest.model_construct(**{**base, "start_concurrency": 2, "max_concurrency": 5, "step_seconds": 0, "duration_seconds": 60})
    row = await loadtest.execute(store, await queued(store), "http://unused", "k", client=httpx.AsyncClient(), req=req, peak=None)
    assert [s["concurrency"] for s in row["results"]["steps"]] == [2, 3, 5]
    assert row["results"]["capacity"]["limited_by"] == "max_concurrency"
    # A step that wouldn't fit in what's left of the time isn't started.
    req = LoadTestRequest.model_construct(**{**base, "start_concurrency": 2, "max_concurrency": 64, "step_seconds": 10, "duration_seconds": 5})
    row = await loadtest.execute(store, await queued(store), "http://unused", "k", client=httpx.AsyncClient(), req=req, peak=None)
    assert row["results"]["steps"] == [] and row["results"]["capacity"] is None


async def test_cancel_stops_a_running_test(monkeypatch):
    store = MemoryStore()
    monkeypatch.setattr(loadtest, "SAVE_SECONDS", 0.05)
    run = await queued(store)

    async def fake_step(http, pool, c, seconds, req, stop, done):
        await store.update_load_test(run["id"], status="cancelling")  # as POST .../cancel does
        await asyncio.wait_for(stop.wait(), 2)
        return [], 0.1

    monkeypatch.setattr(loadtest, "run_step", fake_step)
    t = time.monotonic()
    row = await loadtest.execute(store, run, "http://unused", "k", client=httpx.AsyncClient(), peak=None)
    assert row["status"] == "cancelled" and row["finished_at"] and time.monotonic() - t < 2
    assert row["results"]["steps"] == []


async def test_lease_expiry_marks_interrupted():
    store = MemoryStore()
    run = await queued(store)
    old = (datetime.now(UTC) - timedelta(minutes=10)).isoformat(timespec="seconds")
    await store.update_load_test(run["id"], progress={"lease": {"owner": "gone", "at": old}})
    assert await loadtest.interrupted(store) == 1
    row = await store.get_load_test(run["id"])
    assert row["status"] == "failed" and row["error"].startswith("interrupted")
    # A fresh lease is left alone, and once it's failed a new test can start.
    run2 = await queued(store)
    await store.update_load_test(run2["id"], progress={"lease": loadtest.lease("me")})
    assert await loadtest.interrupted(store) == 0


async def test_one_test_at_a_time():
    store = MemoryStore()
    assert await store.create_load_test({"id": "lt_1", "created_by": "a", "team": "default", "request": {}})
    assert await store.create_load_test({"id": "lt_2", "created_by": "a", "team": "default", "request": {}}) is None
    await store.update_load_test("lt_1", status="done")
    assert await store.create_load_test({"id": "lt_3", "created_by": "a", "team": "default", "request": {}})


async def test_busiest_minute_leaves_out_load_tests():
    from conftest import ledger_row

    store = MemoryStore()
    now = datetime.now(UTC).replace(second=5, microsecond=0)
    for i in range(3):
        await store.record(ledger_row(ts=now - timedelta(hours=1), backend="mock"))
    for i in range(10):
        await store.record(ledger_row(ts=now, backend=LOAD_TEST_BACKEND))
    await store.record(ledger_row(ts=now - timedelta(days=9), backend="mock"))
    found = await store.busiest_minute(now - timedelta(days=7))
    assert found["requests"] == 3 and found["at"] == (now - timedelta(hours=1)).replace(second=0)


# ------------------------------------------------------------------ the admin API


async def test_admin_api(gw, http):
    body = {"mode": "ramp", "team": "default", "max_concurrency": 16}
    for key in (LEAD_KEY, FINANCE_KEY, TEST_KEY):
        assert (await http.post("/v1/admin/load-tests", headers=auth(key), json=body)).status_code == 403
        assert (await http.get("/v1/admin/load-tests", headers=auth(key))).status_code == 403
    assert (await http.post("/v1/admin/load-tests", headers=auth(ADMIN_KEY), json={**body, "team": "nope"})).status_code == 422
    assert (await http.post("/v1/admin/load-tests", headers=auth(ADMIN_KEY), json={**body, "step_seconds": 5})).status_code == 422
    r = await http.post("/v1/admin/load-tests", headers=auth(ADMIN_KEY), json=body)
    assert r.status_code == 201
    run = r.json()
    assert run["id"].startswith("lt_") and run["status"] == "queued" and run["created_by"] == "root"
    assert run["request"]["fake"] == {"ttft_ms": 400, "tokens_per_second": 80, "output_tokens": 200}  # defaults filled
    assert (await http.post("/v1/admin/load-tests", headers=auth(ADMIN_KEY), json=body)).status_code == 409
    listing = (await http.get("/v1/admin/load-tests", headers=auth(ADMIN_KEY))).json()
    assert [r["id"] for r in listing["runs"]] == [run["id"]] and listing["runner"] is None and listing["peak"] is None
    assert (await http.get(f"/v1/admin/load-tests/{run['id']}", headers=auth(ADMIN_KEY))).json()["status"] == "queued"
    assert (await http.get("/v1/admin/load-tests/lt_nope", headers=auth(ADMIN_KEY))).status_code == 404
    r = await http.post(f"/v1/admin/load-tests/{run['id']}/cancel", headers=auth(ADMIN_KEY))
    assert r.json()["status"] == "cancelled"
    assert (await http.post(f"/v1/admin/load-tests/{run['id']}/cancel", headers=auth(ADMIN_KEY))).status_code == 409
    assert (await http.post("/v1/admin/load-tests", headers=auth(ADMIN_KEY), json=body)).status_code == 201  # free again


# ------------------------------------------------------------------ end to end


async def test_short_ramp_end_to_end(gw, http, monkeypatch):
    """The worker's loop claims an admin's queued test, makes its key, ramps against the gateway in-process, saves the
    steps and a recommendation, and revokes the key."""
    monkeypatch.setattr(loadtest, "SAVE_SECONDS", 0.2)
    r = await http.post("/v1/admin/load-tests", headers=auth(ADMIN_KEY),
                        json={"mode": "ramp", "body": "mixed", "start_concurrency": 2, "max_concurrency": 4, "step_seconds": 10,
                              "duration_seconds": 60, "fake": {"ttft_ms": 20, "tokens_per_second": 1000, "output_tokens": 20},
                              "stop_at": {"p99_added_ms": 5000, "error_rate": 0.5}})
    rid = r.json()["id"]
    short = LoadTestRequest.model_construct(**{**LoadTestRequest(**r.json()["request"]).model_dump(),
                                               "fake": Fake(ttft_ms=20, tokens_per_second=1000, output_tokens=20),
                                               "stop_at": StopAt(p99_added_ms=5000, error_rate=0.5), "step_seconds": 0.5})
    real_execute = loadtest.execute

    async def quick(store, run, url, key, client=None, owner=None, peak=None, req=None):
        return await real_execute(store, run, url, key, client=client, owner=owner, peak=peak, req=short)

    monkeypatch.setattr(loadtest, "execute", quick)
    await loadtest.worker_loop(gw.store, "http://test", once=True, client=http)
    row = await gw.store.get_load_test(rid)
    assert row["status"] == "done", row["error"]
    steps = row["results"]["steps"]
    assert [s["concurrency"] for s in steps] == [2, 3, 4]
    assert all(s["ok"] == s["requests"] > 0 and s["ttft_ms"] for s in steps)
    assert all(s["added_ms"]["p50"] is not None and s["replicas"] for s in steps)
    cap = row["results"]["capacity"]
    assert cap["concurrency"] == 4 and cap["limited_by"] == "max_concurrency" and cap["replicas"] == 1
    assert row["results"]["recommendation"]["replicas_needed"] >= 2
    assert (await gw.store.get_setting(loadtest.RUNNER_SETTING))["gateway"] == "http://test"
    keys = [k for k in await gw.store.list_keys() if (k.get("tags") or {}).get("load_test") == rid]
    assert len(keys) == 1 and keys[0]["revoked_at"] is not None
    ledger = [r for r in await rows(gw) if (r.get("tags") or {}).get("load_test") == rid]
    assert ledger and all(r["backend"] == LOAD_TEST_BACKEND and r["actual_cost"] == 0 for r in ledger)
    assert {r["client_format"] for r in ledger} == {"anthropic", "openai"}
