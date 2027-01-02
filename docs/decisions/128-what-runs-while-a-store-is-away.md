# 128. Known keys work through a Postgres outage; without Redis requests get a 503

**Status:** Accepted\
**Related:** [025](025-every-process-follows-stored-config.md)

## Context
A managed Postgres failover takes one to two minutes. Keys were cached for one, and `/readyz` needed Postgres, so every
gateway went out of service at once. A frozen database held a request for over 20 seconds. A stored configuration that
didn't load left the gateway on the YAML file, without the team budgets, policies and SSO mappings saved on the console.

## Decision
- **Postgres away:** a key, token or sign-in checked in the last 15 minutes (`auth.outage_grace_minutes`) keeps working as it
  last was. Others get a 503 with `Retry-After`. A lookup is given up after 5 seconds, and known keys then skip it for 5.
  Budgets and rate limits still hold (they're in Redis), and ledger rows wait in memory.
- **Never from memory:** a key this gateway has seen revoked, past its expiry, or whose person it has seen disabled. A
  disabled person's static key stays refused too, and one whose record changed and wasn't read again gets a 503.
- **Redis away:** every request gets a 503 with `Retry-After`, after at most one 5-second timeout on a frozen connection.
- **`/readyz`** fails for Redis or an unloaded configuration. For Postgres it answers 200 with `"status": "degraded"`.
- **A stored configuration that doesn't load at the start** fails `/readyz`, and the worker and controller don't act, until it
  loads or `MERITORDER_ALLOW_FILE_CONFIG=1` accepts the YAML file's. One that fails later leaves the last good one running.
- **A configuration change** keeps backends whose settings are the same. A replaced one closes when its last request ends.

**Rejected:**
- Letting requests through without Redis on the last known budgets: each gateway would count alone, and nothing would add up
  what a loop spends until Redis is back.
- No limit on how long known keys work: a key revoked during the outage would work until it ends.

## Consequences
A key revoked or a person disabled just before an outage, on another gateway, can work on this one for up to 15 minutes.
Set `outage_grace_minutes: 0` where that matters more than staying up. `/readyz` only keeps traffic away where something
reads it: Kubernetes does, Compose doesn't.
