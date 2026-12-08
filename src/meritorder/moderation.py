"""Moderation of what people ask, per team (decision 82, docs/06-auth-and-spend.md#moderation).

OpenAI's moderation endpoint (``omni-moderation-latest``, free with an OpenAI key) reads what a person wrote (never tool
results) each time a new prompt arrives: every message of theirs the session hasn't had checked yet, newest first, up to
``read_chars`` characters. So a first request that arrives with a history has its history read too, and so is a prompt
on a request that starts no task (one beside a tool result, or before an assistant message the client wrote). It says which of
its categories the text falls in: harassment, hate, self-harm, sexual, violence, illicit, and their finer kinds.
``teams[].moderation.mode``:

* ``shadow``: the check runs beside the model call, adding nothing to the request; the ledger row says what it found
  (``moderation`` tag: ``flagged:violence+harassment``).
* ``route``: routing waits for it (at most ``wait_ms``); a flagged task goes only to the models in ``safe_models`` (those
  with strong safety training), for every request of the task. With none of them able to take it, it's refused.
* ``refuse``: a flagged task is refused with a 400 naming the categories.

A check that fails or is late lets the request through as it would have gone (tag ``moderation: failed`` or ``late``):
moderation never stops work on its own failure. Nothing of the prompt is kept; only the categories.

The prompt goes to the moderation backend, so the rules about where a request's data may go apply to it: when the
caller's data policy (datapolicy.py) or the team's ``allowed_backends`` rules that backend out, nothing is sent (tag
``moderation: skipped``). A check that may not be made is not a check that failed: ``refuse`` refuses the request (403),
and ``route`` sends the task to ``safe_models`` only, so a policy header is no way around a team's moderation.

Only chat requests (/v1/messages, /v1/chat/completions, /v1/responses) are moderated. Batches, images, speech,
transcription, embeddings, rerank and OCR are not.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from . import datapolicy
from .formats.translate import person_text

log = logging.getLogger("meritorder.moderation")

UNCHECKED = "unchecked"  # route: what a task is "flagged" for when its prompt may not go to the moderation backend


def unread(body: dict, since: int, cap: int) -> tuple[str, int]:
    """What a person wrote in the request's messages from index ``since`` on (the session's earlier ones were checked
    already), newest first, at most ``cap`` characters; and the number of messages there are now. Tool results and
    what the harness adds are left out (translate.person_text)."""
    msgs = body.get("messages") or []
    texts: list[str] = []
    left = cap
    for m in reversed(msgs[since if 0 <= since <= len(msgs) else 0:]):
        if left <= 0:
            break
        if isinstance(m, dict) and m.get("role") == "user" and (text := person_text(m.get("content")).strip()):
            texts.append(text[:left])
            left -= len(texts[-1]) + 2
    return "\n\n".join(texts), len(msgs)


def skipped(gw, team, headers: dict) -> str | None:
    """Why this request's prompt may not go to the team's moderation backend, or None when it may."""
    s = team.moderation
    backend = gw.backends.get(s.backend)
    if backend is None:
        return None  # nothing to send it to: the check fails as before
    if not team.allows_backend(s.backend):
        return f"the moderation backend '{s.backend}' isn't in team '{team.name}''s allowed_backends"
    policy = datapolicy.from_headers(headers)
    if policy is not None and (no := policy.refuses(backend.cfg)):
        return f"the moderation backend '{s.backend}': {no}"
    return None


async def check(gw, team, text: str) -> list[str] | None:
    """The categories the text is flagged for ([] for none), or None when the check couldn't be made."""
    s = team.moderation
    backend = gw.backends.get(s.backend)
    if backend is None or not hasattr(backend, "moderate") or not text.strip():
        gw.metrics.inc("meritorder_moderation_total", {"outcome": "unavailable", "team": team.name})
        return None
    t0 = time.perf_counter()
    try:
        resp = await backend.moderate({"model": s.model, "input": text[: s.read_chars]})
        result: dict[str, Any] = ((resp.body or {}).get("results") or [{}])[0]
        cats = sorted(k for k, v in (result.get("categories") or {}).items() if v)
    except Exception as e:  # noqa: BLE001 (a failed check never fails a request)
        log.info("moderation on %s failed: %s", s.backend, e)
        gw.metrics.inc("meritorder_moderation_total", {"outcome": "failed", "team": team.name})
        return None
    gw.metrics.observe("meritorder_moderation_seconds", {}, time.perf_counter() - t0)
    gw.metrics.inc("meritorder_moderation_total", {"outcome": "flagged" if cats else "clear", "team": team.name})
    return cats


def tag(cats: list[str] | None, late: bool = False) -> dict[str, str]:
    if late:
        return {"moderation": "late"}
    if cats is None:
        return {"moderation": "failed"}
    return {"moderation": "flagged:" + "+".join(c.replace("/", "_") for c in cats)} if cats else {}
