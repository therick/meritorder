# 063. Cold starts timed per phase, paid back in the break-even; the weights cache an opt-in volume that only an admin deletes

**Status:** Accepted

## Context
The first real start on Lambda (one A10, gpt-oss-20b) took about 11 billed minutes, and the break-even ignored it: a
short burst started a replica that then idled through its cold start and 30-minute hold.

## Decision
The gate marks each start phase from the machine's side (boot, container, gate, vLLM download and load, port open) and
reports them; the controller adds launch and ready times, logs phases, writes a `replica_ready` entry, and keeps the
last 10 starts' average. A replica not yet running must cover its price, the margin and its cold start over
`hold_minutes`. The cold start is that average, or `serve.cold_start_minutes` (12) before there's one. Xet downloads are
on; `serve.load_format` stays `auto`. A registry login (`SKYPILOT_DOCKER_*`) goes with each launch when set.
`serve.weights_cache: volume` keeps the caches on a SkyPilot volume (`mo-<install>-<deployment>-hf`), priced in GPU
spend; only `meritorder gpu volumes delete` removes it.

**Rejected:**
- `HF_HUB_ENABLE_HF_TRANSFER=1`: huggingface_hub 1.x ignores it.
- `runai_streamer` or `fastsafetensors` by default: not confirmed with every quantization.
- Counting the cold start for running replicas: it's paid; would only add flapping.
- The sweep deleting volumes: a rebuild costs a full download.
- Pre-baked images: one per model, region and cloud (documented as a later option).

## Consequences
Volumes exist only on Kubernetes and RunPod in SkyPilot 0.14.2. Revisit if measured starts differ much from 12 minutes.
