"""The sign-in helper (signin.py, decision 123) against a live gateway: the browser sign-in, tokens that renew themselves,
several sessions at once, and what the sign-in may do."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from conftest import ADMIN_KEY, auth
from test_cli import LiveGateway, isolated  # noqa: F401 (isolated: no real home, no saved credentials)

from meritorder import accounts, cli, harness, signin
from meritorder.auth import CSRF_HEADER

CONSOLE = {CSRF_HEADER: "1"}


@pytest.fixture(autouse=True)
def own_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "SCRYPT_N", 2**10)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


@pytest.fixture
def live(cfg):
    with LiveGateway(cfg) as g:
        g.gw.store.kind = "postgres"  # accounts need a durable store; this one stands in for it
        yield g


class Browser:
    """Stands in for the person's browser: signed in to the console, answers the approval page, goes back to the helper."""

    def __init__(self, live, monkeypatch, allow=True, role="user"):
        self.live, self.allow, self.opened, self.seen = live, allow, [], None
        self.c = httpx.Client(base_url=live.url, headers=CONSOLE)
        link = self.c.post("/v1/admin/invites", json={"email": "pat@example.com", "team": "default", "role": role}, headers=auth(ADMIN_KEY)).json()
        assert self.c.post("/auth/invite/accept", json={"token": link["token"], "password": "correct horse battery staple"}).status_code == 200
        monkeypatch.setattr(signin, "_open_browser", self.open)

    def open(self, url: str) -> bool:
        self.opened.append(url)
        threading.Thread(target=self.answer, args=(url,), daemon=True).start()
        return True

    def answer(self, url: str) -> None:
        rid = self.c.get(url).headers["location"].split("#agent-sign-in=")[1]
        self.seen = self.c.post("/auth/oauth/request", json={"id": rid}).json()
        back = self.c.post("/auth/oauth/decide", json={"id": rid, "allow": self.allow}).json()["redirect"]
        u = urlsplit(back)
        assert httpx.get(f"http://{u.netloc}/callback?code=forged&state=wrong").status_code == 404  # another page on this computer
        httpx.get(back)


def chat(live, token: str, path="/v1/chat/completions"):
    return httpx.post(live.url + path, json={"model": "small", "messages": [{"role": "user", "content": "hi"}]}, headers=auth(token))


def test_first_token_signs_in_then_is_kept(live, monkeypatch, capsys):
    b = Browser(live, monkeypatch)
    assert signin.main(["token", "--gateway", live.url]) == 0
    out = capsys.readouterr()
    token = out.out.strip()
    assert out.out == token + "\n" and token.startswith("mo-app-") and out.err == ""  # nothing else: a coding tool reads this
    assert b.seen["client"] == "Merit Order sign-in" and b.seen["scope"] == "models" and b.seen["returns_to"].startswith("127.0.0.1:")
    assert chat(live, token).status_code == 200
    assert httpx.get(live.url + "/v1/models", headers={"x-api-key": token}).status_code == 200
    assert signin.main(["token", "--gateway", live.url + "/"]) == 0 and capsys.readouterr().out.strip() == token
    assert len(b.opened) == 1
    path = signin.store_path()
    assert oct(path.stat().st_mode)[-3:] == "600" and oct(path.parent.stat().st_mode)[-3:] == "700"
    agents = b.c.get("/v1/me/agents").json()["agents"]
    assert [(a["client"], a["scope"]) for a in agents] == [("Merit Order sign-in", "models")]


def test_an_admins_laptop_holds_no_admin_rights(live, monkeypatch):
    b = Browser(live, monkeypatch, role="admin")
    assert b.c.get("/v1/admin/users").status_code == 200  # an admin in the console
    token = signin.token(live.url)
    assert chat(live, token).status_code == 200
    assert httpx.get(live.url + "/v1/admin/users", headers=auth(token)).status_code == 403


def test_renewing_leaves_other_sessions_working(live, monkeypatch):
    b = Browser(live, monkeypatch)
    first = signin.token(live.url)
    entry = signin.load(live.url)
    signin.save(live.url, {**entry, "expires_at": time.time() + 60})  # nearly over
    got: list[str] = []
    threads = [threading.Thread(target=lambda: got.append(signin.token(live.url))) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(got) == 6 and len(set(got)) == 1 and got[0] != first and len(b.opened) == 1  # one renewal, no browser
    assert chat(live, got[0]).status_code == 200
    live.gw.authn._grants.clear()  # another gateway, with nothing cached
    assert chat(live, first).status_code == 200  # what another session still holds works until it would have expired
    for g in live.gw.store.grants.values():
        g["prev_access_expires_at"] = g["created_at"]
    live.gw.authn._grants.clear()
    assert chat(live, first).status_code == 401 and chat(live, got[0]).status_code == 200


def test_signing_out_and_disabling_end_it(live, monkeypatch, capsys):
    b = Browser(live, monkeypatch)
    token = signin.token(live.url)
    assert signin.main(["status", "--gateway", live.url]) == 0
    assert signin.main(["logout", "--gateway", live.url]) == 0 and signin.load(live.url) is None
    assert chat(live, token).status_code == 401
    assert signin.main(["token", "--gateway", live.url, "--no-browser"]) == 1
    out = capsys.readouterr()
    assert out.out == "" and "not signed in" in out.err
    token = signin.token(live.url)
    r = httpx.patch(live.url + "/v1/admin/users/pat@example.com", json={"disabled": True}, headers=auth(ADMIN_KEY))
    assert r.status_code == 200, r.text
    live.gw.authn._grants.clear()
    assert chat(live, token).status_code == 401
    signin.save(live.url, {**signin.load(live.url), "expires_at": 0})
    with pytest.raises(signin.SignInError):
        signin.token(live.url, browser=False)
    httpx.patch(live.url + "/v1/admin/users/pat@example.com", json={"disabled": False}, headers=auth(ADMIN_KEY))
    live.gw.authn._grants.clear()
    assert chat(live, token).status_code == 401 and len(b.opened) == 2  # ended for good


def test_denied_and_nobody_there(live, monkeypatch):
    Browser(live, monkeypatch, allow=False)
    with pytest.raises(signin.SignInError, match="denied"):
        signin.token(live.url)
    assert signin.load(live.url) is None
    monkeypatch.setattr(signin, "_open_browser", lambda url: pytest.fail("another tab"))
    with pytest.raises(signin.SignInError, match="didn't finish"):  # a coding tool asks again at once
        signin.token(live.url)
    signin.store_path().with_suffix(".failed").unlink()
    monkeypatch.setattr(signin, "_open_browser", lambda url: True)
    with pytest.raises(signin.SignInError, match="in time"):
        signin.sign_in(live.url, wait=0.3)
    monkeypatch.setattr(signin, "_open_browser", lambda url: False)
    with pytest.raises(signin.SignInError, match="no browser"):
        signin.token(live.url)


def test_a_gateway_that_doesnt_answer(live, monkeypatch):
    Browser(live, monkeypatch)
    token = signin.token(live.url)

    def down(*a):
        raise signin.SignInError("couldn't reach it")

    monkeypatch.setattr(signin, "_post", down)
    signin.save(live.url, {**signin.load(live.url), "expires_at": time.time() + 300})
    assert signin.token(live.url) == token  # still good for five minutes
    signin.save(live.url, {**signin.load(live.url), "expires_at": time.time() + 5})
    with pytest.raises(signin.SignInError, match="couldn't reach"):
        signin.token(live.url)
    assert signin.load(live.url)  # kept: the sign-in itself hasn't ended


def test_only_https_and_only_its_own_gateway():
    for bad in ("http://llm.example.com", "llm.example.com", "ftp://x", "https://user@llm.example.com"):
        with pytest.raises(signin.SignInError):
            signin.clean_gateway(bad)
    assert signin.clean_gateway("https://llm.example.com/") == "https://llm.example.com"
    signin.save("https://a.example", {"access_token": "t", "refresh_token": "r", "client_id": "c", "expires_at": time.time() + 3600})
    assert signin.token("https://a.example") == "t" and signin.load("https://b.example") is None


def test_an_mcp_sign_in_still_cant_call_models(live, monkeypatch):
    """The scope is fixed when the tool registers, and shown to the person; asking for more at the token endpoint changes nothing."""
    Browser(live, monkeypatch)
    r = httpx.post(live.url + "/oauth/register", json={"redirect_uris": ["http://127.0.0.1/cb"], "scope": "mcp models"}).json()
    assert r["scope"] == "mcp"
    monkeypatch.setattr(signin, "_post", lambda url, data, kind, post=signin._post: post(url, data.replace(b'"models"', b'"mcp"'), kind))
    with pytest.raises(signin.SignInError, match="too old"):
        signin.token(live.url)


def test_it_runs_alone_as_one_file(live, monkeypatch, tmp_path):
    """Copied to a laptop without the package: only Python's standard library."""
    Browser(live, monkeypatch)
    token = signin.token(live.url)
    alone = tmp_path / "laptop" / "meritorder-signin"
    alone.parent.mkdir()
    alone.write_text(Path(signin.__file__).read_text())
    r = subprocess.run([sys.executable, "-I", "-S", str(alone), "token", "--gateway", live.url], capture_output=True, text=True,
                       env={"XDG_CONFIG_HOME": os.environ["XDG_CONFIG_HOME"], "PATH": os.environ["PATH"]}, timeout=30)
    assert (r.returncode, r.stdout, r.stderr) == (0, token + "\n", "")


def test_opening_a_browser_cant_write_to_stdout(monkeypatch):
    code = ("import os, webbrowser\nfrom meritorder import signin\n"
            "webbrowser.open = lambda url: os.system('echo noise') == 0\n"
            "assert signin._open_browser('http://x')\nprint('token')\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert r.stdout == "token\n", r


def test_login_and_setup_use_the_helper(live, monkeypatch, tmp_path, capsys):
    Browser(live, monkeypatch)
    cli._browser_login(live.url, cli.argparse.Namespace())
    saved = json.loads(harness.CREDENTIALS.read_text())
    assert saved == {"gateway": live.url, "sign_in": "browser"} and not harness.KEY_FILE.exists()
    cli.main(["setup", "claude-code"])
    settings = json.loads((tmp_path / "home" / ".claude" / "settings.json").read_text())
    assert settings["apiKeyHelper"].replace("'", "").endswith(f"meritorder-signin token --gateway {live.url}")
    assert not harness.KEY_FILE.exists() and "runs meritorder-signin" in capsys.readouterr().out
    capsys.readouterr()
    cli.main(["token"])
    assert capsys.readouterr().out.startswith("mo-app-")
    cli.main(["setup", "claude-code", "--managed", "--helper", "/usr/local/bin/meritorder-signin token --gateway https://llm.example.com"])
    managed = json.loads(capsys.readouterr().out)
    assert managed["apiKeyHelper"].startswith("/usr/local/bin/") and managed["env"]["ANTHROPIC_BASE_URL"] == live.url and managed["model"] == "auto"
