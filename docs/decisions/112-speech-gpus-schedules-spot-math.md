# 112. GPUs for speech too, kept warm by the clock, and on spot only when the expected savings pay for the start

**Status:** Accepted\
**Related:** [015](015-gpu-scaling-on-addressable-demand.md), [056](056-skypilot-plain-clusters-with-gate.md)

## Context
A clinic self-hosts speech to text in business hours and overflows to HIPAA-eligible APIs. The controller knew only chat
tokens and demand-driven replicas, and `use_spot` launched on spot whatever preemptions cost.

## Decision
- **Demand by kind:** transcription demand is audio seconds per second (files and live streams), from the ledger's
  `units`; capacity in the same units (`capacity_audio_seconds_per_second`, `capacity_streams`), valued at the overflow
  API's per-second price ([15](015-gpu-scaling-on-addressable-demand.md)).
- **Schedules:** `serve.schedule` windows with an IANA timezone, weekdays, hours and `min_replicas`; `holidays`;
  `schedule_outside: demand | off`. Replicas start a cold start ahead, without waiting for demand.
- **Spot math:** expected gain = (API $/h taken − price × (1 + margin)) × e^(−λc) × (1 − e^(−λH))/λ − price × (1 +
  margin) × (1 − e^(−λc))/λ, with λ preemptions an hour, c the cold start, H the horizon. Spot when positive and larger;
  else on-demand if it pays (`on_demand_fallback`); else the APIs. λ starts from each cloud's published figure and
  learns from the install's own preemptions.
- **Preemptions:** the (cloud, region) is set aside for an hour and the math rerun.
- **Other GPU types:** `accelerators` may list types with `capacity_factors`; SkyPilot gets `ordered` candidates.
- **Image:** speech models default to `vllm/vllm-openai:v0.32.0`; Voxtral needs your own image.
- **HIPAA:** a self-hosted backend counts only with `hipaa: true`, and is refused unless its replicas' path stays off
  the internet in plain HTTP (SSH tunnel or private network; encrypted disks on AWS).

**Rejected:**
- min(H, 1/λ) as expected life: ignores early preemptions.
- A fixed spot discount: the risk is λ, not the price.
- SkyPilot managed jobs or SkyServe recovery: relaunch without the math
  ([56](056-skypilot-plain-clusters-with-gate.md)).
- Cron schedules: can't say "until 19:00".
- RunPod or Lambda for HIPAA replicas: BAA coverage can't be checked.

## Consequences
Revisit if real preemptions differ from the published figures.
