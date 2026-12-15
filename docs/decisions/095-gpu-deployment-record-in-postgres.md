# 095. A GPU deployment's record is kept in Postgres; Redis has the published copy

**Status:** Accepted

## Context
The only record a deployment was running was `deploy:<backend>` in Redis, which runs without persistence. After a Redis
restart every deployment read as off: the Kubernetes sweep deleted live services, leases lapsed, billing stopped, and a
restarted controller tore everything down.

## Decision
The controller writes each record to Postgres, then Redis, every cycle, and reads Redis first, Postgres when Redis lacks
a record, fails, or is older. With no record anywhere it asks the provisioner what exists; if the provisioner can't say,
it leaves the deployment alone. No sweep runs on a cycle where Redis lost a record. A Kubernetes resource with another
install's label isn't tracked, billed or deleted. Gateways still read Redis only.

**Rejected:**
- Redis persistence: spend counters would come back stale.
- Gateways reading Postgres: a query per refresh per gateway.
- Rebuilding from the provisioner alone: it doesn't know billing, draining or cooldowns.
