"""The page for the people who use the gateway: GET /help (decision 129).

One link to send to everyone: what the gateway is, how to start with each tool, what's recorded, and what each message
means, with this gateway's own address and the ``help`` settings filled in. Anyone who can reach the gateway can read it,
since people need it before they can sign in: it says nothing about people, models or budgets. Once the browser is signed
in, /help/me adds the person's own. Saved as a PDF from the browser, it carries its address and date."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import spend
from .auth import AuthError, public_base
from .config import Config

ASSETS = Path(__file__).parent / "help"
TOOL_NAMES = {"claude-code": "Claude Code", "codex": "Codex", "pi": "pi", "other": "Another app"}
SIGN_IN_WITH = {"entra": "your Microsoft work account", "google": "your Google work account", "oidc": "your work account"}


# What people see when a request is refused: a piece of the gateway's message (tests check that the gateway still says it),
# what it means, and what to do. {ask} is who to ask.
MESSAGES = [
    ("monthly budget of", "You or your team reached this month's limit.", "It starts again on the 1st (UTC). Need more sooner? {ask}."),
    ("per-session limit", "This one conversation has cost a lot.", "Start a new session. Long conversations cost more with every message."),
    ("rate limit:", "Too many requests in one minute.", "Wait for the time it gives. Your tool usually tries again by itself."),
    ("this sign-in has ended", "Your sign-in ran out or was ended.", "{again}"),
    ("is not allowed for team", "Your team can't use that model.", "Pick <code>{auto}</code>, or another model from your tool's list."),
    ("by an admin", "An admin has paused something, sometimes with a reason.", "{ask}."),
    ("this request carries a secret", "A password or key is in the conversation.", "Take it out, or go back to before it, and send again. If it was a real one, have it replaced."),
    ("aren't in a group that may use this gateway", "Your account doesn't have access yet.", "{ask}."),
    ("try again in a few seconds", "The gateway has a short problem.", "Wait a moment and try again. Still there after a few minutes? {ask}."),
]


def usable_models(gateway, team_name: str) -> list:
    """The models a team may ask for that have somewhere to run: real ones only, once there is one."""
    cfg, team = gateway.cfg, gateway.cfg.team(team_name)
    usable = [m for m in cfg.models if team.allows_model(m.name) and any(r.backend in gateway.backends for r in m.routes)]
    real = [m for m in usable if any(gateway.backends[r.backend].kind != "mock" for r in m.routes if r.backend in gateway.backends)]
    return real or usable


def keeps_text(team) -> list[str]:
    """What a team has turned on that keeps, or shows another model, the text of prompts and answers."""
    out = []
    if team.stored_responses.enabled:
        out.append(f"conversations an app asks the gateway to store, for {team.stored_responses.retention_days:g} days")
    if team.response_cache.enabled:
        out.append("recent answers, to give the same answer to the same question")
    if team.judged_labels.enabled or team.audit.enabled:
        out.append("a small sample of requests, which another AI model checks")
    return out


def _contact(contact: str) -> str:
    """Who to ask, as a link where it is one."""
    c = escape(contact)
    if re.fullmatch(r"[^@\s<>\"']+@[^@\s<>\"']+\.[^@\s<>\"']+", contact):
        return f'<a href="mailto:{c}">{c}</a>'
    if re.fullmatch(r"https?://[^\s<>\"']+", contact):
        return f'<a href="{c}">{c}</a>'
    return c


def _command(*lines: str) -> str:
    text = "\n".join(lines)
    return f'<div class="cmd"><pre><code>{escape(text)}</code></pre><button type="button" class="copy" hidden>Copy</button></div>'


def _steps(*steps: str) -> str:
    return "<ol class=\"steps\">" + "".join(f"<li>{s}</li>" for s in steps) + "</ol>"


def _tool(tool: str, cfg: Config, base: str, sign_in: str, ask: str, after: str | None = None) -> str:
    """One tool's steps. ``after``: an earlier tool on the page with the same first two, which the PDF gives only once."""
    h, auto = cfg.help, escape(cfg.routing.auto_model)
    install = h.install or f"uv tool install git+{cfg.console.source_url}"
    if tool == "other":
        return ("<p>Most apps that work with OpenAI or Anthropic work here. In the app's settings, enter:</p>"
                f'<table class="plain"><tr><th scope="row">Address, for OpenAI-style apps</th><td><code>{escape(base)}/v1</code></td></tr>'
                f'<tr><th scope="row">Address, for Anthropic-style apps</th><td><code>{escape(base)}</code></td></tr>'
                f'<tr><th scope="row">Model</th><td><code>{auto}</code></td></tr>'
                f'<tr><th scope="row">API key</th><td>{ask} for one. Keep it private: it spends your budget.</td></tr></table>')
    name = TOOL_NAMES[tool]
    command = {"claude-code": "claude", "codex": "codex", "pi": "pi"}[tool]
    start = f"Open <strong>{name}</strong> as you always do, and ask it something."
    if tool == "pi":
        start = f"Open <strong>pi</strong>, type <code>/model</code> and pick <strong>{auto} (Merit Order)</strong>. Then ask it something."
    if h.laptops == "managed" and tool == "claude-code":
        return _steps(start, "The first time, your browser opens. " + sign_in + " Then choose <strong>Allow</strong>.",
                      f"Go back to Claude Code. You won't be asked again for {cfg.auth.agent_sign_in_days:g} days.")
    installs = ('Install <a href="https://docs.astral.sh/uv/getting-started/installation/">uv</a> if you don\'t have it, then the '
                "setup command:" if install.startswith("uv ") else "Install the setup command:")
    first = [f"Open a terminal. {installs}" + _command(install), f"Sign in. {sign_in}" + _command(f"meritorder login --gateway {base}")]
    steps = [f"Connect {name}. Your old settings are kept as a backup." + _command(f"meritorder setup {tool}"), start + _command(command)]
    if after is None:
        return _steps(*first, *steps)
    return ('<ol class="steps">' + "".join(f'<li class="screen-only">{x}</li>' for x in first)
            + f'<li class="print-only">Install the setup command and sign in, as in steps 1 and 2 for {after}.</li>'
            + "".join(f"<li>{x}</li>" for x in steps) + "</ol>")


def render(cfg: Config, base: str, now: datetime) -> str:
    h, o = cfg.help, cfg.auth.oidc
    at = f" at {escape(h.company)}" if h.company else ""
    title = f"AI tools{at}" if at else "Your AI tools"
    who = _contact(h.contact)
    ask = f"Ask {who}" if who else "Ask your admin"
    if o and o.browser_ready:
        sign_in = f"Your browser opens: sign in with {SIGN_IN_WITH[o.provider]}."
    elif o:
        sign_in = f"It shows a link and a code: open the link, enter the code, and sign in with {SIGN_IN_WITH[o.provider]}."
    elif cfg.auth.local.enabled:
        sign_in = "Use your email address and the password you chose when you accepted your invite."
    else:
        sign_in = f"{ask} how to sign in."
    managed = h.laptops == "managed"
    again = ("Open your tool again and sign in when the browser opens." if managed and h.tools == ["claude-code"]
             else "Run <code>meritorder login</code> again.")
    by_hand = [t for t in h.tools if t != "other" and not (managed and t == "claude-code")]  # the ones with steps to install
    tabs = "".join(f'<section class="tool" id="{t}" data-name="{TOOL_NAMES[t]}"><h3>{TOOL_NAMES[t]}</h3>'
                   + _tool(t, cfg, base, sign_in, ask, TOOL_NAMES[by_hand[0]] if t in by_hand[1:] else None) + "</section>" for t in h.tools)
    rows = "".join(f"<tr><td><q>… {escape(said)} …</q></td><td>{means}</td><td>{do.format(ask=ask, again=again, auto=escape(cfg.routing.auto_model))}</td></tr>"
                   for said, means, do in MESSAGES)
    some = any(keeps_text(t) for t in [*cfg.teams, cfg.team("a team that isn't listed")])
    kept = (f"Some teams use features that keep text for a while. Sign in to the console to see yours here, or {ask[0].lower() + ask[1:]}." if some else
            "The gateway passes on your prompts and the answers without keeping their text.")
    batches = (f" Files you upload for batch jobs are kept for up to {cfg.batches.retention_days:g} days after the job ends." if cfg.batches.enabled else "")
    note = f'<div class="note">{"".join(f"<p>{escape(x)}</p>" for x in h.note.splitlines() if x.strip())}</div>' if h.note else ""
    day = f"{now:%B} {now.day}, {now.year}"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<meta name="color-scheme" content="light dark">
<title>{title}: getting started</title>
<link rel="stylesheet" href="/help/help.css">
<script src="/help/help.js" defer></script>
</head>
<body>
<main>
<header>
<h1>{title}</h1>
<p class="lead">Your AI tools now go through one company address. They work the way they did before, and you sign in with your
own account instead of a shared key.</p>
<p class="actions" hidden><button type="button" id="print">Save as PDF</button><button type="button" id="link">Copy link</button></p>
</header>
{note}
<section id="me" class="me" hidden></section>

<h2>Get started</h2>
<p class="hint">It takes about five minutes, once.</p>
<div class="tools">{tabs}</div>

<h2>Check that it works</h2>
<p>Ask your tool a question. If it answers, you're done. To see your requests and what they cost, open
<a href="/ui/#me">My usage</a>.</p>

<h2>Which model to use</h2>
<p>Leave it on <code>{escape(cfg.routing.auto_model)}</code>. Each task then goes to a model that is good enough for it at the lowest cost. You
can still pick a model by name when you want a certain one.</p>

<h2>What is recorded</h2>
<ul>
<li><strong>Recorded for each request:</strong> your name and team, the time, the model, how long the prompt and the answer were, the
cost, and the kind of task.</li>
<li><strong>The text of your prompts and answers:</strong> {kept}{batches}</li>
<li><strong>Who can see the records:</strong> you see your own, team leads see their team's, and admins see everyone's. Finance sees
spending.</li>
<li><strong>The AI provider:</strong> the company whose model answers receives your prompt, as with any AI tool.</li>
</ul>

<h2>If you see a message</h2>
<table class="messages">
<thead><tr><th scope="col">It says</th><th scope="col">What it means</th><th scope="col">What to do</th></tr></thead>
<tbody>{rows}</tbody>
</table>

<h2>Need help?</h2>
<p>{f"{ask}." if who else "Ask the person who sent you this page."} Include the message you saw and the time.</p>

<footer><p>{escape(base)}/help · {day}<span class="print-only"> · The page at this address is always the current one.</span></p></footer>
</main>
</body>
</html>"""


def build_router(gateway) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    def on() -> None:
        if not gateway.cfg.help.enabled:
            raise HTTPException(404, "this gateway has no help page (help.enabled)")

    @router.get("/help")
    async def page(request: Request):
        on()
        return HTMLResponse(render(gateway.cfg, public_base(request.headers, request.url.scheme), datetime.now(UTC)),
                            headers={"cache-control": "no-cache"})

    @router.get("/help/help.css")
    async def css():
        on()
        return Response((ASSETS / "help.css").read_text(), media_type="text/css", headers={"cache-control": "no-cache"})

    @router.get("/help/help.js")
    async def js():
        on()
        return Response((ASSETS / "help.js").read_text(), media_type="text/javascript", headers={"cache-control": "no-cache"})

    @router.get("/help/me")
    async def me(request: Request):
        """The signed-in person's own limit, models and what their team keeps. Answered with 200 when nobody is signed in, as
        /auth/session is, so the page logs no error."""
        on()
        quiet = {"cache-control": "no-store"}
        try:
            p = await gateway.authn.authenticate_console(request)
        except AuthError:
            return Response('{"signed_in":false}', media_type="application/json", headers=quiet)
        team = gateway.cfg.team(p.team)
        record = await gateway.store.get_user(p.user_id) or {}
        return JSONResponse({
            "signed_in": True, "name": record.get("display_name") or record.get("email") or p.user_id, "team": p.team,
            "spent": spend.money(await gateway.spend("user", p.user_id)),
            "limit": spend.money(limit) if (limit := p.monthly_limit(team.user_budget_usd_month)) is not None else None,
            "session_limit": spend.money(team.max_session_usd) if team.max_session_usd is not None else None,
            "resets": f"{(datetime.now(UTC).replace(day=1) + timedelta(days=32)).replace(day=1):%B} 1",
            "models": [gateway.cfg.routing.auto_model, *(m.name for m in usable_models(gateway, p.team) if m.kind == "chat")],
            "keeps": keeps_text(team)}, headers=quiet)

    return router
