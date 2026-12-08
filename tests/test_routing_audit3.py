"""The third routing audit's fixes: the cost of a reply cut off while the gateway assembled it, an image mid-task on a
model that can't read it, a data policy during an outage, a tier's level when a session outgrows its model, evals and
rejected keys, a quality feed that loses a table, alias patterns and sibling models, a bad X-Route-Floor, and a pinned
backend that serves none of auto's models."""

import fnmatch
import re
import time
from pathlib import Path

import httpx
import pytest
import yaml
from conftest import ADMIN_KEY, auth
from test_http_backend import CHAT, Upstream, http_gateway, post, stream_response

from meritorder import agenttools, quality_data
from meritorder.backends.base import Backend
from meritorder.config import AgentToolsConfig, build_config, load_config
from meritorder.evals import jobs
from meritorder.evals.runner import KEY_REJECTED, TaskResult, _Turn, key_rejected, run_suite, score
from meritorder.router import Router, RoutingError
from meritorder.sessions import Session
from meritorder.state import MemoryState
from meritorder.store import MemoryStore

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
TOP = 0.7


def catalog(scores):
    measures = {m: {t: {"chance": round(s / 5 * TOP, 4)} for t, s in per.items()} for m, per in scores.items()}
    return {"quality": {"source": "epoch", "scale": "best", "scores": scores, "measures": measures}}


def build(models, backends, routing=None):
    raw = {"backends": backends, "models": models, "teams": {"default": {}},
           "routing": routing or {"model_choice": "threshold"}, "quality": {"scale": "best"}}
    scores = {n: dict(m["quality"]) for n, m in models.items()}
    cfg = build_config(raw, prices_data=catalog(scores), quiet=True)
    return Router(cfg, {b.name: Backend(b) for b in cfg.backends}), cfg


def P(k):
    return {"input": 5 * k, "output": 25 * k}


BODY = {"messages": [{"role": "user", "content": "find the memory leak in app.py"}], "tools": [{"name": "t"}]}
MID = {"messages": [{"role": "user", "content": "find the memory leak in app.py"},
                    {"role": "assistant", "content": "x", "tool_calls": [{"id": "1", "type": "function", "function": {"name": "t", "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": "1", "content": "ok"}], "tools": [{"name": "t"}]}
ZERO = {"x-meritorder-zero-retention": "required"}


# ------------------------------------------------------------------ E1: a reply cut off while the gateway assembled it

def openai_text(text: str) -> bytes:
    return ('data: {"id":"c","choices":[{"index":0,"delta":{"content":"%s"}}]}\n\n' % text).encode()


OPENAI_WHOLE = (b'data: {"id":"c","choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":"stop"}]}\n\n',
                b'data: {"id":"c","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2}}\n\n', b"data: [DONE]\n\n")
CLAUDE_START = (b'event: message_start\ndata: {"type":"message_start","message":{"id":"m","role":"assistant","content":[],'
                b'"usage":{"input_tokens":50,"output_tokens":1}}}\n\n'
                b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
                b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"'
                + b"word " * 200 + b'"}}\n\n')
CLAUDE_OVERLOADED = b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}\n\n'


async def rows_of(gw) -> dict[str, dict]:
    await gw.drain()
    rows = await gw.store.recent(10)
    assert len({r["backend"] for r in rows}) == len(rows)  # one row a backend
    return {r["backend"]: r for r in rows}


async def test_a_cut_off_assembled_reply_that_fails_over_leaves_a_row_for_what_the_first_provider_billed(monkeypatch):
    """No stream and no max_tokens: the gateway streams upstream and assembles. Provider A writes 400 words and the
    connection resets; B answers. A bills the prompt and what it wrote: its attempt has a row, estimated."""
    a = Upstream(lambda req: stream_response(openai_text("word " * 400), die=httpx.ReadError("connection reset")))
    b = Upstream(lambda req: stream_response(*OPENAI_WHOLE))
    gw = http_gateway(monkeypatch, a, b)
    r = await post(gw, CHAT)
    assert r.status_code == 200 and r.headers["x-meritorder-backend"] == "up-b"
    assert len(a.requests) == 1 and len(b.requests) == 1
    rows = await rows_of(gw)
    lost, answer = rows["up-a"], rows["up-b"]
    assert lost["status"] == 502 and lost["tags"]["usage"] == "estimated" and "broke off" in lost["error"]
    assert lost["input_tokens"] > 0 and lost["output_tokens"] >= 300 and lost["actual_cost"] > 0
    # An attempt's row: its cost with no baseline of its own (the answer's row carries the request's), a loss to routing.
    assert lost["baseline_cost"] == 0 and lost["savings_routing"] == pytest.approx(-lost["actual_cost"])
    assert answer["status"] == 200 and answer["actual_cost"] > 0 and "usage" not in answer["tags"]


@pytest.mark.parametrize("end", ["cut off", "error event"])
async def test_a_claude_reply_assembled_from_a_stream_that_fails_after_text_is_recorded(monkeypatch, end):
    """/v1/chat/completions on a Claude backend, max_tokens 64000, not streamed: message_start's usage and the text
    that came are what the provider bills, whether the stream stops or ends with an error event."""
    die = httpx.ReadError("connection reset") if end == "cut off" else None
    a = Upstream(lambda req: stream_response(CLAUDE_START, *([] if die else [CLAUDE_OVERLOADED]), die=die))
    b = Upstream(lambda req: stream_response(*OPENAI_WHOLE))
    gw = http_gateway(monkeypatch, a, b, primary_format="anthropic")
    r = await post(gw, {**CHAT, "max_tokens": 64000})
    assert r.status_code == 200 and r.headers["x-meritorder-backend"] == "up-b"
    lost = (await rows_of(gw))["up-a"]
    assert lost["status"] == (502 if end == "cut off" else 529)
    assert lost["input_tokens"] == 50 and lost["actual_cost"] > 0  # the provider's own count of the prompt
    if end == "cut off":
        assert lost["output_tokens"] >= 150 and lost["tags"]["usage"] == "estimated"


async def test_every_backend_cut_off_after_content_and_each_cost_is_recorded(monkeypatch):
    a = Upstream(lambda req: stream_response(openai_text("word " * 400), die=httpx.ReadError("connection reset")))
    b = Upstream(lambda req: stream_response(openai_text("word " * 100)))  # ends without a finish reason
    gw = http_gateway(monkeypatch, a, b)
    r = await post(gw, CHAT)
    assert r.status_code == 502
    rows = await rows_of(gw)
    assert all(x["status"] == 502 and x["actual_cost"] > 0 and x["tags"]["usage"] == "estimated" for x in rows.values())
    assert rows["up-a"]["baseline_cost"] == 0 and rows["up-b"]["baseline_cost"] > 0  # the request's own row is the last attempt's


async def test_a_failure_before_any_content_is_still_a_row_at_no_cost(monkeypatch):
    a = Upstream(httpx.Response(500, json={"error": {"message": "boom"}}))
    gw = http_gateway(monkeypatch, a, a)
    assert (await post(gw, CHAT)).status_code == 500
    await gw.drain()
    rows = await gw.store.recent(10)
    assert len(rows) == 1 and rows[0]["actual_cost"] == 0 and "usage" not in rows[0]["tags"]


# ------------------------------------------------------------------ E2: an image mid-task on a text-only session model

def image_world(vision=True):
    backends = {n: {"format": "openai", "base_url": f"https://{n}.example/v1"} for n in ("a", "b", "c")}
    sees = ["text", "image"] if vision else ["text"]
    models = {"cheap-text": {"quality": {"coding": 2.2, "general": 2.2}, "inputs": ["text"], "routes": [{"backend": "a", "model": "ct", "price": P(0.02)}]},
              "cheap-vision": {"quality": {"coding": 2.5, "general": 2.5}, "inputs": sees, "routes": [{"backend": "b", "model": "cv", "price": P(0.03)}]},
              "top": {"quality": {"coding": 5, "general": 5}, "inputs": sees, "routes": [{"backend": "c", "model": "t", "price": P(1)}]}}
    return build(models, backends)


IMG_MID = {"messages": [{"role": "user", "content": "rename the helper in util.py"},
                        {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "Read", "input": {"file_path": "shot.png"}}]},
                        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": [
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}]}]}],
           "tools": [{"name": "Read"}]}


def test_an_image_mid_task_moves_the_task_to_a_model_at_its_level_that_reads_images():
    router, cfg = image_world()
    now, team = time.time(), cfg.team("default")
    start = router.decide("auto", team, {"messages": IMG_MID["messages"][:1], "tools": IMG_MID["tools"]}, {}, None, 3000, True, {}, now)
    assert start.floor.level == 2 and start.candidates[0].model.name == "cheap-text"
    s = Session(id="s", model="cheap-text", backend="a", floor=str(start.floor), floor_reason=start.floor.reason, turns=1)
    d = router.decide("auto", team, IMG_MID, {}, s, 4000, False, {}, now)
    assert d.candidates[0].model.name == "cheap-vision", d.reason  # not the best the team has, at 50 times the price
    assert "cheap-text doesn't read image" in d.reason and "re-routed at coding:2" in d.reason and str(d.floor) == "coding:2"


def test_an_image_mid_task_stays_on_the_session_model_when_no_model_reads_images():
    router, cfg = image_world(vision=False)
    s = Session(id="s", model="cheap-text", backend="a", floor="coding:2", turns=1)
    d = router.decide("auto", cfg.team("default"), IMG_MID, {}, s, 4000, False, {}, time.time())
    assert d.candidates[0].model.name == "cheap-text" and "sent anyway" in d.reason


def test_an_image_mid_task_goes_to_the_cheapest_model_meeting_the_level_that_reads_it():
    router, cfg = image_world()
    cfg.model("cheap-vision").inputs = ["text"]
    s = Session(id="s", model="cheap-text", backend="a", floor="coding:2", turns=1)
    d = router.decide("auto", cfg.team("default"), IMG_MID, {}, s, 4000, False, {}, time.time())
    assert d.candidates[0].model.name == "top" and "ruled out cheap-text, cheap-vision (no image input)" in d.reason


# ------------------------------------------------------------------ E3: a data policy during an outage

def policy_world():
    backends = {"zr-a": {"format": "openai", "base_url": "https://a.example/v1", "provider": "alpha", "zero_retention": True},
                "keeps": {"format": "openai", "base_url": "https://b.example/v1", "provider": "beta", "zero_retention": False},
                "zr-c": {"format": "openai", "base_url": "https://c.example/v1", "provider": "gamma", "zero_retention": True}}
    models = {"x": {"quality": {"coding": 4, "general": 4}, "routes": [{"backend": "zr-a", "model": "x", "price": P(0.3)},
                                                                         {"backend": "keeps", "model": "x", "price": P(0.3)}]},
              "y": {"quality": {"coding": 4, "general": 4}, "routes": [{"backend": "zr-c", "model": "y", "price": P(0.5)}]}}
    return build(models, backends)


def test_a_session_whose_compliant_backend_is_down_is_re_routed_under_the_policy():
    """x's zero-retention backend has an open breaker and its other backend keeps data; y meets the policy. As without the
    header (and as with a team's allowed_backends), the task moves to y rather than being refused."""
    router, cfg = policy_world()
    now = time.time()
    router.backends["zr-a"]._open_until = now + 60
    s = Session(id="s", model="x", backend="zr-a", floor="coding:4", turns=3)
    d = router.decide("auto", cfg.team("default"), MID, ZERO, s, 5000, False, {}, now)
    assert d.candidates[0].model.name == "y" and "re-routed" in d.reason
    assert all(c.backend.name == "zr-c" for c in d.candidates)  # never the backend the policy refuses


def test_a_named_model_whose_compliant_backend_is_down_is_a_503_that_names_the_policy():
    router, cfg = policy_world()
    now = time.time()
    router.backends["zr-a"].record_failure(now, None, 401, None, "bad key")
    with pytest.raises(RoutingError) as e:
        router.decide("x", cfg.team("default"), BODY, ZERO, None, 5000, True, {}, now)
    assert e.value.status == 503 and (e.value.headers or {}).get("retry-after")
    assert "zr-a: credentials rejected" in e.value.message and "data policy leaves out" in e.value.message and "keeps:" in e.value.message


def test_a_policy_that_refuses_every_route_is_still_a_403():
    router, cfg = policy_world()
    with pytest.raises(RoutingError) as e:
        router.decide("x", cfg.team("default"), BODY, {"x-meritorder-allowed-providers": "delta"}, None, 5000, True, {}, time.time())
    assert e.value.status == 403 and e.value.message.startswith("data_policy:")


# ------------------------------------------------------------------ E4: a set level stays a minimum when a session outgrows its model

def window_world(choice):
    backends = {n: {"format": "openai", "base_url": f"https://{n}.example/v1"} for n in ("a", "b", "c")}
    models = {"top-small": {"quality": {"coding": 5, "general": 5}, "context_window": 200_000, "routes": [{"backend": "a", "model": "t", "price": P(1)}]},
              "top-big": {"quality": {"coding": 5, "general": 5}, "context_window": 1_000_000, "routes": [{"backend": "b", "model": "tb", "price": P(1.2)}]},
              "mid-big": {"quality": {"coding": 3.8, "general": 3.8}, "context_window": 1_000_000, "routes": [{"backend": "c", "model": "m", "price": P(0.05)}]}}
    return build(models, backends, routing={"model_choice": choice, "min_success_chance": 0.3})


@pytest.mark.parametrize("choice", ["cost_per_success", "expected_cost"])
def test_a_tier_session_that_outgrows_its_model_stays_at_the_tiers_level(choice):
    router, cfg = window_world(choice)
    now, team = time.time(), cfg.team("default")
    first = router.decide("frontier", team, BODY, {}, None, 5000, True, {}, now)
    assert first.floor.level == 5 and all(c.model.q("coding") >= 5 for c in first.candidates)
    # A session saved before the level's being set was kept with it: the tier the request still names says so.
    s = Session(id="s", model="top-small", backend="a", floor=str(first.floor), floor_reason=first.floor.reason, turns=5)
    d = router.decide("frontier", team, MID, {}, s, 400_000, False, {}, now)
    assert "outgrew" in d.reason and d.candidates[0].model.name == "top-big", d.reason
    assert d.floor.explicit  # kept for the task's next turns (Gateway.update_session stores it)


@pytest.mark.parametrize("choice", ["cost_per_success", "expected_cost"])
def test_a_floor_the_client_set_at_the_tasks_start_is_kept_when_the_session_outgrows_its_model(choice):
    router, cfg = window_world(choice)
    now, team = time.time(), cfg.team("default")
    first = router.decide("auto", team, BODY, {"x-route-floor": "coding:5"}, None, 5000, True, {}, now)
    s = Session(id="s", model="top-small", backend="a", floor=str(first.floor), floor_reason=first.floor.reason,
                floor_explicit=first.floor.explicit, turns=5)
    d = router.decide("auto", team, MID, {}, s, 400_000, False, {}, now)  # the header isn't sent again
    assert d.candidates[0].model.name == "top-big", d.reason
    s.floor_explicit = False  # a level the rules gave: models in reach below it may take the task, as at its start
    assert router.decide("auto", team, MID, {}, s, 400_000, False, {}, now).candidates[0].model.name == "mid-big"


async def test_the_session_remembers_that_its_level_was_set(client, gateway):
    r = await client.post("/v1/chat/completions", headers={**auth(), "x-session-id": "set", "x-route-floor": "coding:5"},
                          json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200
    r = await client.post("/v1/chat/completions", headers={**auth(), "x-session-id": "rules"},
                          json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200
    await gateway.drain()
    saved = {s.id: s async for s in _sessions(gateway, "set", "rules")}
    assert saved["set"].floor == "coding:5" and saved["set"].floor_explicit and not saved["rules"].floor_explicit


async def _sessions(gateway, *ids):
    from meritorder.sessions import session_key

    for sid in ids:
        yield Session.from_dict(await gateway.state.get_session(session_key("alice", sid)), sid)


# ------------------------------------------------------------------ E5: evals and answers that aren't the model's

@pytest.mark.parametrize("status", [401, 403, 404])
async def test_a_backends_rejected_key_or_missing_model_is_skipped_not_graded(status):
    async def handler(request):
        return httpx.Response(status, json={"error": {"message": "up-a: invalid x-api-key"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results = []
        for i in range(6):
            r = TaskResult(model="m", task_id=f"c5-{i}", task="coding", level=5, passed=False)
            assert await _Turn(client, "http://gw", "k", r, "tag", "s", backend="up-a").send({"model": "m", "messages": []}) is None
            results.append(r)
    assert all(r.skipped for r in results) and "m" not in score(results)  # nothing graded: no score from an outage
    assert not key_rejected(results)  # a backend's 401 isn't the run's key
    # Results stored before this (failed, not skipped) are left out when a run's scores are worked out again.
    old = jobs.results_from([{"model": "m", "task_id": "t", "task": "coding", "level": 5, "passed": False, "error": f"HTTP {status}: no"}])
    assert old[0].skipped


async def test_a_run_stops_starting_tasks_once_the_gateway_rejects_its_key():
    suite = {"name": "mini", "tasks": [{"id": f"t{i}", "task": "general", "level": 1, "prompt": "hi", "checks": [{"contains": "hi"}]}
                                       for i in range(6)]}
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) <= 2:
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}]})
        return httpx.Response(401, json={"error": {"message": "API key has expired; run 'meritorder login' for a new one"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        res = await run_suite("http://gw", "k", ["m"], suite, concurrency=1, client=c)
    assert len(calls) == 3 and len(res) == 3  # the other three never started
    assert [r.passed for r in res] == [True, True, False] and res[2].skipped and res[2].error.startswith(KEY_REJECTED)
    assert key_rejected(res)


async def test_the_gateways_own_401_is_recognized_as_the_run_keys(client):
    """The runner tells the gateway's 401 for its key from a backend's by auth.py's wording: this holds them together."""
    async with httpx.AsyncClient(transport=client._transport, base_url="http://test") as c:
        r = TaskResult(model="small", task_id="t", task="general", level=1, passed=False)
        assert await _Turn(c, "http://test", "mo-not-a-key", r, "tag", "s").send({"model": "small", "messages": []}) is None
    assert r.skipped and r.error.startswith(KEY_REJECTED), r.error


async def test_a_run_whose_key_was_rejected_says_so():
    store = MemoryStore()
    run = await store.create_eval_run({"id": "ev_1", "created_by": "alice", "team": "default", "status": "running", "executor": "worker",
                                       "request": {"suite": "starter", "models": ["m"], "max_cost_usd": 5}})

    async def handler(request):
        return httpx.Response(401, json={"error": {"message": "API key has expired; run 'meritorder login' for a new one"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        row = await jobs.execute(store, run, "http://gw", "k", concurrency=1, client=c)
    assert row["status"] == "done" and not row["scores"] and "rejected the run's key" in row["error"]
    assert "task runs didn't start" in row["error"]


# ------------------------------------------------------------------ E6: a quality feed that loses a table

def feed_config():
    raw = {"backends": {"a": {"format": "openai", "base_url": "https://a.example/v1"}},
           "models": {"strong": {"quality": {"coding": 5, "general": 5}, "routes": [{"backend": "a", "model": "strong-1", "price": {"input": 5, "output": 25}}]},
                      "cheap": {"quality": {"coding": 2, "general": 2}, "routes": [{"backend": "a", "model": "cheap-1", "price": {"input": 0.1, "output": 0.5}}]}},
           "quality": {"source": "epoch", "scale": "best"}}
    cfg = build_config(raw, prices_data={}, quiet=True)
    cfg.quality.evidence = {"coding": ["FrontierSWE"], "general": ["FrontierSWE"]}
    return cfg


GOOD_FEED = {"eci": {"strong-1": 160.0, "cheap-1": 140.0}, "difficulty": {"FrontierSWE": (155.0, 0.1)}, "results": {}}
# The next day's zip has no usable eci_scores.csv (renamed, or its column is): parse_epoch returns no index, and no error.
NO_INDEX = {"eci": {}, "difficulty": {"FrontierSWE": (155.0, 0.1)}, "results": {"FrontierSWE": {"strong-1": [("", 0.7)]}}}


def feeds(*data):
    left = list(data)
    return lambda c, *a: quality_data.refresh_quality(c, epoch=left.pop(0))


async def test_a_feed_without_its_index_keeps_the_last_scores_and_warns():
    cfg, store, state = feed_config(), MemoryStore(), MemoryState()
    await store.set_setting("prices", {"prices": {}})
    fetch = feeds(GOOD_FEED, NO_INDEX, NO_INDEX)
    first = await quality_data.refresh_quality_once(cfg, store, state, fetch=fetch)
    before = (await store.get_setting("prices"))["quality"]
    assert first["scored"] == 2 and before["scores"]["cheap"]
    second = await quality_data.refresh_quality_once(cfg, store, state, fetch=fetch)
    q = (await store.get_setting("prices"))["quality"]
    assert q["scores"]["cheap"] == before["scores"]["cheap"] and q["measures"]["cheap"] == before["measures"]["cheap"]
    assert "cheap" not in q["missing"] and q["status"]["held"] == ["cheap coding", "cheap general"]
    assert second["ok"] and second["scored"] == 2 and not any(c.startswith("cheap") for c in second["changed"])
    alerts = [a for a in await state.recent_alerts() if a["title"] == "Quality scores held"]
    assert len(alerts) == 1 and alerts[0]["level"] == "warning" and "cheap coding" in alerts[0]["text"]
    await quality_data.refresh_quality_once(cfg, store, state, fetch=fetch)  # and the next day: still held, one alert
    assert (await store.get_setting("prices"))["quality"]["scores"]["cheap"] == before["scores"]["cheap"]
    assert len([a for a in await state.recent_alerts() if a["title"] == "Quality scores held"]) == 1


async def test_a_model_taken_out_of_the_configuration_is_not_held():
    cfg, store, state = feed_config(), MemoryStore(), MemoryState()
    await store.set_setting("prices", {"prices": {}})
    await quality_data.refresh_quality_once(cfg, store, state, fetch=feeds(GOOD_FEED))
    cfg.models = [m for m in cfg.models if m.name != "cheap"]
    await quality_data.refresh_quality_once(cfg, store, state, fetch=feeds(GOOD_FEED))
    q = (await store.get_setting("prices"))["quality"]
    assert "cheap" not in q["scores"] and "held" not in q["status"]


# ------------------------------------------------------------------ E7: alias patterns and sibling models

SIBLINGS = ("-lite", "-mini", "-fast", "-nano")


def shipped_aliases():
    for path in sorted(CONFIG_DIR.glob("*.yaml")):
        for name, m in ((yaml.safe_load(path.read_text()) or {}).get("models") or {}).items():
            for alias in (m or {}).get("aliases") or []:
                yield path.name, name, alias


def test_no_shipped_alias_pattern_takes_a_sibling_model_for_the_flagship():
    """A pattern for a model's other versions ends in a separator and a digit: `name*` would serve name-mini, name-lite,
    name-fast and name-nano as the flagship, at its price."""
    bad = []
    for file, name, alias in shipped_aliases():
        if not re.search(r"[*?\[]", alias):
            continue
        stem = re.split(r"[*?\[]", alias)[0].rstrip("-.:")
        bad += [f"{file}: {name}: {alias} matches {stem}{s}" for s in SIBLINGS if fnmatch.fnmatchcase(stem + s, alias)]
    assert not bad, bad


def test_siblings_are_not_served_as_the_flagship_and_versions_still_are():
    cfg = load_config(str(CONFIG_DIR / "meritorder.yaml"))
    for asked, flagship in [("grok-4-fast", "grok"), ("x-ai/grok-4.1-fast", "grok"), ("gemini-3.8-flash-lite", "gemini-flash"),
                            ("gpt-6-astra-mini", "gpt-astra"), ("gpt-6.1-sol-nano", "gpt-sol"), ("claude-haiku-lite", "claude-haiku"),
                            ("deepseek/deepseek-v4-pro-mini", "deepseek-v4-pro"), ("mistralai/devstral-small", "devstral-2")]:
        got = cfg.model(asked)
        assert got is None or got.name != flagship, f"{asked} -> {got.name}"
    for asked, model in [("gpt-6-astra", "gpt-astra"), ("gpt-6-astra-2026-11-01", "gpt-astra"), ("openai/gpt-6.1-sol", "gpt-sol"),
                         ("gpt-5.6-terra", "gpt-terra"), ("claude-opus-5-5", "claude-opus"), ("anthropic/claude-sonnet-5.5", "claude-sonnet"),
                         ("claude-haiku-4-5-20251001", "claude-haiku"), ("x-ai/grok-4.7", "grok"), ("grok-4", "grok"),
                         ("google/gemini-3.8-flash", "gemini-flash"), ("gemini-3.8-flash-preview-11-20", "gemini-flash"),
                         ("gemini-3.5-flash-lite", "gemini-flash-lite"), ("gemini-4-carbon", "gemini-carbon"),
                         ("mistralai/mistral-large-4-0", "mistral-large-4"), ("google/gemma-4-31b-it:free", "gemma-4-31b"),
                         ("nvidia/nemotron-3-ultra-550b-a55b:free", "nemotron-3-ultra"), ("qwen/qwen3-coder-30b-a3b-instruct", "qwen3-coder-30b"),
                         ("moonshotai/kimi-k3.1-pro", "kimi-k3.1"), ("deepseek/deepseek-v4.1-flash-1017", "deepseek-v4.1-flash-1017")]:
        got = cfg.model(asked)
        assert got is not None and got.name == model, f"{asked} -> {got and got.name}"
    # Every route's own id (and its dated versions) still names its model, in every shipped file.
    for m in cfg.models:
        for r in m.routes:
            if r.backend == "openrouter" and m.kind == "chat":
                assert cfg.model(r.model) is m, f"{r.model} -> {cfg.model(r.model) and cfg.model(r.model).name}, not {m.name}"


# ------------------------------------------------------------------ a bad X-Route-Floor, a pinned backend auto can't use

@pytest.mark.parametrize("sent", ["bogus", "coding:9", "codng:4", "coding", "4"])
async def test_an_invalid_route_floor_is_refused_by_name(client, sent):
    r = await client.post("/v1/chat/completions", headers={**auth(), "x-route-floor": sent},
                          json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 400 and "X-Route-Floor" in r.json()["error"]["message"] and sent in r.json()["error"]["message"]


async def test_a_valid_route_floor_is_used(client):
    r = await client.post("/v1/chat/completions", headers={**auth(), "x-route-floor": " General:5 ".lower()},
                          json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "big"


async def test_a_backend_pinned_for_auto_that_serves_none_of_its_models_is_a_400(client):
    r = await client.post("/v1/messages", headers={**auth(ADMIN_KEY), "x-meritorder-backend": "mock-openai", "x-route-floor": "coding:5"},
                          json={"model": "auto", "max_tokens": 20, "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 400, r.text
    assert "mock-openai" in r.json()["error"]["message"] and "X-MeritOrder-Backend" in r.json()["error"]["message"]


# ------------------------------------------------------------------ agent tools: a forced tool named as a plain string

def test_a_tool_choice_naming_its_function_as_a_string_does_not_stop_the_policy():
    tool = lambda n: {"type": "function", "function": {"name": n, "description": n, "parameters": {"type": "object"}}}  # noqa: E731
    body = {"model": "big", "tools": [tool("Bash"), tool("WebFetch")], "tool_choice": {"type": "function", "function": "WebFetch"},
            "messages": [{"role": "user", "content": "hi"}]}
    policy = agenttools.Policy(AgentToolsConfig(mode="enforce", tools=["*", "!WebFetch"]), None)
    out, found = agenttools.apply(body, "openai", policy, True)
    assert [t["function"]["name"] for t in out["tools"]] == ["Bash"] and out["tool_choice"] == "auto"
    kept = {**body, "tool_choice": {"type": "function", "function": "Bash"}}
    assert agenttools.apply(kept, "openai", policy, True)[0]["tool_choice"] == kept["tool_choice"]
