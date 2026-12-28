# 115. A replicated ClickHouse cluster: majority writes, and reads that see them

**Status:** Accepted\
**Related:** [047](047-clickhouse-copy-of-the-ledger.md)

## Context
The copy's tables were plain `MergeTree` on one server. On a cluster behind a load balancer, each replica would hold
some of the rows. Replication alone isn't enough: it's asynchronous, and the copy decides what to send by comparing
counts. A replica that lags looks like missing rows, so they'd be sent again.

## Decision
`reporting.clickhouse.cluster` (off by default; unset, every statement is what it was) names a cluster with one shard.
- **Schema:** every statement runs `ON CLUSTER`, with `Replicated` engines and a written-out Keeper path. A server added
  later gets the table as the others have it.
- **Writes:** `insert_quorum=auto`, one at a time (`insert_quorum_parallel=0`). A Postgres lock makes the worker and a
  backfill take turns, an hour each.
- **Reads:** `select_sequential_consistency=1`. A replica without every majority write refuses, and Postgres answers.
  That setting doesn't cover deletes: a replica with a repaired hour's new rows and the old ones not yet deleted counted
  both. So every query also checks, on the replica that runs it, that each delete Keeper lists is known and applied.
- **Refused before anything changes:** an unknown cluster, more than one shard, a `Replicated` or `Shared` database,
  and existing tables that aren't replicated. Different Keeper paths are refused before any row is copied.

**Rejected:**
- Converting existing tables: it needs a restart or detached parts on each server. Postgres is the record, so a
  backfill into a new database is safer.
- The server's default Keeper path: it holds a UUID, so a replica added later would get tables of its own.
- Shards with a `Distributed` table: the ledger fits one server, and sums would need every shard up.
- `SYSTEM SYNC REPLICA` before each comparison: behind a load balancer, the next query may go to another replica.
- Waiting in a repair until every replica has applied its delete: one slow replica would hold the copy up, and one that
  was down would still answer wrong when it's back. ClickHouse's own wait stops at the first replica that's down.
- Waiting for one replica only: a lagging replica would make the copy send rows twice.

## Consequences
With two replicas, one down pauses the copy; three ride it out. Each insert waits for the majority on two tables: about
0.35 s in a laptop's Docker, once per hour of history in a backfill. Revisit if one server can't hold the ledger.
