# 009. Postgres and Redis are the only state

**Status:** Amended by [047](047-clickhouse-copy-of-the-ledger.md), [049](049-batch-fills-running-gpu-headroom.md)\
**Related:** [045](045-provider-batch-apis.md)

## Context
State must be easy to run in Compose and available as a managed service everywhere.

## Decision
Postgres and Redis are the only state anything depends on. Two optional additions: ClickHouse may hold a derived copy of
the ledger for large reports ([47](047-clickhouse-copy-of-the-ledger.md)), and batch uploads and GPU batch work may live
in the operator's bucket (`batches.storage.bucket`: S3, Cloud Storage or Azure Blob Storage) instead of Postgres
([49](049-batch-fills-running-gpu-headroom.md)). Bedrock and Vertex AI batch jobs read their input from a bucket the
operator gives ([45](045-provider-batch-apis.md)).
