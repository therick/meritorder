# 100. Late ledger rows say which hour to recompute; the rollup remembers where it stopped

**Status:** Accepted

## Context
The hourly rollup and ClickHouse copy looked only at the last 3 hours, so a worker down overnight, or ledger rows a
gateway wrote hours late after a Postgres outage, left long reports short.

## Decision
The rollup saves when its last cycle started (the `rollup` setting) and recomputes from 3 hours before that, a month at
a time. The statement writing a ledger row also notes its hour in `ledger_late_hours` when the row is over an hour old,
once for the rollup and once for the ClickHouse copy; each recomputes noted hours and removes the notes it read. On
time, nothing extra is written.

**Rejected:**
- A wider window: wrong for longer outages, costly when nothing's wrong.
- Noting every write: a second write per request.
- Telling the worker through Redis: may be down with Postgres, and not in the row's transaction.
- Nightly full recompute: hours of load and wrong reports until it runs.
