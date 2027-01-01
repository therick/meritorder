"""HIPAA routing (docs/guides/speech-and-hipaa.md): only backends the operator states are covered by a BAA, a
team policy no header can loosen, and no copy of the content kept by the gateway or sent anywhere else."""

import asyncio
import copy
from types import SimpleNamespace

import pytest
import yaml
from conftest import TEST_CONFIG, auth, last_row
from pydantic import ValidationError
from test_ocr import doc
from test_transcription import upload

from meritorder import datapolicy
from meritorder.app import build_gateway, create_app
from meritorder.backends.mock import MockBackend
from meritorder.config import ModerationConfig, StoredResponsesConfig, TeamConfig, load_config
from meritorder.proxy import provider_side_tool

CLINIC_KEY = "mo-clinic-key"
CHAT = {"max_tokens": 10, "messages": [{"role": "user", "content": "Patient reports tooth pain, upper left molar."}]}
HIPAA = {"x-meritorder-hipaa": "required"}


@pytest.fixture
def cfg(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"]["mock-anthropic"]["hipaa"] = True  # "big" runs here: covered
    raw["backends"]["mock-baa"] = {"kind": "mock", "format": "openai", "mock_latency_ms": 0, "hipaa": True}
    raw["models"]["embed-safe"] = {"kind": "embedding", "routes": [{"backend": "mock-baa", "model": "e-1", "price": {"input": 0.02, "output": 0}}]}
    # Media models on mock-openai, which isn't stated as HIPAA-eligible.
    raw["models"]["listener"] = {"kind": "transcription", "routes": [{"backend": "mock-openai", "model": "l-1", "price": {"per_second": 0.0001}}]}
    raw["models"]["voice"] = {"kind": "speech", "routes": [{"backend": "mock-openai", "model": "v-1", "price": {"per_second": 0.0002}}]}
    raw["models"]["painter"] = {"kind": "image", "routes": [{"backend": "mock-openai", "model": "p-1", "price": {"per_image": 0.04}}]}
    raw["models"]["ranker"] = {"kind": "rerank", "routes": [{"backend": "mock-openai", "model": "r-1", "price": {"input": 0.02}}]}
    raw["models"]["reader"] = {"kind": "ocr", "routes": [{"backend": "mock-openai", "model": "o-1", "price": {"per_page": 0.004}}]}
    raw["teams"]["clinic"] = {"budget_usd_month": 100, "data_policy": {"hipaa": "required"}}
    raw["auth"]["static_keys"].append({"key": CLINIC_KEY, "user": "dee", "team": "clinic", "role": "user"})
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


def clinic(**extra) -> dict:
    return {**auth(CLINIC_KEY), **extra}


def backend(**kw):
    base = {"name": "b", "kind": "api", "base_url": "https://api.openai.com", "provider": None, "zero_retention": None,
            "trains_on_data": None, "hipaa": None, "flavor": "standard", "api": "chat", "project": None,
            "batch": SimpleNamespace(hipaa=None)}
    return SimpleNamespace(**{**base, **kw})


# --------------------------------------------------------------- the policy itself

def test_eligibility_is_only_what_the_operator_states():
    assert datapolicy.facts(backend())["hipaa"] is None
    assert datapolicy.facts(backend(base_url="https://bedrock-runtime.us-east-1.amazonaws.com"))["hipaa"] is None  # never from the name
    assert datapolicy.facts(backend(kind="self_hosted"))["hipaa"] is None  # own GPUs: zero retention, but not a BAA
    assert datapolicy.facts(backend(kind="self_hosted", hipaa=True))["hipaa"] is True
    assert datapolicy.facts(backend(hipaa=True))["source"] == "config"
    p = datapolicy.from_headers(HIPAA)
    assert "isn't stated as HIPAA-eligible" in p.refuses(backend())
    assert "is stated as not HIPAA-eligible" in p.refuses(backend(hipaa=False))
    assert "HIPAA-eligible" in p.refuses(backend(kind="self_hosted"))
    assert p.refuses(backend(hipaa=True)) is None and datapolicy.allows(backend(hipaa=True), p)
    assert datapolicy.allows(backend(), None) and not datapolicy.allows(backend(), p)
    # Through a batch API, only where the BAA covers that too.
    assert "batch.hipaa" in p.refuses(backend(hipaa=True), batch=True)
    assert p.refuses(backend(hipaa=True, batch=SimpleNamespace(hipaa=True)), batch=True) is None
    assert p.refuses(backend(kind="self_hosted", hipaa=True), batch=True) is None  # GPU batches run on the deployment itself


def test_a_header_tightens_a_teams_policy_and_never_loosens_it():
    team = TeamConfig(name="clinic", data_policy={"hipaa": "required", "allowed_providers": ["bedrock", "azure_openai"]})
    loosen = {"x-meritorder-hipaa": "optional", "x-meritorder-allowed-providers": "bedrock, openai, anthropic"}
    p = datapolicy.policy_for(team, loosen)
    assert p.hipaa and p.providers == frozenset({"bedrock"}) and p.team == "clinic"
    p = datapolicy.policy_for(team, {"x-meritorder-zero-retention": "required"})
    assert p.hipaa and p.zero_retention and p.providers == frozenset({"bedrock", "azure_openai"})
    assert datapolicy.policy_for(TeamConfig(name="x"), {}) is None
    assert datapolicy.policy_for(TeamConfig(name="x"), HIPAA).hipaa
    assert datapolicy.no_content_kept(datapolicy.policy_for(team, {}))
    # Written into the headers for everything downstream; a client's team marker is never kept.
    h = datapolicy.effective_headers(team, {**loosen, datapolicy.TEAM_HEADER: "someone-else", "x-other": "1"})
    assert h == {"x-other": "1", "x-meritorder-allowed-providers": "bedrock", "x-meritorder-hipaa": "required",
                 datapolicy.TEAM_HEADER: "clinic"}
    assert datapolicy.effective_headers(TeamConfig(name="x"), {datapolicy.TEAM_HEADER: "clinic"}) == {}
    assert datapolicy.from_headers(h).refuses(backend(provider="bedrock")).startswith("backend b (bedrock) isn't stated")
    assert "team 'clinic' data_policy" in datapolicy.from_headers(h).refuses(backend(provider="bedrock"))


def test_a_hipaa_team_keeps_nothing_by_configuration():
    for kept in ({"response_cache": {"enabled": True}}, {"stored_responses": {"enabled": True, "retention_days": 30}},
                 {"judged_labels": {"enabled": True, "max_usd_month": 5}}):
        with pytest.raises(ValidationError, match="keeps no copy"):
            TeamConfig(data_policy={"hipaa": "required"}, **kept)
    TeamConfig(data_policy={"hipaa": "optional"}, response_cache={"enabled": True})


def test_provider_errors_are_withheld():
    assert datapolicy.keepable("bad input: 'Patient reports...'", True) == datapolicy.WITHHELD
    assert datapolicy.keepable("bad input", False, backend(hipaa=True)) == datapolicy.WITHHELD
    assert datapolicy.keepable("bad input", False, backend()) == "bad input"
    assert datapolicy.keepable(None, True) is None


def test_provider_side_tools():
    assert provider_side_tool({"tools": [{"name": "f", "input_schema": {}}, {"type": "bash_20250124", "name": "bash"}]}, "anthropic", "") is None
    assert provider_side_tool({"tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]}, "anthropic", "") == "the web_fetch_20250910 tool"
    assert provider_side_tool({"tools": [{"type": "code_execution_20250825"}]}, "anthropic", "")
    assert provider_side_tool({"mcp_servers": [{"url": "https://x"}]}, "anthropic", "") == "'mcp_servers'"
    assert provider_side_tool({"tools": [{"type": "function", "function": {"name": "f"}}]}, "openai", "") is None
    assert provider_side_tool({"web_search_options": {}}, "openai", "")
    assert provider_side_tool({"tools": [{"type": "custom", "name": "x"}, {"type": "namespace"}, {"type": "local_shell"}]}, "openai", "responses") is None
    assert provider_side_tool({"tools": [{"type": "web_search"}]}, "openai", "responses") == "the web_search tool"
    assert provider_side_tool({"tools": [{"type": "mcp", "server_url": "https://x"}]}, "openai", "responses")


def test_hashes_of_content_are_keyed_under_hipaa():
    from meritorder.sessions import Session, prefix_hash, session_id

    body = {"messages": [{"role": "user", "content": "Patient reports tooth pain"}]}
    plain, _ = session_id({}, body, "openai", "dee")
    keyed, _ = session_id({}, body, "openai", "dee", b"k" * 16)
    assert keyed.startswith("fp-") and keyed != plain and session_id({}, body, "openai", "dee", b"k" * 16)[0] == keyed
    assert session_id({}, body, "openai", "dee", b"j" * 16)[0] != keyed  # without the key, a guess can't be checked
    assert prefix_hash(body, 1, b"k" * 16) != prefix_hash(body, 1) and len(prefix_hash(body, 1, b"k" * 16)) == 64
    s = Session(id="s", msg_count=1, prefix_hash=prefix_hash(body, 1, b"k" * 16))
    assert not s.compacted(body, b"k" * 16) and s.compacted(body)


async def test_a_hipaa_requests_session_fingerprint_is_keyed(client, gateway, monkeypatch):
    from meritorder.sessions import session_id

    monkeypatch.delenv("MERITORDER_FEATURE_KEY", raising=False)
    r = await client.post("/v1/chat/completions", headers=clinic(), json={**CHAT, "model": "big"})
    assert r.status_code == 200
    key = await gateway.content_key()
    assert key == await gateway.content_key() and await gateway.store.get_setting("learned_router_key")  # made once, kept
    sid = (await last_row(gateway))["session_id"]
    assert sid == session_id({}, CHAT, "openai", "dee", key)[0] != session_id({}, CHAT, "openai", "dee")[0]
    r = await client.post("/v1/chat/completions", headers=auth(), json={**CHAT, "model": "big"})
    assert (await last_row(gateway))["session_id"] == session_id({}, CHAT, "openai", "alice")[0]  # others: as before


# --------------------------------------------------------------- chat, team enforcement

async def test_a_hipaa_team_reaches_only_covered_backends(client, gateway):
    r = await client.post("/v1/messages", headers=clinic(), json={**CHAT, "model": "small"})
    assert r.status_code == 403 and r.text.count("data_policy") >= 1 and "team 'clinic'" in r.text and "mock-openai" in r.text, r.text
    r = await client.post("/v1/chat/completions", headers=clinic(), json={**CHAT, "model": "auto"})
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "big", r.text  # auto picks among the covered ones
    r = await client.post("/v1/messages", headers=clinic(), json={**CHAT, "model": "big"})
    assert r.status_code == 200
    # Another team: no policy unless its caller asks.
    assert (await client.post("/v1/messages", headers=auth(), json={**CHAT, "model": "small"})).status_code == 200
    r = await client.post("/v1/messages", headers={**auth(), **HIPAA}, json={**CHAT, "model": "small"})
    assert r.status_code == 403 and "x-meritorder-hipaa is required" in r.text


async def test_no_header_loosens_the_teams_policy(client):
    loosen = clinic(**{"x-meritorder-hipaa": "optional", "x-meritorder-allowed-providers": "mock", "x-meritorder-zero-retention": "no",
                       datapolicy.TEAM_HEADER: "default"})
    r = await client.post("/v1/messages", headers=loosen, json={**CHAT, "model": "small"})
    assert r.status_code == 403 and "data_policy" in r.text and "team 'clinic'" in r.text
    # count_tokens follows it too: the prompt isn't sent to an uncovered backend to be counted.
    r = await client.post("/v1/messages/count_tokens", headers=loosen, json={**CHAT, "model": "big"})
    assert r.status_code == 200


async def test_provider_side_tools_are_refused(client):
    r = await client.post("/v1/messages", headers=clinic(), json={**CHAT, "model": "big", "tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]})
    assert r.status_code == 403 and "web_fetch" in r.text and "BAA" in r.text
    r = await client.post("/v1/responses", headers=clinic(), json={"model": "big", "input": "hi", "store": False, "tools": [{"type": "web_search"}]})
    assert r.status_code == 403 and "web_search" in r.text


# --------------------------------------------------------------- nothing kept

async def test_no_response_cache(client, gateway):
    gateway.cfg.team("default").response_cache.enabled = True
    for _ in range(2):
        r = await client.post("/v1/messages", headers={**auth(), **HIPAA, "x-meritorder-cache": "on"}, json={**CHAT, "model": "big"})
        assert r.status_code == 200 and r.headers["x-meritorder-backend"] == "mock-anthropic"
    r = await client.post("/v1/messages", headers={**auth(), "x-meritorder-cache": "on"}, json={**CHAT, "model": "big"})
    assert r.headers["x-meritorder-backend"] == "mock-anthropic"  # stored now, without HIPAA
    await asyncio.sleep(0.05)  # the cache is written beside the reply
    r = await client.post("/v1/messages", headers={**auth(), "x-meritorder-cache": "on"}, json={**CHAT, "model": "big"})
    assert r.headers["x-meritorder-backend"] == "response-cache"
    r = await client.post("/v1/messages", headers={**auth(), **HIPAA, "x-meritorder-cache": "on"}, json={**CHAT, "model": "big"})
    assert r.headers["x-meritorder-backend"] == "mock-anthropic"  # nor read: off under HIPAA


@pytest.fixture
def responses_key(monkeypatch):
    monkeypatch.setenv("MERITORDER_RESPONSES_KEY", "test-responses-key")


@pytest.mark.parametrize("asks, why", [({"store": True}, "store: true"), ({"background": True}, "background"),
                                       ({"previous_response_id": "resp_x"}, "previous_response_id"),
                                       ({"conversation": "conv_x"}, "conversation"),
                                       ({"input": [{"type": "item_reference", "id": "msg_x"}]}, "item_reference")])
async def test_stored_responses_are_refused(client, gateway, responses_key, asks, why):
    gateway.cfg.team("default").stored_responses = StoredResponsesConfig(enabled=True, retention_days=30)
    r = await client.post("/v1/responses", headers={**auth(), **HIPAA}, json={"model": "big", "input": "hi", **asks})
    assert r.status_code == 403 and "data_policy" in r.text and why in r.text, r.text


async def test_a_responses_turn_isnt_stored_by_default(client, gateway, responses_key):
    gateway.cfg.team("default").stored_responses = StoredResponsesConfig(enabled=True, retention_days=30)
    r = await client.post("/v1/responses", headers={**auth(), **HIPAA}, json={"model": "big", "input": "hi"})
    assert r.status_code == 200 and r.json()["store"] is False, r.text
    assert (await client.get(f"/v1/responses/{r.json()['id']}", headers=auth())).status_code == 404
    r = await client.post("/v1/conversations", headers={**auth(), **HIPAA}, json={"items": [{"role": "user", "content": "x"}]})
    assert r.status_code == 403 and "data_policy" in r.text
    assert (await client.post("/v1/conversations", headers=auth(), json={})).status_code == 200


async def test_the_websocket_transport_follows_the_team(gateway, responses_key):
    from test_responses_ws import connect

    ws = await connect(gateway, key=CLINIC_KEY).open()
    events = await ws.turn(model="small", input="tooth pain", store=False)
    assert events[-1]["type"] == "error" and "data_policy" in str(events[-1]), events[-1]
    events = await ws.turn(model="big", input="tooth pain")
    assert events[-1]["type"] == "response.completed" and events[-1]["response"]["store"] is False
    await ws.close()


async def test_a_provider_error_isnt_kept(client, gateway, monkeypatch):
    from meritorder.backends import BackendError

    async def fail(self, body, stream, headers, **kw):
        raise BackendError(400, "invalid request: 'Patient reports tooth pain' is not allowed")

    monkeypatch.setattr(MockBackend, "send", fail)
    r = await client.post("/v1/messages", headers=clinic(), json={**CHAT, "model": "big"})
    assert r.status_code == 400 and "Patient reports" in r.text  # the caller is told what its provider said
    row = await last_row(gateway)
    assert row["error"] == datapolicy.WITHHELD


# --------------------------------------------------------------- side calls

async def test_side_calls_go_only_to_covered_backends(client, gateway, monkeypatch):
    moderated = []
    real = MockBackend.moderate

    async def spy(self, body):
        moderated.append(self.name)
        return await real(self, body)

    monkeypatch.setattr(MockBackend, "moderate", spy)
    team = gateway.cfg.team("clinic")
    team.moderation = ModerationConfig(backend="mock-openai", mode="shadow")
    r = await client.post("/v1/messages", headers=clinic(), json={**CHAT, "model": "big"})
    assert r.status_code == 200 and moderated == [] and (await last_row(gateway))["tags"]["moderation"] == "skipped"
    team.moderation = ModerationConfig(backend="mock-anthropic", mode="shadow")
    r = await client.post("/v1/messages", headers=clinic(), json={**CHAT, "model": "big"})
    assert r.status_code == 200 and moderated == ["mock-anthropic"]  # a covered one is used
    # The classifier's embedding: the team's policy applies though the call carries no header.
    assert await gateway.embed_for(team, "embed-small", ["tooth pain"], "work") is None
    assert await gateway.embed_for(team, "embed-safe", ["tooth pain"], "work") is not None


async def test_no_model_compression_or_label_sample(gateway, monkeypatch):
    sent = []

    class Compressor:
        async def compress(self, team, settings, items):
            sent.append(items)
            return {}, {}

    gateway.compressor = Compressor()
    monkeypatch.setattr("meritorder.proxy.model_candidates", lambda body, fmt, cfg: ([("tool output", True)], None))
    monkeypatch.setattr("meritorder.proxy.compress_tool_results", lambda body, fmt, cfg, compressed, rules, picked: (body, None))
    team = gateway.cfg.team("clinic")
    await gateway.compress({}, "anthropic", team, model=False)
    assert sent == []
    await gateway.compress({}, "anthropic", team)
    assert len(sent) == 1

    from meritorder.config import TeamClassification
    from meritorder.sessions import Session

    team.classification = TeamClassification(labels={"enabled": True, "sample_rate": 1, "max_usd_month": 1})
    body = {"messages": [{"role": "user", "content": "please look at this chart"}]}
    _, pending = gateway.work.start(Session(id="s1"), body, {**HIPAA}, team, True, False)
    assert pending is None or pending.sample is None
    _, pending = gateway.work.start(Session(id="s2"), body, {}, team, True, False)
    assert pending is not None and pending.sample


# --------------------------------------------------------------- every endpoint

async def test_embeddings(client):
    r = await client.post("/v1/embeddings", headers=clinic(), json={"model": "embed-small", "input": "tooth pain"})
    assert r.status_code == 403 and "data_policy" in r.text
    assert (await client.post("/v1/embeddings", headers=clinic(), json={"model": "embed-safe", "input": "tooth pain"})).status_code == 200


MEDIA = [
    ("/v1/audio/transcriptions", {"files": upload(5), "data": {"model": "listener"}}),
    ("/v1/audio/speech", {"json": {"model": "voice", "input": "Take two tablets", "voice": "alloy"}}),
    ("/v1/images/generations", {"json": {"model": "painter", "prompt": "an x-ray"}}),
    ("/v1/rerank", {"json": {"model": "ranker", "query": "molar", "documents": ["a", "b"]}}),
    ("/v1/ocr", {"json": {**doc(), "model": "reader"}}),
]


@pytest.mark.parametrize("path, kw", MEDIA, ids=[p for p, _ in MEDIA])
async def test_media_endpoints(client, gateway, path, kw):
    r = await client.post(path, headers=clinic(), **kw)
    assert r.status_code == 403 and "data_policy" in r.text and "HIPAA" in r.text, r.text
    r = await client.post(path, headers={**auth(), **HIPAA}, **kw)
    assert r.status_code == 403 and "data_policy" in r.text
    gateway.cfg.backend("mock-openai").hipaa = True  # stated covered: the policy no longer stands in the way
    r = await client.post(path, headers=clinic(), **kw)
    assert "data_policy" not in r.text, r.text


async def test_batches_go_only_where_the_batch_api_is_covered(client, gateway, monkeypatch):
    from test_batch_policy import upload as upload_line

    monkeypatch.setenv("MERITORDER_BATCH_KEY", "test-batch-key")
    line = {"custom_id": "a", "method": "POST", "url": "/v1/embeddings", "body": {"model": "embed-small", "input": "tooth pain"}}
    fid = await upload_line(client, line, clinic())
    r = await client.post("/v1/batches", headers=clinic(), json={"input_file_id": fid, "endpoint": "/v1/embeddings", "completion_window": "24h"})
    assert r.status_code == 403 and "data_policy" in r.text and "HIPAA" in r.text, r.text


# --------------------------------------------------------------- what callers and the console see

async def test_routes_and_capabilities_show_hipaa(client, gateway):
    routes = (await client.get("/v1/routes", headers=clinic())).json()
    embed = routes["routes"]["embed"]["candidates"]["any"][0]["routes"][0]
    assert "hipaa" in embed
    assert routes["team_data_policy"] == {"allowed_providers": None, "zero_retention": "optional", "hipaa": "required"}
    assert routes["policy_headers"]["hipaa"] == "x-meritorder-hipaa"
    assert (await client.get("/v1/routes", headers=auth())).json()["team_data_policy"] is None
    caps = (await client.get("/v1/capabilities", headers=auth())).json()["capabilities"]
    assert caps["hipaa"]["eligible_routes"] == {"big": ["mock-anthropic"], "embed-safe": ["mock-baa"]}
    assert caps["data_policy_enforcement"]["hipaa_header"] == "x-meritorder-hipaa"


async def test_console_shows_hipaa(gateway):
    import httpx

    from conftest import ADMIN_KEY

    app = create_app(gateway=gateway)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        backends = (await c.get("/v1/console/backends", headers=auth(ADMIN_KEY))).json()["backends"]
        assert {b["name"]: b["data"]["hipaa"] for b in backends}["mock-anthropic"] is True
        assert {b["name"]: b["data"]["hipaa"] for b in backends}["mock-openai"] is None


def test_build_gateway_with_a_hipaa_team(cfg):
    assert build_gateway(cfg).cfg.team("clinic").data_policy.hipaa == "required"
