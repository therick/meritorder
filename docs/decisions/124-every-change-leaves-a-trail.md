# 124. Every change leaves a trail, recorded in one place whether or not the endpoint thought of it

**Status:** Accepted\
**Related:** [017](017-config-versions-in-postgres.md), [069](069-people-sign-in-with-accounts.md), [103](103-scim-and-sign-in-share-oid.md)

## Context
Config saves kept an author. Nothing recorded who made a key, changed someone's role or signed in, or that an attempt was
refused. And a request stopped by a budget or a policy was only counted, so nobody could say which one stopped it.

## Decision
One middleware around the whole gateway records each request that changes something on an admin, sign-in or SCIM path, with its
outcome. An endpoint adds what only it knows, such as the values before the change. One added later is recorded without doing
anything, and a test asks for its name.

- **The log line comes first, the table second.** If Postgres fails, the change still stands and the line is the copy.
- **Postgres refuses updates and deletes** on the table, by trigger. That stops the application and a careless query, not the
  database's owner. Evidence against an admin is the log, sent to a system they don't run.
- **A few events alert**; the rest are there to be looked up.
- **Refused model requests are kept apart**, in a capped list in Redis and the log, at most 20 a second for each process.
  Anyone can cause them, so they must not be able to fill the trail.

**Rejected:**
- Calls in each endpoint: the one that's forgotten is the one that matters.
- Refusing a change whose event can't be saved: an outage of the database would lock admins out while they need to act.
- Chained hashes: they show tampering only if someone keeps the latest one elsewhere, which sending the log away already does.

## Consequences
The trail holds people's ids, addresses and browsers, so it's personal data, and only admins read it. Nothing removes old events
yet. The gateway's own log says more than before, and behind a proxy the address is the proxy's unless the gateway trusts it.
