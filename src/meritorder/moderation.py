"""Moderation of what people ask, per team (decision 82, docs/06-auth-and-spend.md#moderation).

OpenAI's moderation endpoint (``omni-moderation-latest``, free with an OpenAI key) reads the prompt that starts each task
(a person's message, not tool results), and says which of its categories it falls in: harassment, hate, self-harm,
sexual, violence, illicit, and their finer kinds. ``teams[].moderation.mode``:

* ``shadow``: the check runs beside the model call, adding nothing to the request; the ledger row says what it found
  (``moderation`` tag: ``flagged:violence+harassment``).
* ``route``: routing waits for it (at most ``wait_ms``); a flagged task goes only to the models in ``safe_models`` (those
  with strong safety training), for every request of the task. With none of them able to take it, it's refused.
* ``refuse``: a flagged task is refused with a 400 naming the categories.

A check that fails or is late lets the request through as it would have gone (tag ``moderation: failed`` or ``late``):
moderation never stops work on its own failure. Nothing of the prompt is kept; only the categories.
"""

from __future__ import annotations

import logging
import time
from typing import Any

log = logging.getLogger("meritorder.moderation")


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
