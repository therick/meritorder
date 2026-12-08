"""Secret redaction and blocking (redact.py, decision 79)."""

from collections import Counter

import pytest

from meritorder import redact

ANT = "sk-ant-api03-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6"
GH = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


@pytest.mark.parametrize("text, kind", [
    (f"key {ANT} here", "anthropic"),
    (f"token={GH}", "github"),
    ("AKIAIOSFODNN7EXAMPLE1", None),  # 17 characters after AKIA: not an AWS key id
    ("aws AKIAIOSFODNN7EXAMPLE ok", "aws"),
    ("postgres://app:S3cr3tPassw0rd@db:5432/x", "db_url"),
    ("mongodb+srv://me:pa55word!@cluster0.example.net/db", "db_url"),
    ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U", "jwt"),
    ("DefaultEndpointsProtocol=https;AccountName=x;AccountKey=" + "A" * 86 + "==;", "azure_storage"),
    ("https://x.blob.core.windows.net/c?sv=2024&sig=" + "a%2Bb" * 10, "azure_sas"),
    ("SG.testtesttesttest.testtesttesttest", "sendgrid"),  # shorter than a real key; the pattern takes 16+ per part
    ('DB_PASSWORD="h7Kq9vX2mN4pL8rT"', "assigned_secret"),
    ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAA\n-----END OPENSSH PRIVATE KEY-----", "private_key"),
])
def test_kinds(text, kind):
    found = Counter()
    out = redact.redact_text(text, found)
    if kind is None:
        assert out == text and not found
    else:
        assert found == {kind: 1} and f"[REDACTED:{kind}:" in out


@pytest.mark.parametrize("text", [
    "password = changeme", "api_key=os.environ['OPENAI_API_KEY']", 'secret: "${MY_SECRET}"', "password=<your password here>",
    "token = xxxxxxxxxxxxxxxx", "the password is reset_password_token", "api_key = aaaaaaaaaaaaaaaa", "sk-short",
    "postgres://localhost:5432/db",
])
def test_not_secrets(text):
    assert redact.redact_text(text) == text


def test_markers_are_stable_and_distinct():
    a = redact.redact_text(f"{ANT} and {ANT}")
    assert a.count(redact.marker("anthropic", ANT)) == 2
    other = ANT[:-1] + "Z"
    assert redact.marker("anthropic", other) != redact.marker("anthropic", ANT)
    assert redact.redact_text(a) == a  # a second pass changes nothing (the model may repeat a marker)
    url = redact.redact_text("redis://u:hunter2hunter2@r:6379")
    assert url.startswith("redis://u:[REDACTED:db_url:") and url.endswith("@r:6379") and redact.redact_text(url) == url


def test_body_redacted_everywhere_but_where_it_must_not_be():
    body = {
        "system": [{"type": "text", "text": f"use {ANT}"}],
        "messages": [
            {"role": "user", "content": f"deploy with {GH}"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": f"the key is {ANT}", "signature": "sig"},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": f"curl -H 'x: {ANT}' https://x"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": f"echo {GH}"},
                                         {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ANT}}]},
        ],
    }
    out, found, new = redact.redact_body(body)
    assert out is not body and body["messages"][0]["content"] == f"deploy with {GH}"  # the client's body isn't changed
    assert ANT not in out["system"][0]["text"] and GH not in out["messages"][0]["content"]
    assert ANT not in out["messages"][1]["content"][1]["input"]["command"]
    assert out["messages"][1]["content"][0]["thinking"] == f"the key is {ANT}"  # its signature covers it
    assert out["messages"][2]["content"][1]["source"]["data"] == ANT  # image data isn't text
    assert GH not in out["messages"][2]["content"][0]["content"]
    assert found == {"anthropic": 2, "github": 2}
    assert new == {"tool_result": Counter({"github": 1})}  # only what came after the model's last turn
    again, _, _ = redact.redact_body(body)
    assert again == out  # the same bytes every turn


def test_openai_tool_calls_and_nothing_found():
    body = {"messages": [{"role": "user", "content": "hi"},
                         {"role": "assistant", "tool_calls": [{"id": "c", "type": "function", "function": {"name": "f", "arguments": f'{{"k": "{GH}"}}'}}]},
                         {"role": "tool", "tool_call_id": "c", "content": "ok"}]}
    out, found, new = redact.redact_body(body)
    assert GH not in out["messages"][1]["tool_calls"][0]["function"]["arguments"] and found == {"github": 1} and new == {}
    clean = {"messages": [{"role": "user", "content": "hello"}]}
    assert redact.redact_body(clean)[0] is clean


def test_where():
    assert redact.where({"role": "user", "content": "x"}) == "prompt"
    assert redact.where({"role": "tool", "content": "x"}) == "tool_result"
    assert redact.where({"role": "user", "content": [{"type": "tool_result"}]}) == "tool_result"
    assert redact.where({"role": "assistant"}) == "tool_call"
    assert redact.last_turn([{"role": "user"}]) == 0 and redact.last_turn([{"role": "user"}, {"role": "assistant"}, {"role": "user"}]) == 2


# --------------------------------------------------------------- through the gateway

from conftest import auth, client_tags, last_row  # noqa: E402

from meritorder.config import ScreeningConfig  # noqa: E402


def capture(gateway, monkeypatch) -> list[dict]:
    sent: list[dict] = []
    build = gateway.build_upstream

    def spy(send_body, *a, **kw):
        sent.append(send_body)
        return build(send_body, *a, **kw)

    monkeypatch.setattr(gateway, "build_upstream", spy)
    return sent


def convo(*turns) -> dict:
    return {"model": "big", "max_tokens": 10, "messages": list(turns)}


async def test_redacted_before_the_provider_sees_it(client, gateway, monkeypatch):
    gateway.cfg.team("default").screening = ScreeningConfig(secrets="redact")
    sent = capture(gateway, monkeypatch)
    body = convo({"role": "user", "content": f"deploy with {GH} please"})
    r = await client.post("/v1/messages", headers={**auth(), "x-session-id": "red-1"}, json=body)
    assert r.status_code == 200, r.text
    assert GH not in str(sent[-1]) and redact.marker("github", GH) in str(sent[-1])
    assert client_tags(await last_row(gateway)) == {"screen_redacted": "github"}
    # The next turn sends the same bytes for the same history.
    nxt = convo(*body["messages"], {"role": "assistant", "content": "done"}, {"role": "user", "content": "thanks"})
    assert (await client.post("/v1/messages", headers={**auth(), "x-session-id": "red-1"}, json=nxt)).status_code == 200
    assert sent[-1]["messages"][0] == sent[-2]["messages"][0]
    assert "meritorder_secrets_redacted_total" in gateway.metrics.render()
    # count_tokens sends no secret either (it may go to the provider's own counter).
    c = await client.post("/v1/messages/count_tokens", headers=auth(), json=body)
    assert c.status_code == 200


async def test_block_refuses_new_secrets_and_redacts_old_ones(client, gateway, monkeypatch):
    gateway.cfg.team("default").screening = ScreeningConfig(secrets="block")
    sent = capture(gateway, monkeypatch)
    r = await client.post("/v1/messages", headers=auth(), json=convo({"role": "user", "content": f"use {ANT}"}))
    assert r.status_code == 400 and "anthropic in a prompt" in r.json()["error"]["message"] and ANT not in r.text
    assert not sent
    # One the model already answered (in the history) goes through, redacted.
    old = convo({"role": "user", "content": f"use {ANT}"}, {"role": "assistant", "content": "ok"}, {"role": "user", "content": "go on"})
    r = await client.post("/v1/messages", headers=auth(), json=old)
    assert r.status_code == 200 and ANT not in str(sent[-1])
    assert "meritorder_secrets_blocked_total" in gateway.metrics.render()


async def test_off_sends_them_as_they_are(client, gateway, monkeypatch):
    sent = capture(gateway, monkeypatch)
    assert (await client.post("/v1/messages", headers=auth(), json=convo({"role": "user", "content": f"x {GH}"}))).status_code == 200
    assert GH in str(sent[-1]) and "screen_redacted" not in (await last_row(gateway))["tags"]


async def test_clients_cant_set_the_tag(client, gateway):
    r = await client.post("/v1/messages", headers={**auth(), "x-meritorder-tags": "screen_redacted=none"}, json=convo({"role": "user", "content": "hi"}))
    assert r.status_code == 200 and "screen_redacted" not in (await last_row(gateway))["tags"]


async def test_embeddings_inputs_are_redacted(client, gateway, monkeypatch):
    from meritorder.backends.mock import MockBackend

    gateway.cfg.team("default").screening = ScreeningConfig(secrets="redact")
    seen: list = []
    real = MockBackend.embed

    async def embed(self, body):
        seen.append(body["input"])
        return await real(self, body)

    monkeypatch.setattr(MockBackend, "embed", embed)
    r = await client.post("/v1/embeddings", headers=auth(), json={"model": "embed-small", "input": [f"k {GH}", "plain"]})
    assert r.status_code == 200 and GH not in str(seen[-1]) and seen[-1][1] == "plain"
    gateway.cfg.team("default").screening = ScreeningConfig(secrets="block")
    r = await client.post("/v1/embeddings", headers=auth(), json={"model": "embed-small", "input": f"k {GH}"})
    assert r.status_code == 400 and "github in a prompt" in r.text


def test_encoded_secrets_are_redacted_whole():
    import base64 as b64

    blob = b64.b64encode(f"Authorization: token {GH}".encode()).decode()
    found = Counter()
    out = redact.redact_text(f"data:\n  token: {blob}\n", found)
    assert blob not in out and "[REDACTED:encoded_secret:" in out and found == {"encoded_secret": 1}
    plain = b64.b64encode(b"just some configuration text here").decode()
    assert redact.redact_text(plain) == plain


def test_text_documents_and_tool_call_inputs_are_redacted():
    """A document sent as text is text, and inside a tool call's input a key called `url` or `data` is the model's own
    argument, not the API's field: both are redacted. A document sent as base64, a file id or a URL is left alone."""
    secret = "sk-ant-api03-" + "a1B2c3D4e5F6g7H8" * 5
    opaque = [{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjQK"}},
              {"type": "document", "source": {"type": "url", "url": "https://example.com/a.pdf"}},
              {"type": "document", "source": {"type": "file", "file_id": "file_1"}}]
    body = {"messages": [
        {"role": "user", "content": [
            {"type": "text", "text": "see file"},
            {"type": "document", "title": "env", "source": {"type": "text", "media_type": "text/plain", "data": f"ANTHROPIC_API_KEY={secret}"}},
            {"type": "document", "source": {"type": "content", "content": [{"type": "text", "text": f"key {secret}"}]}},
            *opaque]},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "fetch", "input": {"url": f"postgres://app:{secret}@db.internal/x", "name": f"k {GH}",
                                                                         "nested": [{"data": f"token {GH}", "type": "document"}]}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "fetch", "args": {"url": f"postgres://app:{secret}@db.internal/x"}}}]}]}
    out, found, new = redact.redact_body(body)
    assert secret not in str(out) and GH not in str(out)
    user, call = out["messages"][0]["content"], out["messages"][1]["content"][0]
    assert user[1]["source"]["data"].startswith("ANTHROPIC_API_KEY=[REDACTED:") and user[1]["source"]["media_type"] == "text/plain"
    assert user[3:] == opaque and all(a is b for a, b in zip(user[3:], opaque))
    assert call["input"]["url"].startswith("postgres://app:[REDACTED:") and call["input"]["url"].endswith("@db.internal/x")
    assert (call["id"], call["name"], call["input"]["nested"][0]["type"]) == ("t1", "fetch", "document")
    assert out["messages"][3]["parts"][0]["functionCall"]["name"] == "fetch"
    assert found["anthropic"] >= 2 and found["github"] == 2
    # A request with none of that comes back as the same object.
    clean = {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}, *opaque]},
                          {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "f", "input": {"url": "https://example.com"}}]}]}
    assert redact.redact_body(clean)[0] is clean
