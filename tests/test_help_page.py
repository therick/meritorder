"""GET /help: the page for the people who use the gateway (decision 129). It's public, so it must name nobody and nothing
private; what it quotes and claims must be what the gateway does; and what an admin types into it must stay text."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from conftest import auth
from meritorder import help_page
from meritorder.config import HelpConfig

SRC = Path(help_page.__file__).parent


def settings(gateway, **kw):
    gateway.cfg.help = HelpConfig(**kw)


async def page(client, **headers) -> str:
    r = await client.get("/help", headers=headers)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    return r.text


async def test_anyone_can_read_it_and_it_names_nothing_private(client, gateway):
    text = await page(client)
    assert "http://test" in text and "meritorder setup claude-code" in text
    for m in gateway.cfg.models:
        assert m.name not in text or m.name in ("small", "big"), m.name
    for b in gateway.cfg.backends:
        assert b.name not in text
    assert not re.search(r"\$\d", text)  # no budget


async def test_the_console_s_protections_cover_it(client):
    for path in ("/help", "/help/help.css", "/help/help.js", "/help/me"):
        r = await client.get(path)
        assert r.status_code == 200, path
        assert "script-src 'self'" in r.headers["content-security-policy"] and r.headers["x-frame-options"] == "DENY"
    text = await page(client)
    assert not re.search(r"<script(?![^>]*src=)|\son\w+=|style=", text)  # nothing the policy would block
    assert not re.search(r'(?:src|href)="https?://(?!docs\.astral\.sh)', text.replace('href="http://test', ""))


async def test_what_an_admin_types_stays_text(client, gateway):
    bad = '<script>alert(1)</script>"\'&'
    settings(gateway, company=bad[:80], contact=bad, note=bad, install=bad)
    text = await page(client)
    assert "<script>alert" not in text and text.count("&lt;script&gt;alert(1)") >= 4


async def test_the_address_is_escaped_and_follows_the_public_url(client, monkeypatch):
    text = await page(client, **{"x-forwarded-host": '"><img src=x>'})
    assert "<img" not in text
    monkeypatch.setenv("MERITORDER_PUBLIC_URL", "https://llm.example.com")
    text = await page(client, host="evil.example")
    assert "https://llm.example.com/help" in text and "evil.example" not in text


@pytest.mark.parametrize("contact,shown", [
    ("ai-help@example.com", '<a href="mailto:ai-help@example.com">'),
    ("https://example.com/help?a=1&b=2", '<a href="https://example.com/help?a=1&amp;b=2">'),
    ("#ai-help on Slack", "Ask #ai-help on Slack"),
    ("javascript:alert(1)", "Ask javascript:alert(1)"),
])
async def test_who_to_ask(client, gateway, contact, shown):
    settings(gateway, contact=contact)
    text = await page(client)
    assert shown in text and 'href="javascript' not in text


async def test_only_the_tools_an_admin_chose(client, gateway):
    settings(gateway, tools=["pi", "claude-code"])
    text = await page(client)
    assert re.findall(r'class="tool" id="([^"]+)"', text) == ["claude-code", "pi"]
    with pytest.raises(ValidationError, match="at least one tool"):
        HelpConfig(tools=[])


async def test_laptops_it_has_set_up_have_nothing_to_install(client, gateway):
    settings(gateway, laptops="managed", tools=["claude-code"])
    text = await page(client)
    assert "uv tool install" not in text and "meritorder login" not in text and "your browser opens" in text


async def test_the_pdf_gives_the_shared_steps_once(client):
    text = await page(client)
    assert text.count("as in steps 1 and 2 for Claude Code") == 2  # Codex and pi
    printed = re.sub(r'<li class="screen-only">.*?</li>', "", text, flags=re.S)
    assert printed.count("meritorder login --gateway") == 1 and printed.count("uv tool install") == 1


async def test_it_can_be_turned_off(client, gateway):
    assert (await client.get("/about")).json()["help"] == "/help"
    settings(gateway, enabled=False)
    for path in ("/help", "/help/help.css", "/help/help.js", "/help/me"):
        assert (await client.get(path)).status_code == 404
    assert (await client.get("/about")).json()["help"] is None


async def test_a_signed_in_person_sees_their_own(client, gateway):
    assert (await client.get("/help/me")).json() == {"signed_in": False}
    r = await client.get("/help/me", headers=auth())
    me = r.json()
    assert r.headers["cache-control"] == "no-store"
    assert me["signed_in"] and me["spent"].startswith("$") and me["models"][0] == "auto"
    listed = [m["id"] for m in (await client.get("/v1/models", headers=auth())).json()["data"] if m.get("type", "chat") == "chat"]
    assert me["models"] == listed


async def test_it_says_when_a_team_keeps_text(client, gateway):
    assert "without keeping their text" in await page(client)
    gateway.cfg.teams[0].response_cache.enabled = True
    text = await page(client)
    assert "without keeping their text" not in text and "Some teams use features that keep text" in text


def test_the_messages_it_explains_are_ones_the_gateway_gives():
    code = "".join(f.read_text() for f in SRC.glob("*.py") if f.name != "help_page.py")
    for said, _, _ in help_page.MESSAGES:
        assert said in code, f"the help page quotes {said!r}, which nothing says any more"


def test_the_commands_it_gives_exist():
    cli = (SRC / "cli.py").read_text()
    assert '"login"' in cli and '"setup"' in cli
    for tool in ("claude-code", "codex", "pi"):
        assert f'"{tool}"' in cli


def test_the_next_month_after_january_31(cfg):
    assert "January 31, 2027" in help_page.render(cfg, "http://test", datetime(2027, 1, 31, tzinfo=UTC))
