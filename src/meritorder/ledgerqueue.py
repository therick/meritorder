"""Ledger rows that couldn't be written, kept and written again.

A request's cost is added to the spend counters (Redis) and its row written to the ledger (Postgres). When the write
fails (Postgres restarting, a failover, a pool that timed out) the row used to be logged and dropped: the request then
never showed in any report, and the worker's reconcile later took its cost back out of the counters, since the ledger is
the source of truth. Now the row waits here, in this gateway's memory, and is written again with a growing pause, until
it lands. The gateway's drain (shutdown) tries once more for DRAIN_SECONDS.

- Bounded: at most MAX_ROWS wait. A row that arrives when the queue is full is dropped, and so is one Postgres refuses for
  what it holds (a value it can't store): writing that again can't work.
- Writing a row twice is safe: a row is its request (``ts``, ``id``), and the store's insert leaves one that's there alone.
- While rows wait, the counters are ahead of the ledger by real requests. The queue says so in Redis (counters.HOLD), and
  the worker's reconcile corrects no counter downwards meanwhile (counters.py).
- ``meritorder_ledger_rows_retried_total`` counts rows that had to wait, ``meritorder_ledger_rows_dropped_total`` the
  ones lost, by reason (full, refused, shutdown).

A gateway that's killed with rows waiting loses them, as it loses any request it was serving.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque

from . import counters
from .store import complete_row

log = logging.getLogger("meritorder.proxy")  # the gateway's log: "failed to write ledger row" has always been there

RETRIED = "meritorder_ledger_rows_retried_total"
DROPPED = "meritorder_ledger_rows_dropped_total"
HELP = {
    RETRIED: "Ledger rows whose write failed and that were queued in this gateway to be written again.",
    DROPPED: "Ledger rows lost, by reason: full (the retry queue was full), refused (Postgres wouldn't take the row's "
             "values), shutdown (still unwritten when the gateway stopped).",
}


def refused(e: Exception) -> bool:
    """Whether the store turned the row itself down (a value it can't hold), so writing it again can't work."""
    if isinstance(e, (TypeError, ValueError, KeyError)):
        return True
    try:
        from asyncpg.exceptions import DataError, IntegrityConstraintViolationError
    except ImportError:  # pragma: no cover (asyncpg is a dependency)
        return False
    return isinstance(e, (DataError, IntegrityConstraintViolationError))


class LedgerQueue:
    MAX_ROWS = 10_000
    FIRST_PAUSE = 1.0  # seconds before the first retry; doubles to MAX_PAUSE while the store keeps failing
    MAX_PAUSE = 30.0
    DRAIN_SECONDS = 10.0  # how long a shutdown keeps trying before the rows left are given up

    def __init__(self, gw):
        self.gw = gw  # its store, state and metrics, read each time: a test or a config change may swap them
        self.rows: deque[dict] = deque()
        self._task: asyncio.Task | None = None
        gw.metrics.help.update(HELP)

    def __len__(self) -> int:
        return len(self.rows)

    async def write(self, row: dict) -> bool:
        """Write a ledger row; on failure keep it to write again. Never raises. True when it's written now."""
        row = complete_row(row)  # its id and time, fixed now: every attempt writes the same row
        try:
            await self.gw.store.record(row)
            return True
        except Exception as e:  # noqa: BLE001 (whatever the store raised: the request itself is answered already)
            log.exception("failed to write ledger row %s", row.get("id"))
            if refused(e):
                self._drop([row], "refused")
            elif len(self.rows) >= self.MAX_ROWS:
                self._drop([row], "full")
            else:
                self.rows.append(row)
                self.gw.metrics.inc(RETRIED, {})
                await self._hold()
                if self._task is None or self._task.done():
                    self._task = asyncio.create_task(self._run())
            return False

    def _drop(self, rows: list[dict], reason: str) -> None:
        for row in rows:
            log.error("ledger row %s is lost (%s): $%.6f for %s on %s is in no report, and the spend counters will be "
                      "corrected down to the ledger", row.get("id"), reason, row.get("actual_cost") or 0, row.get("user_id"),
                      row.get("served_model"))
            self.gw.metrics.inc(DROPPED, {"reason": reason})

    async def _hold(self) -> None:
        try:
            await self.gw.state.set_json(counters.HOLD, {"gateway": getattr(self.gw, "gateway_id", None), "rows": len(self.rows)},
                                         counters.HOLD_SECONDS)
        except Exception as e:  # noqa: BLE001 (Redis is down too: the reconcile can't run without it either)
            log.debug("couldn't tell the reconcile that ledger rows are waiting: %s", e)

    async def _pass(self) -> bool:
        """Write the waiting rows, oldest first, until one fails. True when none is left."""
        while self.rows:
            row = self.rows[0]
            try:
                await self.gw.store.record(row)
            except Exception as e:  # noqa: BLE001
                if not refused(e):
                    log.warning("ledger row %s still can't be written (%d waiting): %s", row.get("id"), len(self.rows), e)
                    return False
                self._drop([row], "refused")
            if self.rows and self.rows[0] is row:
                self.rows.popleft()
        return True

    async def _run(self) -> None:
        pause = self.FIRST_PAUSE
        while self.rows:
            await asyncio.sleep(pause)
            if await self._pass():
                log.info("the ledger rows that were waiting are written")
                return
            await self._hold()
            pause = min(pause * 2, self.MAX_PAUSE)

    async def flush(self) -> int:
        """At shutdown: write what waits, trying for DRAIN_SECONDS, and give up the rest. Returns how many were lost."""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 (it's done either way)
                pass
            self._task = None
        if not self.rows:
            return 0
        loop = asyncio.get_running_loop()
        deadline, pause = loop.time() + self.DRAIN_SECONDS, 0.25
        while not await self._pass() and loop.time() + pause < deadline:
            await asyncio.sleep(pause)
            pause = min(pause * 2, 2.0)
        lost = list(self.rows)
        self.rows.clear()
        self._drop(lost, "shutdown")
        return len(lost)
