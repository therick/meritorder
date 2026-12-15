# 045. Provider batch APIs: each request routed at batch prices, results read back from the providers

**Status:** Amended by [049](049-batch-fills-running-gpu-headroom.md), [108](108-batch-jobs-found-by-tag.md)\
**Related:** [010](010-continuous-batching-only.md)

## Context
Every provider takes about half off for work that can wait up to a day, and much of an organization's spend can wait.
Without the gateway, people use one provider's batch API and skip routing, budgets and reports, or pay double live.

## Decision
The gateway speaks OpenAI's Batch API (`/v1/files`, `/v1/batches`) and Anthropic's Message Batches
(`/v1/messages/batches`). Each request is routed on its own with `batch=True`: only routes with a batch API, at batch
prices (LiteLLM's `*_batches` prices, else the published discount), with levels, policies, the per-request limit and
cost per success as live. Requests go into one provider job per backend (and model where required). Anthropic, OpenAI,
Azure OpenAI's global and data-zone batch, Gemini's batch mode, Bedrock batch inference and Vertex AI batch prediction
are built (the last two through an operator bucket). The estimate is checked against budgets and reserved; the worker
polls jobs and settles each result into a ledger row (`service_tier: batch`), the discount as its own savings cause.
Content stays out: Anthropic-style requests go straight to providers, OpenAI-style uploads are held encrypted until
submitted, results are read from the providers until `batches.retention_days`, when the worker deletes them. Batch lines
take a level like a live task (learned router included) but record no features: none of its labels can follow a batch
line.

**Rejected:**
- Holding results in the gateway: the largest content store, for a convenience.
- Passing a batch whole to one provider: skips routing; OpenAI's one-model rule rules out `auto`.
- A slow-release queue of our own: no discount without providers' APIs.
- Counting the discount as routing savings: the client could get it directly.
- Reserving each request's worst case: a batch without `max_tokens` would be refused.

## Consequences
Supersedes [10](010-continuous-batching-only.md). Details in [Request
flow](../reference/request-flow.md#batches-work-that-can-wait). Revisit if providers charge batch work differently from
the published discount (the bills check shows it).
