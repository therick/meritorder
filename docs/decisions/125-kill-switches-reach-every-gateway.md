# 125. Kill switches are checked in memory and reach every gateway in seconds

**Status:** Accepted\
**Related:** [017](017-config-versions-in-postgres.md), [092](092-soft-403-404-no-shared-breaker.md), [124](124-every-change-leaves-a-trail.md)

## Context
Stopping something meant editing the configuration, or setting a budget to zero, which told people their budget was used up. A
revoked key worked for up to a minute on the gateways that hadn't handled the revocation, and a stream under way always finished.

## Decision
A stop (a person, team, model, backend, tool server, or everything) is a setting in Postgres, mirrored to Redis. Each gateway
reads the mirror every two seconds and checks requests in memory.

- **Requests get a 403 with the admin's reason.** Clients send a 429 or a 503 again, over and over.
- **The console and admin API are never stopped.** That's where it's lifted.
- **Stopping people cuts their answers under way**; stopping a model or a backend lets them finish, because the people
  waiting did nothing wrong.
- **Changed credentials are announced** in a Redis stream, and the other gateways drop what they had cached. Word that can't be
  sent is kept and sent later.
- **Ending credentials is separate.** A stop can be undone; an ended key can't.

**Rejected:**
- Stops in the configuration: a save needs the whole document to be valid and can conflict with someone else's.
- Reading Redis or Postgres on every request: slower, and a kill switch that fails with Redis.
- Redis publish and subscribe: a gateway that reconnects misses what was said meanwhile.

## Consequences
While Redis is away, a gateway keeps the stops it knows and doesn't learn new ones, except those made through it. Sessions over
a WebSocket are refused at their next turn, not cut in the middle of one. A provider's batch that was already sent runs on.
The worker follows the stops too: batch work on GPUs waits, and isn't handed to a provider. A stop made while Redis is away holds
on that gateway at once, and the others get it from Postgres by way of Redis when it's back.
