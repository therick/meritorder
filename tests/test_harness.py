import json

import pytest

from meritorder import harness


def test_write_pi_merges_and_backs_up(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "KEY_FILE", tmp_path / "api_key")
    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "models.json").write_text(json.dumps({"providers": {"ollama": {"baseUrl": "http://localhost:11434/v1"}}}))
    models = [{"id": "auto", "context_window": 1000000}, {"id": "claude-sonnet", "type": "chat"}, {"id": "text-embedding-3-small", "type": "embedding"}]
    path = harness.write_pi("http://gw:8080", models, agent)
    data = json.loads(path.read_text())
    assert "ollama" in data["providers"]  # existing providers kept
    mo = data["providers"]["meritorder"]
    assert mo["baseUrl"] == "http://gw:8080/v1" and mo["api"] == "openai-completions"
    assert mo["apiKey"].startswith("!cat ") and str(tmp_path / "api_key") in mo["apiKey"]
    assert mo["compat"]["sessionAffinityFormat"] == "openrouter"  # pi sends x-session-id
    assert [m["id"] for m in mo["models"]] == ["auto", "claude-sonnet"]
    assert mo["models"][0]["contextWindow"] == 1000000
    assert (agent / "models.json.bak").exists()


def test_write_claude_code(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "KEY_FILE", tmp_path / "api_key")
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"theme": "dark", "env": {"FOO": "1"}}))
    harness.write_claude_code("http://gw:8080/", settings)
    data = json.loads(settings.read_text())
    assert data["theme"] == "dark" and data["env"]["FOO"] == "1"
    assert data["env"]["ANTHROPIC_BASE_URL"] == "http://gw:8080"
    assert data["env"]["CLAUDE_CODE_GATEWAY_HINT_HEADERS"] == "1"  # else no x-claude-code-request-class
    assert data["apiKeyHelper"].startswith("cat ")


def test_setup_codex_keeps_multi_line_values(tmp_path, monkeypatch):
    """A line inside a multi-line string or array is part of a value, whatever it looks like: not a key to replace, and
    not the start of a table."""
    import tomllib

    monkeypatch.setattr(harness, "KEY_FILE", tmp_path / "api_key")
    existing = ('model = "x"\n'
                'notes = """\nmodel_provider = "keepme"\n[model_providers.meritorder]\nmodel = "kept too" # \\""" still inside\n"""\n'
                "literal = '''\nmodel = 1\n[not.a.table]\n'''\n"
                'notify = [\n  "a # not a comment",\n  [1, 2],\n  """\nmodel = "in an array"\n""",\n]\n'
                '"model_context_window" = 5\n'
                "[model_providers.other]\nname = \"o\"\n\n[model_providers.meritorder] # old\nname = \"old\"\nextra = '''\n[profiles.lost]\n'''\n"
                "[profiles.fast]\nmodel = \"y\"\n")
    before = tomllib.loads(existing)
    path = tmp_path / "config.toml"
    path.write_text(existing)
    harness.write_codex("http://gw:8080", path, "auto", 1000)
    after = tomllib.loads(path.read_text())
    assert after["model_provider"] == "meritorder" and after["model"] == "auto" and after["model_context_window"] == 1000
    for key in ("notes", "literal", "notify"):
        assert after[key] == before[key]
    assert "keepme" in after["notes"] and after["notify"][2] == 'model = "in an array"\n'
    assert after["profiles"] == {"fast": {"model": "y"}} and after["model_providers"]["other"] == {"name": "o"}
    assert after["model_providers"]["meritorder"]["name"] == "Merit Order" and "extra" not in after["model_providers"]["meritorder"]
    text = path.read_text()
    assert harness.write_codex("http://gw:8080", path, "auto", 1000).read_text() == text  # and again changes nothing


def test_setup_leaves_a_config_file_it_cannot_read(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "KEY_FILE", tmp_path / "api_key")
    for name, text, write in (("settings.json", "{ // a comment\n}", lambda p: harness.write_claude_code("http://gw", p)),
                              ("settings.json", "[1]", lambda p: harness.write_claude_code("http://gw", p)),
                              ("models.json", "{ broken", lambda p: harness.write_pi("http://gw", [], p.parent)),
                              ("config.toml", 'model = "x\n', lambda p: harness.write_codex("http://gw", p))):
        path = tmp_path / name
        path.write_text(text)
        with pytest.raises(harness.ConfigFileError, match="nothing was changed"):
            write(path)
        assert path.read_text() == text and not list(tmp_path.glob("*.bak"))


async def test_pi_session_header_is_used(client, gateway):
    from conftest import auth

    from meritorder.sessions import session_key

    headers = {**auth(), "x-session-id": "pi-session-123"}
    await client.post("/v1/chat/completions", headers=headers, json={"model": "small", "messages": [{"role": "user", "content": "hi"}]})
    assert await gateway.state.get_session(session_key("alice", "pi-session-123")) is not None
