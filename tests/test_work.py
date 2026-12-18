"""Work types for reports (work.py, decision 78): rules, embeddings, what the agent did, labels and the report."""

import copy
import hashlib
import re

import pytest
import yaml
from conftest import LEAD_KEY, TEST_CONFIG, TEST_KEY, auth, ledger

from meritorder import work
from meritorder.backends.mock import MockBackend
from meritorder.config import ClassificationConfig, TeamClassification, WorkLabelsConfig, WorkType, load_config

TYPES = ClassificationConfig().types


def make_cfg(tmp_path, **team):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["teams"]["default"]["classification"] = team
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


def words_vector(text: str, dims: int = 64) -> list[float]:
    """A bag-of-words embedding: texts sharing words are close, as a real model's would be for these."""
    v = [0.0] * dims
    for w in re.findall(r"[a-z]+", text.lower()):
        v[int(hashlib.sha256(w.encode()).hexdigest(), 16) % dims] += 1.0
    return v


@pytest.fixture
def bag_of_words(monkeypatch):
    from meritorder.backends.base import UpstreamResponse

    calls = []

    async def embed(self, body):
        inputs = body.get("input")
        inputs = [inputs] if isinstance(inputs, str) else list(inputs)
        calls.append(len(inputs))
        return UpstreamResponse(200, body={"object": "list", "model": body.get("model"), "usage": {"prompt_tokens": 10 * len(inputs)},
                                           "data": [{"index": i, "embedding": words_vector(t)} for i, t in enumerate(inputs)]})

    monkeypatch.setattr(MockBackend, "embed", embed)
    return calls


def anthropic(text: str, **kw) -> dict:
    return {"model": "big", "max_tokens": 100, "messages": [{"role": "user", "content": text}], **kw}


# --------------------------------------------------------------- the rules

@pytest.mark.parametrize("text, want", [
    ("write unit tests for the parser", "tests"),
    ("fix the failing tests in tests/test_api.py", "tests"),
    ("review this diff before I merge", "review"),
    ("the app crashes with a KeyError when the config is empty", "bugfix"),
    ("getting a 500 error when I submit", "bugfix"),
    ("refactor the session module into smaller files", "refactor"),
    ("update the README with the new flags", "docs"),
    ("the GitHub Actions deploy job is red", "ops"),
    ("write a SQL query for revenue by region", "data"),
    ("explain how the router picks a model", "explain"),
    ("implement pagination for the users endpoint", "feature"),
    ("draft an email to the customer about the delay", "writing"),
    ("hello there", "other"),
])
def test_rules_wording(text, want):
    assert work.by_rules(TYPES, text, {})[0] == want


def test_rules_subagent_and_command_come_first():
    assert work.by_rules(TYPES, "implement the thing", {"x-claude-code-agent-type": "code-reviewer"}) == ("review", "subagent")
    assert work.by_rules(TYPES, "look around", {"x-claude-code-agent-type": "Explore"}) == ("explain", "subagent")
    assert work.by_rules(TYPES, "<command-name>/review</command-name>\nimplement x", {}) == ("review", "command")
    assert work.by_rules(TYPES, "/init", {}) == ("docs", "command")
    assert work.by_rules(TYPES, "<command-name>/plugin:plan</command-name>", {}) == ("design", "command")


TRICKY = [
    r"\b(?:a|the) bug\b",                  # the needed word isn't at the start
    r"^\s*(?:what|how)\b(?:(?!\bfix\b).){0,50}\?\s*$",  # a lookahead's words aren't needed
    r"\bre(?:view|write)s?\b",            # a literal then a group: "re" is too short, the group's words count
    r"(?:ab)+cd?",                         # a repeat of at least once
    r"x?yz",                               # an optional part
    r"\bstraße\b",                         # non-ASCII in the pattern
    r"\bkelvin\b",                         # "k" also matches the Kelvin sign in case-insensitive matching
    r"(?-i:CamelCase)",                    # case-sensitive inside
    r"\bless\b",                           # and "s" matches the long s, which doesn't lowercase to "s"
]


def test_rules_pre_check_never_changes_the_answer():
    """The substring pre-check only skips regexes that couldn't match: the same answer as running each one."""
    import random

    pieces = ["review", "Review", "a bug", "THE BUG", "what is this?", "how do I fix it?", "rewrites", "abab", "cd",
              "yz", "Straße", "STRASSE", "\u212aelvin", "kelvin", "le\u017f\u017f", "less", "CamelCase", "camelcase", "unit tests",
              "Dockerfile",
              "crash", "error: x", "migrate the", "csv", "blog post", "explain", "\n", " ", "?", "lorem", "ipsum"]
    types = [*TYPES, WorkType(name="tricky", description="d", words=TRICKY)]
    rng = random.Random(7)
    for _ in range(3000):
        text = "".join(rng.choice(pieces) + rng.choice(["", " ", "\n"]) for _ in range(rng.randint(1, 12)))
        plain = next((t.name for t in types if t.words and re.search("|".join(f"(?:{w})" for w in t.words), text, re.I | re.M)),
                     work.OTHER)
        assert work.by_rules(types, text, {})[0] == plain, text


def test_rules_pre_check_words():
    assert work._compiled((r"\b(?:a|the) bug\b",)).needs == (" bug",)
    assert work._compiled((r"\bre(?:view|write)s?\b",)).needs == ("view", "write")
    assert work._compiled((r"x?yz",)).needs == ("yz",)
    assert work._compiled((r"\bfix\b", r"\w+",)).needs is None  # one word with nothing needed: always run
    assert all(work._compiled(tuple(t.words)).needs for t in TYPES if t.words)  # every default type is pre-checked


def test_prompt_text_reads_the_ends_of_a_long_prompt():
    body = anthropic("A" * 5000 + " middle " + "B" * 5000)
    text = work.prompt_text(body, 1000)
    assert text.startswith("A" * 500) and text.endswith("B" * 500) and "middle" not in text


# --------------------------------------------------------------- what the agent did

def test_activity_from_both_formats():
    msgs = [{"role": "user", "content": "go"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "a", "name": "Edit", "input": {"file_path": "tests/test_x.py"}},
                {"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": "uv run pytest -q"}},
                {"type": "tool_use", "id": "c", "name": "WebFetch", "input": {"url": "https://x"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "ok"}]}]
    assert work.activity([], {"messages": msgs}, 1) == ["edit_tests", "ran_tests", "web"]
    oai = [{"role": "user", "content": "go"},
           {"role": "assistant", "tool_calls": [
               {"id": "1", "function": {"name": "shell", "arguments": '{"command": ["bash", "-lc", "kubectl get pods"]}'}},
               {"id": "2", "function": {"name": "apply_patch", "arguments": '{"input": "*** Update File: src/app.py\\n"}'}}]},
           {"role": "tool", "tool_call_id": "1", "content": "ok"}]
    assert work.activity(["ran_git"], {"messages": oai}, 1) == ["edit_code", "ran_git", "ran_ops"]


# --------------------------------------------------------------- vectors and labels

def test_score_blends_in_labels():
    protos = work.Prototypes("m", "k", {"a": [work.unit([1, 0, 0])], "b": [work.unit([0, 1, 0])]})
    vec = work.unit([0.6, 0.4, 0.7])
    assert work.score(vec, protos)[0][0] == "a"
    learned = {"b": ([0.0, 0.5 * 100, 0.8 * 100], 100)}  # many labels say prompts like this are b
    assert work.score(vec, protos, learned)[0][0] == "b"


@pytest.mark.parametrize("text, want", [
    ('{"work": "tests", "level": 2}', ("tests", 2)),
    ('Sure! ```json\n{"work": "Review", "level": 9}\n```', ("review", None)),
    ('{"work": "other"}', ("other", None)),
    ('{"work": "gardening", "level": 2}', None),
    ("no json", None),
])
def test_parse_label(text, want):
    assert work.parse_label(text, {t.name for t in TYPES}) == want


def test_config_checks():
    with pytest.raises(ValueError, match="more than once"):
        ClassificationConfig(types=[WorkType(name="a", description="x"), WorkType(name="a", description="y")])
    with pytest.raises(ValueError, match="'other'"):
        ClassificationConfig(types=[WorkType(name="other", description="x")])
    with pytest.raises(ValueError, match="regular expression"):
        WorkType(name="a", description="x", words=["("])
    with pytest.raises(ValueError, match="monthly spending cap"):
        WorkLabelsConfig(enabled=True)
    assert TeamClassification().mode == "rules"


# --------------------------------------------------------------- through the gateway

async def test_rules_label_the_task_and_every_request_carries_it(client, gateway):
    sid = {"x-session-id": "s1", **auth()}
    first = anthropic("write unit tests for the parser", tools=[{"name": "Edit", "input_schema": {"type": "object"}}])
    r = await client.post("/v1/messages", json=first, headers=sid)
    assert r.status_code == 200
    follow = {**first, "messages": [*first["messages"],
                                    {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "tests/test_parser.py"}}]},
                                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "edited"}]}]}
    assert (await client.post("/v1/messages", json=follow, headers=sid)).status_code == 200
    a, b = [row["tags"] for row in await ledger(gateway)]
    assert a["work"] == b["work"] == "tests" and a["work_by"] == "rules"
    assert a["task"] == b["task"] and re.fullmatch(r"[0-9a-f]{12}", a["task"])
    assert "work_did" not in a and b["work_did"] == "edit_tests"
    # A new prompt is a new task.
    again = {**follow, "messages": [*follow["messages"], {"role": "assistant", "content": "done"},
                                    {"role": "user", "content": "now update the README"}]}
    assert (await client.post("/v1/messages", json=again, headers=sid)).status_code == 200
    c = (await ledger(gateway))[-1]["tags"]
    assert c["work"] == "docs" and c["task"] != a["task"]


async def test_clients_cant_set_work_tags(client, gateway):
    r = await client.post("/v1/messages", json=anthropic("hello there"),
                          headers={**auth(), "x-meritorder-tags": "work=review,task=abc,work_by=me"})
    assert r.status_code == 200
    tags = (await ledger(gateway))[-1]["tags"]
    assert tags["work"] == "other" and tags["task"] != "abc" and tags["work_by"] == "rules"


@pytest.fixture
def off_cfg(tmp_path):
    return make_cfg(tmp_path, mode="off")


async def test_off_records_nothing(off_cfg, tmp_path):
    from conftest import last_row

    from meritorder.app import build_gateway, create_app
    from meritorder.state import MemoryState
    from meritorder.store import MemoryStore
    import httpx

    gw = build_gateway(off_cfg, store=MemoryStore(), state=MemoryState())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw)), base_url="http://test") as c:
        assert (await c.post("/v1/messages", json=anthropic("write unit tests"), headers=auth())).status_code == 200
    assert not set(work.TAGS) & set((await last_row(gw))["tags"])


async def gateway_with(cfg):
    from meritorder.app import build_gateway, create_app
    from meritorder.state import MemoryState
    from meritorder.store import MemoryStore
    import httpx

    gw = build_gateway(cfg, store=MemoryStore(), state=MemoryState())
    return gw, httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(gateway=gw)), base_url="http://test")


async def test_embeddings_label_what_the_rules_cant(tmp_path, bag_of_words):
    cfg = make_cfg(tmp_path, mode="embeddings", embedding_model="embed-small")
    cfg.classification.wait_ms = 2000
    gw, c = await gateway_with(cfg)
    async with c:
        # No rule matches this wording; the examples share its words ("totals are off by one cent").
        body = anthropic("the totals are off by one cent again", tools=[{"name": "Edit", "input_schema": {"type": "object"}}])
        sid = {"x-session-id": "e1", **auth()}
        assert (await c.post("/v1/messages", json=body, headers=sid)).status_code == 200
        follow = {**body, "messages": [*body["messages"], {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "Edit", "input": {}}]},
                                       {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}]}
        assert (await c.post("/v1/messages", json=follow, headers=sid)).status_code == 200
        # A second task: the examples were embedded once.
        assert (await c.post("/v1/messages", json=anthropic("write a pandas script to merge these two files"), headers=auth())).status_code == 200
    rows = [r for r in await ledger(gw) if r["user_id"] == "alice"]
    assert [r["tags"]["work"] for r in rows] == ["bugfix", "bugfix", "data"]
    assert {r["tags"]["work_by"] for r in rows} == {"embed-small"}
    assert bag_of_words[0] == sum(1 + len(t.examples) for t in cfg.classification.types) and bag_of_words[1:] == [1, 1]
    # Its embeddings cost something here: recorded as the classifier's own, not the person's.
    own = [r for r in await ledger(gw) if r["user_id"] == "work-classifier:default"]
    assert own and all(r["client_format"] == "embeddings" and r["tags"]["judged_label"] == "work_embedding" for r in own)
    await gw.drain()


async def test_embeddings_fall_back_to_the_rules(tmp_path, bag_of_words):
    cfg = make_cfg(tmp_path, mode="embeddings", embedding_model="no-such-model")
    gw, c = await gateway_with(cfg)
    async with c:
        assert (await c.post("/v1/messages", json=anthropic("write unit tests for the parser"), headers=auth())).status_code == 200
    row = (await ledger(gw))[-1]
    assert row["tags"]["work"] == "tests" and row["tags"]["work_by"] == "rules"
    # Under min_score the rules' label stays too.
    cfg2 = make_cfg(tmp_path, mode="embeddings", embedding_model="embed-small")
    cfg2.classification.min_score = 0.99
    gw2, c2 = await gateway_with(cfg2)
    async with c2:
        assert (await c2.post("/v1/messages", json=anthropic("xyzzy plugh"), headers=auth())).status_code == 200
    assert (await ledger(gw2))[-1]["tags"]["work_by"] == "rules"
    await gw.drain()
    await gw2.drain()


async def test_labels_measure_agreement_and_teach_the_embeddings(tmp_path, bag_of_words, monkeypatch):
    cfg = make_cfg(tmp_path, mode="embeddings", embedding_model="embed-small",
                   labels={"enabled": True, "sample_rate": 1.0, "max_usd_month": 5, "model": "small"})
    cfg.classification.wait_ms = 2000
    real = MockBackend._reply

    def reply(self, body):
        system = " ".join(str(m.get("content")) for m in body.get("messages") or [] if m.get("role") == "system")
        if "You label requests" in system:
            return '{"work": "tests", "level": 2}', None
        return real(self, body)

    monkeypatch.setattr(MockBackend, "_reply", reply)
    gw, c = await gateway_with(cfg)
    async with c:
        r = await c.post("/v1/messages", json=anthropic("the totals are off by one cent again"), headers=auth())
        assert r.status_code == 200
        await gw.drain()
        await gw.drain()
        labels = await gw.store.work_labels(*window())
        assert len(labels) == 1
        lab = labels[0]
        assert (lab["predicted"], lab["predicted_by"], lab["rules"], lab["label"], lab["label_level"]) == ("bugfix", "embed-small", "other", "tests", 2)
        assert (await gw.store.work_centroids("embed-small"))["tests"][1] == 1
        # The labeling request is the gateway's own: on the ledger, but not labeled itself.
        own = [r for r in await gw.store.recent(100) if r["user_id"] == "work-labels:default"]
        assert len(own) == 1 and own[0]["tags"]["judged_label"] == "work_label" and "work" not in own[0]["tags"]
        rep = (await c.get("/v1/reports/work", headers=auth(LEAD_KEY))).json()
    assert rep["types"][0]["work"] == "bugfix" and rep["types"][0]["tasks"] == 1 and rep["types"][0]["effort"] == {"easy": 1}
    agree = {a["by"]: a for a in rep["labels"]["agreement"]}
    assert agree["rules"]["share"] == 0.0 and agree["embed-small"]["labeled"] == 1
    assert rep["labels"]["confusion"] == [{"predicted": "bugfix", "label": "tests", "tasks": 1}]
    await gw.drain()



MIGRATION = {"name": "migration", "description": "Database schema migrations", "words": [r"\bmigrat"],
             "examples": ["add a column to the orders table with a migration", "write a migration to rename the users table column",
                          "the migration for the invoices table fails", "squash the old schema migrations"]}


def test_team_types_come_first_and_replace_shared_ones():
    team = TeamClassification(types=[MIGRATION, {"name": "tests", "description": "Our own kind of tests", "words": [r"\bspecs?\b"]}])
    merged = team.types_with(TYPES)
    assert [t.name for t in merged][:2] == ["migration", "tests"] and [t.name for t in merged].count("tests") == 1
    assert len(merged) == len(TYPES) + 1
    assert work.by_rules(merged, "write a migration to add the orders column", {})[0] == "migration"
    assert work.by_rules(merged, "update the specs for login", {})[0] == "tests"
    assert work.by_rules(merged, "write unit tests for the parser", {})[0] != "tests"  # this team's tests type has its own wording
    assert TeamClassification().types_with(TYPES) is TYPES
    with pytest.raises(ValueError, match="more than once"):
        TeamClassification(types=[MIGRATION, MIGRATION])


async def test_a_teams_own_types_label_its_tasks_only(tmp_path, bag_of_words, monkeypatch):
    cfg = make_cfg(tmp_path, mode="embeddings", embedding_model="embed-small", types=[MIGRATION],
                   labels={"enabled": True, "sample_rate": 1.0, "max_usd_month": 5, "model": "small"})
    cfg.classification.wait_ms = 2000
    prompts = []
    real = MockBackend._reply

    def reply(self, body):
        system = " ".join(str(m.get("content")) for m in body.get("messages") or [] if m.get("role") == "system")
        if "You label requests" in system:
            prompts.append(system)
            return '{"work": "migration", "level": 3}', None
        return real(self, body)

    monkeypatch.setattr(MockBackend, "_reply", reply)
    gw, c = await gateway_with(cfg)
    async with c:
        assert (await c.post("/v1/messages", json=anthropic("add a column to the invoices table with a migration"), headers=auth())).status_code == 200
        await gw.drain()
        await gw.drain()
        rep = (await c.get("/v1/reports/work", headers=auth(LEAD_KEY))).json()
    row = [r for r in await ledger(gw) if r["user_id"] == "alice"][-1]
    assert row["tags"]["work"] == "migration"
    assert prompts and "migration" in prompts[0]  # the labeling model is offered the team's own types
    assert (await gw.store.work_labels(*window()))[0]["label"] == "migration"
    assert rep["work_types"][0]["name"] == "migration"
    # The examples embedded were the team's set: its own type's, then the shared ones.
    assert bag_of_words[0] == sum(1 + len(t.examples) for t in cfg.team("default").classification.types_with(cfg.classification.types))
    await gw.drain()


async def test_teams_with_different_types_keep_their_examples(tmp_path, bag_of_words):
    """Two teams on one embedding model with different type sets: each set is embedded once, and neither pushes the
    other's out (the cache drops only sets no team uses)."""
    raw = copy.deepcopy(TEST_CONFIG)
    raw["teams"]["default"]["classification"] = {"mode": "embeddings", "embedding_model": "embed-small", "types": [MIGRATION]}
    raw["teams"]["ops"] = {"classification": {"mode": "embeddings", "embedding_model": "embed-small"}}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    cfg = load_config(path)
    gw, c = await gateway_with(cfg)
    async with c:
        wc = gw.work
        for _ in range(3):
            for team in ("default", "ops"):
                assert await wc.prototypes(cfg.team(team), "embed-small") is not None
    assert len(bag_of_words) == 2 and len(wc.protos) == 2
    await gw.drain()

def window():
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    return now - timedelta(days=1), now + timedelta(days=1)


async def test_work_report(client, gateway):
    for text in ("write unit tests for the parser", "write unit tests for the lexer", "review this diff"):
        assert (await client.post("/v1/messages", json=anthropic(text, model="auto"), headers=auth())).status_code == 200
    await gateway.drain()
    assert (await client.get("/v1/reports/work", headers=auth(TEST_KEY))).status_code == 403
    rep = (await client.get("/v1/reports/work", headers=auth(LEAD_KEY))).json()
    by = {t["work"]: t for t in rep["types"]}
    assert by["tests"]["tasks"] == 2 and by["tests"]["requests"] == 2 and by["review"]["tasks"] == 1
    assert by["tests"]["by"] == {"rules": 2} and sum(by["tests"]["levels"].values()) == 2
    assert rep["effort"] == {"medium_requests": 5, "hard_requests": 25} and rep["modes"] == {"rules": 1}
    assert [t["name"] for t in rep["work_types"]][:2] == ["review", "tests"]


async def test_centroids_accumulate(store):
    await store.add_work_centroid("m", "tests", [1.0, 2.0])
    await store.add_work_centroid("m", "tests", [0.5, 0.5])
    await store.add_work_centroid("m", "docs", [1.0, 0.0])
    got = await store.work_centroids("m")
    assert got["tests"] == ([1.5, 2.5], 2) and got["docs"] == ([1.0, 0.0], 1)
    await store.add_work_centroid("m", "tests", [1.0, 1.0, 1.0])  # the model's vectors changed: start again
    assert (await store.work_centroids("m"))["tests"] == ([1.0, 1.0, 1.0], 1)
    assert await store.work_centroids("other") == {}
    assert await store.clear_work_centroids("m") == 2 and await store.work_centroids("m") == {}
