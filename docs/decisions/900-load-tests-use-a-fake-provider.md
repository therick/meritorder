# 900. Load tests run the real path with a built-in fake provider

**Status:** Accepted\
**Related:** [009](009-postgres-and-redis-only-state.md), [025](025-every-process-follows-stored-config.md),
[059](059-own-traffic-as-routing-benchmark.md)

## Context
Admins need to know how many requests a second their deployment takes, how much time the gateway adds, where it
breaks, and how many replicas their peak needs. Load against real providers costs money, hits the providers' own rate
limits, and measures the providers instead of the gateway. A load test outside the deployment (`scripts/bench_load.py`)
misses the load balancer, the shared Redis and Postgres, and the team's own config.

## Decision
An admin starts a load test from the console (`POST /v1/admin/load-tests`). The worker runs it, one at a time across
the deployment, with a temporary key tagged `load_test` on the chosen team. The key expires in 2 hours and is revoked
when the test ends.
- **The real path:** the requests go to `MERITORDER_GATEWAY_URL` and through auth, Redis, routing, compression,
  sessions and the ledger write, as anyone's.
- **A fake provider:** at the upstream call, the gateway sends a load test's request to a built-in fake in the route's
  wire format. The fake answers on the time to first token, speed and length the test asks for, in headers read only on
  a `load_test` key.
- **Nothing learned, charged or cached:** cost is $0, no spend counter or budget moves, and router speeds, the learned
  router's rows, judged labels, exploration, pause stats, token calibration, backend health, in-flight counts, GPU
  placements, moderation, the security audit and the response cache never see it.
- **Honest ledger:** each request writes its row with backend `load-test` and the `load_test` tag, so reports show it
  apart at $0.
- **Rate limits:** skipped by default to measure capacity; `apply_rate_limits: true` counts the test against its team's.
- A `load_test` key works only on `/v1/messages` and `/v1/chat/completions`. Admins can't put the tag on a key.

**Rejected:**
- Load against the real providers: it costs money and measures them, not the gateway.
- A mock backend added to the config for the test: routing would differ from production, and real users could be
  routed to it.
- The generator inside a gateway replica: it would take the CPU it measures.

## Consequences
The ledger gets one row per test request, at $0, under backend `load-test`. Rollups and the live feed show them. A test
with `apply_rate_limits: true` uses the team's per-minute limits while it runs, so real people on that team may be
throttled. One test can't tell whether the gateway or the database is the limit; adding a replica and testing again can.
