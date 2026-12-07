"""This month's spend counters (Redis) checked against the ledger (Postgres), which stays the source of truth.

Admission reads the counters, not the ledger: one round trip per request. A counter that's missing is seeded from the
ledger (``Gateway.spend``); one that exists was trusted for the rest of the month. A Redis that comes back from an old
snapshot (an RDB file, a failover to a replica behind) has counters that exist but are behind, and budgets would stop
binding until the month ends. So the worker recomputes every counter of this month from the ledger each cycle
(``reconcile``), from the sum seeding uses (``spend.budget_spend``'s ledger + reserved), and corrects the ones that
disagree.

A request adds to its counters a moment before its ledger row is written, and a batch's reservation moves between the two
in steps too, so a counter and the ledger can disagree for a moment with nothing wrong. On a busy counter (the
organization's, a large team's) that moment is every moment, so the check is made per counter, with the reads close
together: the counter, the ledger's sum, the counter again. Requests that finish between the two counter reads move both
figures, and a sum between the two readings is no difference at all. A sum above both readings means the counter is
behind; a sum below both means it's ahead, or a row is on its way, so the ledger is summed once more a moment later
before that counts. A difference is corrected only when it has the same sign on WINDOW cycles in a row, by the smallest
of them (the part every cycle agrees on; what's left is found again), and by adding it (never a SET), so what requests
add meanwhile is kept.

A gateway that couldn't write a ledger row keeps it and tries again (ledgerqueue.LedgerQueue). Its cost is in the counters
already, so until the row lands the counters are ahead of the ledger by a real request. The gateway says so (HOLD), and
while it does no counter is corrected downwards.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import UTC, datetime

from . import spend
from .store import month_start

log = logging.getLogger("meritorder.counters")

KINDS = ("org", "user", "team")
SEEN = "spend-reconcile:seen"  # each counter's differences on the last cycles, shared by the workers
LOCK = "lock:spend-reconcile"
HOLD = "spend-reconcile:hold"  # set by a gateway while ledger rows wait to be written again (ledgerqueue.LedgerQueue)
HOLD_SECONDS = 180
WINDOW = 2  # cycles in a row a counter must be off, the same way, before it's corrected
SETTLE_SECONDS = 0.5  # how long a ledger row may trail its counter before the counter is called ahead


def month_key(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m")


async def counted(store, cfg, kind: str, ident: str, now: datetime | None = None) -> float:
    """What a counter should hold: spend.budget_spend's ledger + reserved, the sum admission seeds it with (the GPU time no
    request paid for is added at admission, never stored in the counter). Summed here rather than through budget_spend,
    which for the organization also reads the month's GPU time and every GPU request's share: two more scans of the
    month, for figures a counter doesn't hold."""
    start = month_start(now)
    field = spend.BUDGET_FIELDS[kind]
    ledger = await store.spend_all_since(start) if field is None else await store.spend_since(field, ident, start)
    return ledger + await store.batch_reserved(start.strftime("%Y-%m"), field, None if field is None else ident)


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-6 + 1e-9 * max(abs(a), abs(b))


async def difference(store, state, cfg, key: str, kind: str, ident: str, now: datetime | None = None,
                     settle: float = SETTLE_SECONDS) -> float | None:
    """What one counter is off by (ledger - counter), read close together; 0.0 when the ledger's sum lies between the
    counter's value before it was summed and after. None when the counter has gone (Redis lost it: the next request
    seeds it)."""
    before = await state.get_spend(key)
    if before is None:
        return None
    want = await counted(store, cfg, kind, ident, now)
    after = await state.get_spend(key)
    if after is None:
        return None
    low, high = min(before, after), max(before, after)
    if want > high and not _close(want, high):
        return want - high  # behind: every row in the sum was added to the counter before it was read again
    if want < low and not _close(want, low):
        # Ahead, or requests whose rows aren't written yet: those land within a moment. What's still missing then is real.
        if settle > 0:
            await asyncio.sleep(settle)
        want = await counted(store, cfg, kind, ident, now)
        return want - low if want < low and not _close(want, low) else 0.0
    return 0.0


async def reconcile(store, state, cfg, now: datetime | None = None, lease_seconds: int = 45,
                    settle: float = SETTLE_SECONDS) -> dict[str, float]:
    """Correct this month's counters that disagree with the ledger, the same way, WINDOW cycles running. Returns what
    was added to each corrected counter. One worker at a time: a lease, extended while the pass runs (the sums of a large
    month can take longer than one lease), and checked before every correction, so a correction is never made twice."""
    token = secrets.token_hex(8)
    if (await state.set_json_once({LOCK: token}, lease_seconds)).get(LOCK) != token:
        return {}

    async def still_mine() -> bool:
        if await state.get_json(LOCK) != token:
            return False
        await state.set_json(LOCK, token, lease_seconds)  # a full lease again from here, before each counter's sums
        return True

    month = month_key(now)
    seen = await state.get_json(SEEN) or {}
    history: dict[str, list[float]] = {}
    fixed: dict[str, float] = {}
    for key in sorted(await state.spend_counters(f"{month}:")):
        _, kind, ident = key.split(":", 2)
        if kind not in KINDS:
            continue
        if not await still_mine():
            log.warning("the spend reconcile lost its lease to another worker mid-pass; leaving the rest to it")
            return fixed
        diff = await difference(store, state, cfg, key, kind, ident, now, settle)
        if diff is None or _close(diff, 0.0):
            continue
        if diff < 0 and await state.get_json(HOLD):
            continue  # a gateway holds ledger rows it will write again: the counters are ahead by real requests
        last = seen.get(key)
        past = [float(x) for x in (last if isinstance(last, list) else [] if last is None else [last])]
        diffs = (past + [diff])[-WINDOW:]
        if len(diffs) < WINDOW or any((d > 0) != (diff > 0) for d in diffs):
            history[key] = diffs if all((d > 0) == (diff > 0) for d in diffs) else [diff]
            continue
        by = min(diffs, key=abs)
        if not await still_mine():
            return fixed
        await state.adjust_spend([key], by)
        fixed[key] = by
        why = "behind the ledger (Redis restored from an old snapshot?)" if by > 0 else "ahead of the ledger (a ledger row that was never written?)"
        log.warning("spend counter %s was $%.6f %s; corrected", key, abs(by), why)
    if await state.get_json(LOCK) == token:
        await state.set_json(SEEN, history, 600)
    return fixed
