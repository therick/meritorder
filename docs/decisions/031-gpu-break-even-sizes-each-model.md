# 031. GPU break-even sizes each model and prices it through SkyPilot

**Status:** Amended by [032](032-break-even-weights-and-quantizing.md)

## Context
The first break-even view assumed one $16-an-hour replica doing 4,000 tokens a second for every open model, so the
answer was mostly the assumption.

## Decision
Each model's weights and active parameters come from Hugging Face. Its replica is the cheapest machine per hour whose
GPUs hold the weights in 70% of their memory, on 1, 2, 4 or 8 GPUs, priced through SkyPilot (spot or on-demand, every
cloud it covers), refreshed when over 6 hours old or on request. Throughput is a labeled estimate from GPU compute and
active parameters; a deployment's measured capacity replaces it. Price lookups need no cloud credentials. Where the
gateway has no SkyPilot (the Helm chart keeps it in the controller), the controller publishes the prices.

**Rejected:**
- Reading SkyPilot's catalog files directly: SkyPilot already handles their versions, refresh and quirks.
- SkyPilot in the gateway image: ~150 packages on the request path for a report.
- Lowest cost per token: picked eight H100s on spot for a 16 GB model.
