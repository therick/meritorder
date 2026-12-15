# 050. AWS's CUR 2.0 and Azure's cost exports as bill sources, read by manifest; one source per bill

**Status:** Accepted\
**Related:** [040](040-costs-checked-against-provider-cost-apis.md)

## Context
[40](040-costs-checked-against-provider-cost-apis.md) uses Cost Explorer ($0.01 a request, daily totals, no model
breakdown before September 2026) and Azure's throttled Query API, which puts Claude in Foundry on one Marketplace meter.
Many organizations already export both bills with every line item.

## Decision
Two source types: `aws_cur` reads AWS Data Exports' CUR 2.0 from S3, `azure_export` reads Cost Management exports
(FOCUS, actual or amortized) from Blob Storage, as gzipped CSV or Parquet (the `parquet` extra). They produce the same
bill lines as the APIs. The unit of change is the provider's manifest: unchanged manifests are skipped, a changed one
replaces only its days. Files stream row by row. A day is complete only up to the day before the last with usage.
Savings Plan usage counts at the On-Demand rate, its negation as an adjustment.

One bill, one source: the config refuses `aws` and `aws_cur` (or `azure` and `azure_export`) both enabled for the same
backend, or both fetching GPU costs, unless their `accounts` or `scope`s don't overlap.

**Rejected:**
- Newest data per day across API and export: line names would flip between refreshes.
- Preferring the export where it has the day: hides a misconfigured pair.
- Reading every file each refresh, or loading files whole: gigabytes for nothing.
- Athena or Synapse: another service for files the worker can read.

## Consequences
Cost Explorer suits a quick start (about $5 a month); CUR exports suit many accounts or GPU instances but need a bucket,
a day for the first refresh and a support case to backfill.
