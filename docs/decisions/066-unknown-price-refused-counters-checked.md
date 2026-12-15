# 066. An unknown price is refused, not served free; spend counters checked against the ledger, Redis without persistence

**Status:** Accepted

## Context
Audits found a route without a price cost $0 for named models, embeddings and batches, so no budget bound; a retried
refusal doubled the baseline; and Redis restored from a snapshot left counters behind the ledger for the rest of the
month.

## Decision
A route needs a price when its backend charges per token (APIs and mocks); without one it's not a candidate, and the
request gets a 503 ("no price known for this route yet; set `price:` or wait for the price list") plus a daily critical
alert. Self-hosted routes stay usable unpriced. A refused attempt's row has no baseline and its cost as a routing loss.
The worker recomputes each month's counters from the ledger plus reservations and adds the difference when it's off by
the same amount two cycles running, under a lease. Compose runs Redis with `--save "" --appendonly no`.

**Rejected:**
- Exempting mocks: demos would show $0.
- Refusing at config load: the live list arrives after start.
- Checking the ledger per request: what counters avoid.
- Setting a counter to the ledger value: loses requests counted in between.

## Consequences
Revisit if corrections appear without a Redis restore.
