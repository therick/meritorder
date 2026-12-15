# 049. Batch work fills running GPUs' headroom; batch demand never starts one; more providers' batch APIs

**Status:** Accepted\
**Related:** [045](045-provider-batch-apis.md)

## Context
[45](045-provider-batch-apis.md) sent batch work only to providers. A running GPU is paid for by the hour, so waiting
work costs it almost nothing while it has room. [45](045-provider-batch-apis.md) also left out several providers, bucket
storage, key rotation and metrics.

## Decision
- **GPUs at the shadow price.** A batch request on a running deployment is priced at the shadow price for its load (2%
  of the route's price below the knee). If the GPU wins, the next route with a batch API is kept as its fallback. The
  gateway holds these requests sealed until they run, and results until retention ends.
- **Only the headroom, low priority.** The worker fills up to the knee of `max_concurrency` × replicas, counting live
  and other batch requests; each goes to vLLM with `priority: 20` (free upgrades 10, live 0), so vLLM preempts it.
  Gateways don't count batch requests as load.
- **Before the deadline.** What hasn't run 12 hours in (`batches.gpu.handoff_hours`) goes to its fallback; so does
  everything waiting when the deployment stops, and a request the GPU fails twice.
- **Priced as GPU work**, with the batch discount still its own savings cause.
- **More providers:** Mistral (chat and embeddings), Moonshot, xAI, OpenRouter, Gemini's `asyncBatchEmbedContent`.
  DeepSeek, Z.ai and MiniMax have none.
- **Uploads in a bucket:** `batches.storage.bucket` (S3, Cloud Storage, Azure Blob Storage), sealed.
- **Key rotation:** with `MERITORDER_BATCH_KEY_PREVIOUS`, old content is readable for `batches.key_grace_days`.
- **Metrics:** `meritorder_batch_*` counters on the worker's port.

Batch demand never starts or keeps a GPU: it arrives in bursts a provider does at half price, the controller's windows
and cold start are for steady demand, and counting it would let batch work keep GPUs alive.

**Rejected:**
- Queueing batch in vLLM without counting slots: holds KV cache live requests wait for.
- Running batch up to 100%: live traffic's price would rise.
- Handing off near the deadline: a provider promises 24 hours, not one.
- Re-sealing with a new key: the grace period already covers it.

## Consequences
Revisit if batch work routinely waits for full GPUs, or vLLM's priority scheduling stops preempting.

**History:** for 0.0.1, a handed-on job is checked at the batch's deadline and cancelled if still running, so a GPU's
fallback is always a cancellable batch API (OpenRouter's is excluded).
