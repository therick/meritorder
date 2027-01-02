#!/usr/bin/env python3
"""Sign in to a Merit Order gateway in the browser, and print a token that works now.

One file, Python 3.9 or later, nothing to install: IT can read it, sign it and push it to laptops as it is. Coding tools
run ``token`` whenever they need a credential (Claude Code's ``apiKeyHelper``, Codex's ``auth`` command):

    meritorder-signin token --gateway https://llm.example.com     prints a token; the first time, opens the browser
    meritorder-signin login | status | logout                     the same sign-in, by hand

The person signs in to the gateway's console as always (their organization's sign-in) and approves this computer. It
gets a token for an hour, renewed without them until the sign-in ends (``auth.agent_sign_in_days``, 30 days), they sign
it out, or their account is disabled. OAuth 2.1 with PKCE and a loopback redirect, decision 123. Only the token goes to
stdout. Tokens are kept in ``~/.config/meritorder/sign-in.json``, readable by the person alone.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

RENEW_SECONDS = 600  # a token with less than this left is renewed (Claude Code keeps what it's given for 5 minutes)
WAIT_SECONDS = 180  # for the person, in the browser
PAUSE_SECONDS = 60  # after a sign-in that failed: a coding tool asks again at once, and shouldn't open tab after tab
CLIENT_NAME = "Merit Order sign-in"
LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class SignInError(Exception):
    pass


class Ended(SignInError):
    """The gateway says this sign-in is over: only the person can make a new one."""


def store_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "meritorder" / "sign-in.json"


def clean_gateway(url: str) -> str:
    u = urlsplit(url.strip().rstrip("/"))
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.query or u.fragment:
        raise SignInError(f"'{url}' isn't a gateway address; give it as https://llm.example.com")
    if u.scheme == "http" and u.hostname not in LOOPBACK:
        raise SignInError("the gateway's address must start with https:// (http:// only on this computer): tokens would be readable on the way")
    return f"{u.scheme}://{u.netloc}{u.path}"


# ---------------------------------------------------------------------- what's kept, by gateway: a token only ever goes to its own

def _read() -> dict:
    try:
        d = json.loads(store_path().read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def load(gateway: str) -> dict | None:
    d = _read().get(gateway)
    return d if isinstance(d, dict) and d.get("access_token") and d.get("refresh_token") else None


def save(gateway: str, entry: dict | None) -> None:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    d = _read()
    d.pop(gateway, None)
    if entry:
        d[gateway] = entry
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


@contextmanager
def locked(timeout: float):
    """One process at a time: a refresh token works once, and one browser tab is enough for every session waiting."""
    path = store_path().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise SignInError("another sign-in is still waiting in the browser; finish it there, or try again") from None
                time.sleep(0.2)
        yield
    finally:
        os.close(fd)  # releases the lock


# ---------------------------------------------------------------------- talking to the gateway

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # a token must not follow a redirect to somewhere else
        return None


def _post(url: str, data: bytes, content_type: str) -> tuple[int, dict]:
    context = ssl.create_default_context(cafile=os.environ.get("MERITORDER_CA_FILE") or None)
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context))
    req = urllib.request.Request(url, data=data, headers={"content-type": content_type, "accept": "application/json",
                                                          "user-agent": "meritorder-signin"})
    try:
        with opener.open(req, timeout=20) as r:
            status, body = r.status, r.read(1_000_000)
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read(1_000_000)
    except (OSError, ValueError) as e:
        raise SignInError(f"couldn't reach {urlsplit(url).netloc}: {getattr(e, 'reason', None) or e}") from None
    try:
        d = json.loads(body)
    except ValueError:
        d = {}
    return status, d if isinstance(d, dict) else {}


def _tokens(gateway: str, form: dict, client_id: str) -> dict:
    status, d = _post(f"{gateway}/oauth/token", urlencode({**form, "client_id": client_id}).encode(), "application/x-www-form-urlencoded")
    if status != 200 or not d.get("access_token") or not d.get("refresh_token"):
        why = d.get("error_description") or d.get("error") or f"the gateway answered {status}"
        raise (Ended if d.get("error") == "invalid_grant" else SignInError)(str(why))
    if d.get("scope") != "models":
        raise SignInError("this gateway is too old for browser sign-in; ask an admin to update it")
    return {"client_id": client_id, "access_token": d["access_token"], "refresh_token": d["refresh_token"],
            "expires_at": time.time() + float(d.get("expires_in") or 0)}


def renew(gateway: str, entry: dict) -> dict:
    return _tokens(gateway, {"grant_type": "refresh_token", "refresh_token": entry["refresh_token"]}, entry["client_id"])


def _open_browser(url: str) -> bool:
    """A browser started from here inherits stdout on some systems, and stdout is for the token alone."""
    sys.stdout.flush()
    kept, null = os.dup(1), os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null, 1)
        return webbrowser.open(url)
    except webbrowser.Error:
        return False
    finally:
        os.dup2(kept, 1)
        os.close(kept)
        os.close(null)


PAGE = ("<!doctype html><meta charset=utf-8><title>Merit Order</title><body style='font:16px system-ui;margin:15vh auto;max-width:28rem'>"
        "<h1 style='font-size:1.3rem'>{title}</h1><p>{text}</p>")


def sign_in(gateway: str, browser: bool = True, port: int = 0, wait: float = WAIT_SECONDS, say=None) -> dict:
    """The person approves this computer in the gateway's console; the browser brings back a code, traded for tokens."""
    status, d = _post(f"{gateway}/oauth/register", json.dumps({
        "client_name": CLIENT_NAME, "redirect_uris": ["http://127.0.0.1/callback"], "scope": "models",
        "grant_types": ["authorization_code", "refresh_token"], "token_endpoint_auth_method": "none"}).encode(), "application/json")
    if status != 201 or not d.get("client_id"):
        raise SignInError(f"{gateway} doesn't offer browser sign-in ({d.get('error_description') or status})")
    if d.get("scope") != "models":
        raise SignInError("this gateway is too old for browser sign-in; ask an admin to update it")
    client_id, state, verifier = d["client_id"], secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    got: dict = {}

    class Callback(http.server.BaseHTTPRequestHandler):
        timeout = 10

        def do_GET(self):  # noqa: N802
            u = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            mine = u.path == "/callback" and secrets.compare_digest(q.get("state", "").encode(), state.encode())
            if mine and not got:
                got.update(q)
            ok = mine and "code" in q
            page = PAGE.format(title="Signed in" if ok else "Not signed in",
                               text="You can close this tab and go back to your work." if ok else "Start again from the tool that opened this page.")
            self.send_response(200 if mine else 404)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.send_header("cache-control", "no-store")
            self.end_headers()
            self.wfile.write(page.encode())

        def log_message(self, *a):  # the code is in the path
            pass

    try:
        server = http.server.HTTPServer(("127.0.0.1", port), Callback)
    except OSError as e:
        raise SignInError(f"couldn't listen on this computer for the browser to come back: {e}") from None
    with server:
        redirect = f"http://127.0.0.1:{server.server_address[1]}/callback"
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        url = f"{gateway}/oauth/authorize?" + urlencode({
            "response_type": "code", "client_id": client_id, "redirect_uri": redirect, "scope": "models", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256"})
        opened = browser and _open_browser(url)
        if say:
            say(("Approve this computer in the browser window that just opened. If none did, open:" if opened else
                 "Open this on this computer and approve it:") + f"\n  {url}")
        elif not opened:
            raise SignInError("no browser could be opened here; run `meritorder-signin login` in a terminal")
        deadline = time.monotonic() + wait
        while not got and (left := deadline - time.monotonic()) > 0:
            server.timeout = left
            server.handle_request()
    if not got:
        raise SignInError("nobody approved the sign-in in time; try again")
    if got.get("iss") and urlsplit(got["iss"]).netloc.lower() != urlsplit(gateway).netloc.lower():
        raise SignInError(f"the answer came from {got['iss']}, not {gateway}; nothing was signed in")
    if "code" not in got:
        raise SignInError(f"not signed in: {got.get('error_description') or got.get('error') or 'the browser came back without a code'}")
    return _tokens(gateway, {"grant_type": "authorization_code", "code": got["code"], "redirect_uri": redirect, "code_verifier": verifier}, client_id)


def token(gateway: str, browser: bool = True, say=None) -> str:
    """A token good for at least a few minutes: the one kept, a renewed one, or one from a new sign-in."""
    gateway = clean_gateway(gateway)
    kept = load(gateway)
    if kept and kept["expires_at"] - time.time() > RENEW_SECONDS:
        return kept["access_token"]
    with locked(WAIT_SECONDS + 10):
        kept = load(gateway)  # another session may have renewed it while this one waited
        if kept and kept["expires_at"] - time.time() > RENEW_SECONDS:
            return kept["access_token"]
        if kept:
            try:
                new = renew(gateway, kept)
                save(gateway, new)
                return new["access_token"]
            except Ended:
                save(gateway, None)
            except SignInError:
                if kept["expires_at"] - time.time() > 30:  # the gateway didn't answer, and this one still works
                    return kept["access_token"]
                raise
        if not browser:
            raise SignInError(f"not signed in to {gateway}; run `meritorder-signin login`")
        failed = store_path().with_suffix(".failed")
        try:
            if 0 <= time.time() - failed.stat().st_mtime < PAUSE_SECONDS:
                raise SignInError("the last sign-in didn't finish; run `meritorder-signin login`, or try again in a minute")
        except FileNotFoundError:
            pass
        try:
            new = sign_in(gateway, say=say)
        except SignInError:
            failed.touch()
            raise
        save(gateway, new)
        return new["access_token"]


def login(gateway: str, browser: bool = True, port: int = 0, say=None) -> str:
    gateway = clean_gateway(gateway)
    with locked(5):
        new = sign_in(gateway, browser=browser, port=port, say=say)
        old = load(gateway)
        save(gateway, new)
    if old:
        _revoke(gateway, old)
    return new["access_token"]


def _revoke(gateway: str, entry: dict) -> bool:
    try:
        return _post(f"{gateway}/oauth/revoke", urlencode({"token": entry["refresh_token"]}).encode(),
                     "application/x-www-form-urlencoded")[0] == 200
    except SignInError:
        return False


def logout(gateway: str) -> bool:
    """Forgets the sign-in here, and ends it at the gateway. False when the gateway couldn't be told."""
    gateway = clean_gateway(gateway)
    with locked(5):
        kept = load(gateway)
        save(gateway, None)
    return _revoke(gateway, kept) if kept else True


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="meritorder-signin", description="Sign in to a Merit Order gateway in the browser.")
    p.add_argument("command", choices=["token", "login", "status", "logout"])
    p.add_argument("--gateway", help="its address (or MERITORDER_URL; else the only one you're signed in to)")
    p.add_argument("--no-browser", action="store_true", help="login: print the link; token: fail rather than open a browser")
    p.add_argument("--port", type=int, default=0, help="login: the local port the browser comes back to (default: a free one)")
    args = p.parse_args(argv)

    def say(text: str) -> None:
        print(text, file=sys.stderr, flush=True)

    try:
        kept = list(_read())
        gateway = args.gateway or os.environ.get("MERITORDER_URL") or (kept[0] if len(kept) == 1 else None)
        if not gateway:
            raise SignInError("which gateway? add --gateway https://llm.example.com")
        gateway = clean_gateway(gateway)
        if args.command == "token":
            print(token(gateway, browser=not args.no_browser, say=say if sys.stderr.isatty() else None))
        elif args.command == "login":
            login(gateway, browser=not args.no_browser, port=args.port, say=say)
            say(f"Signed in to {gateway}.")
        elif args.command == "logout":
            told = logout(gateway)
            say("Signed out." if told else "Signed out here, but the gateway couldn't be told: sign this computer out on My usage in the console.")
        else:
            entry = load(gateway)
            say(f"Signed in to {gateway}." if entry else f"Not signed in to {gateway}.")
            return 0 if entry else 1
    except SignInError as e:
        print(f"meritorder-signin: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
