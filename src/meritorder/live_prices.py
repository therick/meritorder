"""Keeping prices live: the worker refreshes them from the live lists every ``prices_refresh_minutes``.

Gateways reload when the stored prices change, so a refresh that finds nothing new changes nothing. A list that
can't be fetched keeps its routes' last prices (and raises an alert); a price that changes, or a direct-API price
that disagrees with OpenRouter's for the same model, is reported on the console and to the alert webhook.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from . import alerts
from .capabilities import STRUCTURED
from .catalog import pin_tiers, price_source, refresh_prices, suspect
from .config import Config
from .configstore import current_token

log = logging.getLogger("meritorder.prices")

FIELDS = ("input", "output", "cache_read", "cache_write", "per_page", "per_annotated_page")
PRICE_SECTIONS = ("prices", "context", "max_output", "reasoning", "inputs", "tools", "structured_output", "tier_pins", "held")
HOLD_SECONDS = 24 * 3600  # a suspect price is applied once the list has said the same for this long


UNITS = (("per_page", "a page"), ("per_image", "an image"), ("per_second", "a second"), ("per_character", "a character"),
         ("per_query", "a search"))


def _fmt(p: dict | None) -> str:
    """A price in words: a media model's by its unit, else input/output per million tokens."""
    if not p:
        return "none"
    for field, unit in UNITS:
        if p.get(field) is not None:
            return f"${p[field]:g} {unit}"
    return f"${p.get('input', 0):g}/${p.get('output', 0):g}"


def _differ(a: dict, b: dict) -> str:
    """Which prices differ between two of a route's, for an alert whose input/output prices alone wouldn't show it."""
    names = sorted(k for k in set(a) | set(b) if k not in ("source", "caches", "input", "output") and a.get(k) != b.get(k))
    return f" ({', '.join(names)})" if names else ""


def changes(old: dict, new: dict) -> list[str]:
    """What changed between two price lists, in words: "openrouter:x/y $0.3/$1.2 -> $0.05/$0.57"."""
    out = []
    for key in sorted(set(old) | set(new)):
        a, b = old.get(key), new.get(key)
        if a is None or b is None:
            out.append(f"{key}: {_fmt(a)} -> {_fmt(b)}")
        elif any(a.get(f) != b.get(f) for f in FIELDS) or a.get("tiers") != b.get("tiers") or a.get("batch") != b.get("batch"):
            out.append(f"{key}: {_fmt(a)} -> {_fmt(b)}" + (" (long-prompt prices changed)" if a.get("tiers") != b.get("tiers") else "")
                       + (f" (batch {_fmt(a.get('batch'))} -> {_fmt(b.get('batch'))})" if a.get("batch") != b.get("batch") else ""))
    return out


def hold_suspect(old: dict, data: dict, now: float, unfetched: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Sanity bounds on a refresh: a route whose price (any of its prices: catalog.suspect) drops below a tenth of its
    previous one, or rises above ten times it, keeps the previous price. Such a jump is usually a list's mistake, and
    a wrong low price would win every ranking. ``data["held"]`` records what the list said and since when.

    The hold lasts HOLD_SECONDS from when the list first said so. While it lasts the list may move a little (a held
    price that is refreshed to another one within the bounds of the first is the same change, and the hold goes on from
    where it was); a listed price that jumps out of bounds again, against what the list last said, starts the hold
    again. A refresh that couldn't fetch the route's list (``unfetched``: the routes keep_unfetched put back) says
    nothing either way: the hold is carried over as it was, and its time keeps running. After HOLD_SECONDS the list is
    believed and the price applied. Returns the newly held routes, in words, for an alert."""
    before = old.get("held") or {}
    held: dict[str, dict] = {}
    fresh: list[str] = []
    for key, new in list(data["prices"].items()):
        prev = (old.get("prices") or {}).get(key)
        was = before.get(key) or {}
        if key in unfetched:
            if was:
                held[key] = was  # nothing new was heard about this route: what was held still is
            continue
        if not prev or not suspect(prev, new):
            continue
        # What the list says: every price of the route's (the console shows input and output, so they're always there).
        listed = {**{k: v for k, v in new.items() if k not in ("source", "caches")}, "input": new.get("input") or 0.0, "output": new.get("output") or 0.0}
        same = isinstance(was.get("listed"), dict) and not suspect(was["listed"], listed) and not suspect(listed, was["listed"])
        since = float(was.get("since") or now) if same else now
        if now - since >= HOLD_SECONDS:
            continue  # the list has said so for a day: it's the price
        held[key] = {"listed": listed, "since": since}
        data["prices"][key] = prev
        if not same:
            fresh.append(f"{key}: {_fmt(prev)} -> {_fmt(new)}{_differ(prev, new)}")
    data["held"] = held
    return fresh


def keep_unfetched(cfg: Config, old: dict, data: dict) -> set[str]:
    """A list that couldn't be fetched keeps its routes' previous prices (and limits), rather than leaving them
    unpriced. Returns the routes whose prices were put back (hold_suspect leaves their holds as they were)."""
    failed = {name for name, s in data.get("sources", {}).items() if not s.get("ok")}
    kept: set[str] = set()
    if not failed or not old:
        return kept
    kinds = {b.name: price_source(b)[0] for b in cfg.backends}
    for key, price in (old.get("prices") or {}).items():
        source = price.get("source") or kinds.get(key.split(":", 1)[0], "openrouter")
        if source in failed and key not in data["prices"]:
            data["prices"][key] = price
            kept.add(key)
    for section in ("context", "max_output", "inputs", "tools", "structured_output"):
        for k, v in (old.get(section) or {}).items():
            data.setdefault(section, {}).setdefault(k, v)
    # A model's capabilities are the most any of its routes' lists says, so the list that answered alone may say less
    # than both did: with one list down, what a model can do is never lowered (it's merged with what was stored), only
    # raised. A list that answers again can lower it.
    for k, v in (old.get("structured_output") or {}).items():
        now = data["structured_output"][k]
        if v in STRUCTURED and (now not in STRUCTURED or STRUCTURED.index(v) > STRUCTURED.index(now)):
            data["structured_output"][k] = v
    for k, v in (old.get("tools") or {}).items():
        data["tools"][k] = bool(data["tools"][k]) or v is True
    for k, v in (old.get("inputs") or {}).items():
        data["inputs"][k] = sorted(set(data["inputs"][k]) | set(v))
    data["reasoning"] = sorted(set(data.get("reasoning") or []) | set(old.get("reasoning") or [])) if "openrouter" in failed else data.get("reasoning", [])
    return kept


async def refresh_once(cfg: Config, store, state, fetch=refresh_prices) -> dict:
    """One refresh: fetch, store if anything changed, alert, and record when it last checked (``prices_status``)."""
    _, priced, missing, data = await asyncio.to_thread(fetch, cfg, None, False)
    old = await store.get_setting("prices") or {}
    kept = keep_unfetched(cfg, old, data)
    newly_held = hold_suspect(old, data, datetime.now(UTC).timestamp(), kept)
    data["tier_pins"], moved = pin_tiers(cfg, old.get("tier_pins"))
    if old.get("quality"):
        data["quality"] = old["quality"]  # quality scores share the stored catalog; they're refreshed on their own schedule
    changed = changes(old.get("prices") or {}, data["prices"]) if old else []
    if not old or changed or any(old.get(s) != data.get(s) for s in PRICE_SECTIONS):
        await store.set_setting("prices", data)
        # Gateways reload when the configuration token changes; it covers the stored prices too.
        await state.set_config_token(await current_token(store, data))
    if old and changed:
        shown = "; ".join(changed[:8]) + (f"; and {len(changed) - 8} more" if len(changed) > 8 else "")
        await alerts.notify(f"Prices changed ({len(changed)}): {shown}", state=state, title="Prices changed", level="info", page="models",
                            shared=True)
    if newly_held:
        shown = "; ".join(newly_held[:8]) + (f"; and {len(newly_held) - 8} more" if len(newly_held) > 8 else "")
        await alerts.notify(f"Price changes held back ({len(newly_held)}): {shown}. A price that drops below a tenth or rises above ten "
                            "times its last value is usually a mistake in the price list, so routing keeps the previous price. "
                            "If the list still says the same in 24 hours the new price is applied; to apply or refuse it now, "
                            "set the route's price in the config.", state=state, title="Price changes held back", level="warning", page="models",
                            shared=True)
    for tier, pinned, cheapest in moved:
        if await alerts._once(state, f"alert:tier-pin:{tier}:{pinned}:{cheapest}", 7 * 86400):
            await alerts.notify(f"The '{tier}' route stays on {pinned}, though {cheapest} is now the cheapest embedding model that can "
                                f"serve it (or {pinned}'s backends are off). Vectors from different models can't be compared, so the "
                                f"route doesn't move on its own: set tiers.{tier}.model to choose one.",
                                state=state, title=f"'{tier}' no longer points at the cheapest model", level="warning", page="models")
    for d in data.get("disagreements", []):
        if await alerts._once(state, f"alert:price-disagree:{d['model']}:{d['backend']}:{d['field']}:{d['listed']}:{d['openrouter']}", 86400):
            await alerts.notify(f"{d['model']} on {d['backend']}: the provider's list price for {d['field']} is ${d['listed']:g} per million tokens, "
                                f"but OpenRouter charges ${d['openrouter']:g}. One of the price lists is probably wrong or stale: check the "
                                "provider's pricing page, and set the route's price in the config if the list is wrong.",
                                state=state, title=f"Prices disagree for {d['model']}", level="warning", page="models")
    for name, s in data.get("sources", {}).items():
        if not s.get("ok") and await alerts._once(state, f"alert:price-source:{name}", 6 * 3600):
            await alerts.notify(f"Couldn't refresh prices from {name} ({s.get('error')}); routing keeps the last prices it had.",
                                state=state, title=f"Price list unavailable: {name}", level="warning", page="models")
    status = {"checked_at": datetime.now(UTC).isoformat(timespec="seconds"), "sources": data.get("sources", {}),
              "disagreements": data.get("disagreements", []), "missing": missing, "priced_routes": priced, "changed": changed[:50],
              "held": data.get("held", {})}
    await store.set_setting("prices_status", status)
    if changed:
        log.info("prices changed: %s", "; ".join(changed[:20]))
    return status


class PriceRefresher:
    """Calls ``refresh_once`` when ``prices_refresh_minutes`` have passed (and on the first call)."""

    def __init__(self) -> None:
        self.last = 0.0

    async def maybe(self, cfg: Config, store, state, now: float, fetch=refresh_prices) -> dict | None:
        if self.last and now - self.last < cfg.prices_refresh_minutes * 60:
            return None
        self.last = now
        try:
            return await refresh_once(cfg, store, state, fetch)
        except Exception:  # noqa: BLE001 (a bad refresh must not stop the worker; prices stay as they were)
            log.exception("price refresh failed")
            return None
