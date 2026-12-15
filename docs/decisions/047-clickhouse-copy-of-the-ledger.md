# 047. ClickHouse holds a copy of the ledger for large reports; Postgres stays the record

**Status:** Accepted

## Context
At hundreds of millions of rows, Postgres reports that scan (a month by tag, exports, the 90-day GPU what-if, bill
checks) get slow. Budgets and recent requests need every row at once.

## Decision
Postgres is written first; the worker copies rows to ClickHouse (`reporting.clickhouse`, off by default). Every 30
seconds it compares the last 3 hours and everything since the copy was last complete, minute by minute, inserts what's
missing, and recopies an hour with a duplicate or a disagreeing rollup. A Postgres advisory lock per hour prevents
double sends, so delivery is exactly once in the end; `meritorder clickhouse backfill` copies history. Reports over 7
days and tag breakdowns read ClickHouse once it covers their range, and say which store answered. RowBinary over HTTP
with httpx. The learned router's tables stay in Postgres.

**Rejected:**
- Gateways writing both: buffered rows lost on a crash, and racing writers.
- Moving the ledger to ClickHouse: budgets would depend on an eventually consistent store.
- ReplacingMergeTree: needs `FINAL` on every query.
- JSON rows: ClickHouse 26.3 parsed some 17-digit costs to the neighbouring double.
- Auto-dropping old Postgres partitions: destructive; the operator decides.

## Consequences
Postgres stays the record. Revisit if Postgres's insert rate (about 10,000 rows/s) becomes the limit.
