# GPUs

Run open-weight models (Qwen, DeepSeek, Kimi, GLM, Llama, …) on your own GPUs when that's cheaper than the APIs, and
only then. The capacity controller (`meritorder controller`) starts, scales and stops each deployment by what its
traffic would cost on APIs; the gateways route to what it publishes, and the APIs take everything else.

![A GPU deployment moves from Stopped to Starting when demand pays, to Serving once ready, to Draining when demand drops, and back to Stopped. A spot preemption sends it back to Starting; a failed start cools down for 30 minutes.](../img/gpus-lifecycle.svg)

Three provisioners run the GPUs:

| Provisioner | What runs | Who deletes it if the controller dies |
|---|---|---|
| `skypilot` (default) | One cloud VM per replica, on any cloud SkyPilot can place it | The replica itself, when its lease runs out ([The lease](#the-lease)) |
| `kubernetes` | KServe or llm-d on your cluster | Nobody until the controller is back |
| `static` | A vLLM server you already run; Merit Order only routes to it | Not applicable |

Every self-hostable model should also have **at least one API route serving the same weights** (OpenRouter, the
vendor, Bedrock, …). APIs are the floor; GPUs are an optimization. The console warns about models without one before
anyone stops their GPUs.

> [!NOTE]
> The decision logic, state machine and every provisioner are tested in CI against stand-ins. Kubernetes has run on a
> local kind cluster, and SkyPilot has started one real replica (one A10 on Lambda). Scaling, preemption and draining
> on a real cloud have not. See [status](../reference/status.md) for what's verified live.

## A deployment in one file

```yaml
backends:
  gpu-qwen-coder:
    kind: self_hosted
    format: openai
    gpu_cost_per_hour: 16.0          # fallback only: SkyPilot's catalog prices the replica
    capacity_tokens_per_second: 4000 # measure it: one replica, at your latency target
    serve:
      provisioner: skypilot
      model: qwen3-coder-next        # its hf_id is what vLLM serves
      accelerators: "H100:4"
      use_spot: true
      clouds: [aws, gcp, lambda]
      vllm_args: "--max-model-len 262144"
      max_replicas: 4

models:
  qwen3-coder-next:
    hf_id: Qwen/Qwen3-Coder-Next
    routes:
      - {backend: gpu-qwen-coder, model: Qwen/Qwen3-Coder-Next, price: {input: 0.12, output: 0.80, cache_read: 0.07}}
      - {backend: openrouter, model: qwen/qwen3-coder-next}   # the same weights on an API
```

What happens:

1. The controller watches what the traffic this model could serve costs at API prices.
2. Once that pays for a replica (with its cold start) for `scale_up_after_minutes` (10), it launches one on the
   cheapest allowed cloud.
3. Gateways send sessions to the warm replica, and overflow to OpenRouter when it's full.
4. When demand stops paying, the deployment drains and the GPUs are released.

The GPU route needs a `price:` at the API-equivalent rate: `auto` skips unpriced routes, and the router scales that
price down while the GPUs have room ([Overflow](#overflow)). The controller needs SkyPilot and cloud credentials where
it runs (`sky check`); set `HF_TOKEN` there for gated models (it reaches the machines as a SkyPilot secret). Setup:
[deployment](deployment.md).

## The lifecycle

| From | To | When |
|---|---|---|
| api_only | provisioning | `desired ≥ 1` for `scale_up_after_minutes`, `min_replicas > 0`, a schedule window, or an admin pin (at once, skipping any cooldown) |
| provisioning | warm | Replicas answer `/v1/models` |
| provisioning | api_only | Start failed or `provision_timeout_minutes` passed. Whatever it made is torn down first; 30-minute cooldown |
| warm | warm | More replicas: at once. Fewer: once the lower count has held for `scale_up_after_minutes` and it's been warm `hold_minutes` (at once for a pin or a fleet cap) |
| warm | draining | `desired = 0` for `scale_up_after_minutes`, and warm for at least `hold_minutes`; or stopped with drain |
| warm | provisioning | Replicas stop answering (a spot preemption); traffic goes to APIs until they're back |
| draining | warm | Demand returns and the replicas are ready (unless stopped) |
| draining | api_only | After `drain_minutes`; GPUs released |
| any | api_only / draining | An admin stops it, Stop all GPUs, or the GPU budget runs out ([Controls](#controls-and-safeguards)) |

Failures never hide a bill: a start whose teardown also fails stays tracked (and billed) as starting and is stopped
every cycle until that works; a failed scale or stop keeps the replicas marked as running and is retried every cycle.

## The controller loop

```mermaid
flowchart TD
    L["Read the ledger<br/>last 1 h and last 15 min"] --> A["Addressable demand<br/>at API prices"]
    A --> R["Desired replicas<br/>enough for throughput, each paying for itself"]
    R --> CT["Controls and safeguards<br/>stop all, stop, pin, GPU budget, fleet caps"]
    CT --> SM{"State machine"}
    SM --> P["Provisioner<br/>SkyPilot, Kubernetes or static"]
    SM --> PUB["Publish state, replicas,<br/>load and KV-cache figures to Redis"]
    PUB --> GW["Gateways pick it up<br/>within 5 s"]
```

The loop runs every 60 seconds (`--interval`); an admin's GPU control wakes it at once. It needs Postgres
(`MERITORDER_DATABASE_URL`) and Redis, and picks up config versions saved from the console without a restart.

- **One active controller.** Each takes a Postgres advisory lock; extra copies stand by. The active one checks the lock
  every cycle and stops acting when it can't confirm it.
- **Addressable demand.** It counts what you pay for all traffic this model *could* serve (its quality meets the
  request's floor), at API prices. That value doesn't drop when the GPUs start serving, so the controller doesn't
  flap. A model with no quality score counts no `auto` demand until it gets a `quality_override`.
- **Free upgrades and batch work don't count.** Traffic above its floor because a GPU had headroom is excluded, so
  idle capacity can't keep itself alive. Batch requests use a running deployment's headroom at low priority but never
  start or keep one (decision 49).
- **Load is read per replica.** Each ready replica's `/metrics` is read directly, not through a load balancer; the
  deployment's utilization is their average.

**State outlives Redis.** Each deployment's record (state, replicas, billing, cooldown, owed stops, cold-start
average) is kept in Postgres (`gpu_deploy:<backend>`) every cycle and published to Redis, which runs without
persistence. When Redis comes back empty or stale, the controller republishes the Postgres record, and billing, leases
and cooldowns carry on. With neither, it asks the provisioner what runs and tracks that as starting. On such a cycle
nothing is swept, and gateways send that deployment no traffic until the next cycle (a minute at most).

## The break-even test

![Dollars per hour against traffic: a replica's cost is flat while the API cost of the same traffic rises. A replica starts once the API cost passes 1.68 times its price and keeps running until it falls below 1.2 times.](../img/gpus-break-even.svg)

```
demand_per_hour   = addressable API-equivalent spend per hour (max of the 1 h and 4 × 15 min windows)
throughput        = addressable tokens per second (same windows)

by_load           = ceil(throughput / (capacity_tokens_per_second × target_utilization))
keep              = replica_price × (1 + margin)                    what a running replica must cover
start             = keep × (cold_start + hold_minutes) / hold_minutes   what one more replica must cover
kept              = min(running, floor(demand_per_hour / keep))
affordable        = kept + floor((demand_per_hour − kept × keep) / start)   (just kept, if kept < running)
desired_replicas  = clamp(min(by_load ≥ 1, affordable), min_replicas, max_replicas)
                    (min_replicas alone when there's no demand at all, whatever the price)
```

A replica bills from its launch and serves nothing during its cold start, so a start must also pay back that time over
`hold_minutes`. With the defaults (12-minute cold start, 30-minute hold, 20% margin) a new replica needs demand of
1.2 × 42/30 = **1.68 × its price** an hour to start, and a running one needs **1.2 ×** to stay. The gap is hysteresis:
a dip that would have kept a replica from starting doesn't stop it.

- `cold_start` is the average of the deployment's last 10 starts, or `serve.cold_start_minutes` (12) until one is
  measured; 0 for `static`.
- `replica_price` is the cheapest SkyPilot catalog offer in the allowed clouds and regions; on Kubernetes the node
  type's price; else `gpu_cost_per_hour`.
- **A GPU with no price never starts.** On SkyPilot and Kubernetes a replica priced at 0 or unknown isn't started,
  pinned or not: no budget could hold it. A Kubernetes deployment with neither a priced node type nor
  `gpu_cost_per_hour` is refused when the config loads. A `static` server may have no price.
- **Measured capacity, not benchmarks.** `capacity_tokens_per_second` should be what one replica sustains at your
  latency target on real agent traffic (prefill-heavy).

Each deployment's record shows what a start needs now (`start_needs`), and the GPUs page shows it under "A start needs".
Every rule and threshold, as diagrams: [How it decides](../reference/how-it-decides.md).

### Will a GPU ever pay?

Before configuring anything, the console's **Models → GPU break-even** tab (also `GET /v1/reports/gpu/breakeven`, team
leads and up) applies this rule to your own traffic. For every open-weight model it sizes a replica from the published
weights on Hugging Face (as published, FP8 or 4-bit), picks the machine that pays from the least traffic among 1 to 8
of A10, A10G, L4, L40S, A100, H100, GH200, H200, B200, B300 and MI300X, prices it from SkyPilot's catalog (on-demand or
spot, no credentials needed), and estimates throughput as 10% (adjustable) of the GPUs' peak compute. It then shows:

- **Best level you can host**, per task type, and **by quality level** the API model to beat and the traffic a
  replica needs to beat it.
- **By open-weight model**: a verdict of pays now, pays from a given traffic, or **never** (at full load it costs more
  per token than the API plus the margin, on every machine on offer).

Quality scores are for the published weights: measure a quantized model with an [eval](evals.md). A deployment's own
`capacity_tokens_per_second`, GPUs and clouds replace the estimates. Prices older than 6 hours are shown at once and
refreshed in the background; **Get latest prices** refreshes now. The gateway needs SkyPilot for prices (the Compose
images include it, `SKYPILOT_VERSION` 0.14.2; on a laptop `uv tool install "skypilot[aws,gcp,kubernetes,lambda]==0.14.2"`);
without it, the GPU controller publishes them every 6 hours.

## Configuring a deployment

Settings go under a backend's `serve:`. The backend itself carries `gpu_cost_per_hour` (fallback price) and the
capacity: `capacity_tokens_per_second` for chat, `capacity_audio_seconds_per_second` and `capacity_streams` for speech.

| Setting | Default | What it does |
|---|---|---|
| `provisioner` | `skypilot` | `skypilot`, `kubernetes` or `static` |
| `model` | required | The Merit Order model whose `hf_id` vLLM serves |
| `served_model_name` | the route's model id | The name vLLM exposes |
| `accelerators` | `H100:8` | One replica's GPUs. On SkyPilot, a list of types with the same count ([Other GPU types](#other-gpu-types)) |
| `capacity_factors` | `{}` | Each listed GPU type's capacity against the first, by GPU name |
| `use_spot` | `false` | Spot where the [spot math](#spot-math) says it pays |
| `on_demand_fallback` | `true` | On-demand when spot doesn't pay and on-demand does |
| `spot_interruption_per_hour` | cloud's published rate | Preemptions an hour for the spot math |
| `clouds`, `regions` | any | Where SkyPilot may launch ([Which clouds](#which-clouds)) |
| `image` | `vllm/vllm-openai:v0.32.0-cu129` | The vLLM image (speech models: `vllm/vllm-openai:v0.32.0`). Pin one you've tested |
| `vllm_args` | `""` | Extra vLLM arguments, split like a shell (`shlex.split`), never run by one |
| `disk_size_gb` | 1000 | Boot disk (Lambda's are fixed by instance type) |
| `min_replicas`, `max_replicas` | 0, 4 | Floor and ceiling |
| `target_utilization` | 0.7 | Size replicas to run at about this load |
| `margin` | 0.2 | Demand must pay 1.2 × the replica price |
| `scale_up_after_minutes` | 10 | How long demand must hold before a start, or a lower count before a scale-in |
| `hold_minutes` | 30 | Least time a warm deployment is kept |
| `drain_minutes` | 15 | How long draining replicas keep serving |
| `provision_timeout_minutes` | 45 | A start that takes longer fails |
| `cold_start_minutes` | 12 | Expected start time until one is measured |
| `load_format` | `auto` | vLLM's `--load-format` ([Faster starts](#faster-starts)) |
| `weights_cache` | `none` | `volume` keeps the weights on a SkyPilot volume ([The weights cache volume](#the-weights-cache-volume)) |
| `lease_minutes` | 15 (min 3) | SkyPilot: a replica stops this long after its last lease renewal |
| `autostop_minutes` | 5 | SkyPilot: then deletes itself this long after |
| `port` | 8000 | SkyPilot: the one port each replica opens (its gate) |
| `ssh_tunnel` | `auto` | SkyPilot: `auto`, `always` or `never` ([Reaching the replicas](#reaching-the-replicas)) |
| `vast_direct` | `false` | SkyPilot on Vast: reach replicas on a public port, **unencrypted**, instead of the tunnel ([Vast without the tunnel](#vast-without-the-tunnel)) |
| `private_network` | `false` | Gateways reach the replicas over a private network only |
| `replica_affinity` | `true` | Send a session back to the replica holding its cache. Required on SkyPilot; off by default behind llm-d |
| `kv_events`, `kv_events_port` | `false`, 5557 | Follow vLLM's KV-cache events ([Inside the GPU pool](#inside-the-gpu-pool)) |
| `kv_events_private_network` | `false` | Kubernetes: required with `kv_events` ([KV events on Kubernetes](#kv-events-on-kubernetes)) |
| `schedule`, `holidays`, `schedule_outside` | none, none, `demand` | Keep replicas warm by the clock ([Schedules](#schedules)) |
| `static_url`, `static_urls`, `location` | none | `static`: the load balancer's and each replica's `/v1` URL, and where it runs |
| `kubernetes` | KServe defaults | `kubernetes`: how it runs on the cluster ([Kubernetes](#kubernetes)) |

`vllm_args` can't turn on vLLM's request logging (`--enable-log-requests`, `--enable-log-outputs`, in any spelling vLLM
accepts): it would write prompts to the replica's log. The check runs on the parsed tokens, so quoting can't hide it.

**A server you run** (`static`) lists its replicas so gateways can keep sessions on the one holding their cache:

```yaml
    serve:
      provisioner: static
      model: qwen3-coder-next
      static_url: http://vllm-lb.internal:8000/v1           # optional: used when no replica answers directly
      static_urls: [http://gpu-a.internal:8000/v1, http://gpu-b.internal:8000/v1]
      kv_events: true                                        # follow vLLM's KV events (default false)
```

Start vLLM there with `--kv-events-config '{"enable_kv_cache_events":true,"publisher":"zmq","endpoint":"tcp://*:5557"}'`
(vLLM 0.30 or later) and `--enable-prompt-tokens-details`, and let only the controller reach port 5557: the events
carry token ids and have no authentication.

**The NVIDIA driver.** The default image is vLLM 0.32.0 built for CUDA 12.9.1; vLLM's plain tags are CUDA 13 builds,
which need driver 580.65.06 or newer. When the driver is older than the image's CUDA, the replica's gate starts vLLM
with NVIDIA's forward-compatibility libraries (data-center GPUs only), and says so plainly when even that can't work.
The gate also uninstalls an optional package that can't load (`OPTIONAL_PACKAGES` in `replica_gate.py`: the `-cu129`
image's torchcodec), so that image runs without audio input; speech models get another image
([speech guide](speech-and-hipaa.md)).

## How SkyPilot runs a deployment

Merit Order runs **one plain SkyPilot cluster per replica** and does the rest itself (decision 56). SkyPilot finds
capacity across the allowed clouds and regions, sets the machine up (image, port, disk, labels), prices it, and
tears it down. There's no SkyServe controller VM: nothing runs that isn't a priced replica.

- **Names.** Replica *n* of backend `<backend>` is cluster `mo-<install id>-<backend>-<n>`. The install id (8 random
  characters, kept in Postgres as `gpu_install_id`; `MERITORDER_INSTALL_ID` sets it) keeps two installs on one
  account out of each other's clusters. Instances carry the labels `meritorder-deployment: <backend>` and
  `meritorder-install: <install id>` where the cloud takes labels (AWS, GCP; not Lambda).
- **Calls.** The controller calls SkyPilot's SDK (`sky.launch`, `sky.down`, `sky.status`) in SkyPilot's own Python
  (`/opt/skypilot` in the `-gpu` image; `MERITORDER_SKY_PYTHON`), or in-process when it's importable. Launches run in the
  background, so a cycle never waits for one.
- **States.** A replica is `PROVISIONING` while SkyPilot launches it, `STARTING` until its gate and vLLM answer, then
  `READY` at `http://<head IP>:<port>/v1`. After a restart the controller wants the same clusters it wanted before.

| When | What the controller does |
|---|---|
| Start or scale up | `sky.launch` per missing cluster, with autodown (`down=True`, `wait_for=jobs`, `idle_minutes_to_autostop=autostop_minutes`) |
| Scale in | Drains the highest-numbered replicas, then `sky.down` ([Scaling in](#scaling-in)) |
| Stop | `sky.down` of every cluster, waited for |
| Every cycle | `sky.status` of this install's clusters, then for each wanted `UP` one: renew the lease, probe `/v1/models`, read `/metrics` |
| A wanted cluster is missing or stuck in `INIT` | Launch it again |
| A cluster is `UP` without autodown | `sky.autostop` with `down=True` again, at most every 10 minutes |
| A cluster is `STOPPED` (Azure or Nebius spot, someone's `sky stop`) | `sky.down`: a stopped machine bills for its disk and can't delete itself |
| A launch fails | Read why, tear down what it made, retry that replica after 10 minutes. All replicas failed: 30-minute cooldown |
| vLLM exits | Read why, tear down at once, relaunch ([When a replica fails](#when-a-replica-fails)) |

### The key

Every replica lets in only callers with its deployment's key: an HMAC of this install's secret and the deployment's
name. The secret is made once and kept in Postgres (`gpu_replica_secret`; `MERITORDER_GPU_KEY` sets it, the same on
every process). Gateways send the key as `Authorization: Bearer` (a backend's own `auth` doesn't apply).

The machine gets only the key's SHA-256, because SkyPilot's API server keeps every launch request, environment
included, in its database. vLLM listens on loopback only, behind the **gate**: a small standard-library Python program,
the only thing on the open port. It checks the key on every path (vLLM's `--api-key` would leave `/metrics` open),
answers 401 without it, then passes the connection through byte for byte. A connection has 5 seconds to show the key,
and at most 256 may be waiting (`MAX_UNVERIFIED`); past that the oldest is dropped, so a flood can't starve the lease
renewal. Rotating the secret changes every key: stop running replicas first.

Traffic to the replicas is plain HTTP: keep gateways and GPUs on a network you trust, or use the SSH tunnel.

### The lease

The controller renews each wanted replica's lease every cycle (`POST /meritorder/lease` with the key). Without a
renewal for `lease_minutes` (15), the gate stops vLLM (SIGTERM, SIGKILL after 30 s) and exits; the task ends, and
SkyPilot's autodown deletes the idle cluster `autostop_minutes` (5) later. All of it runs on the machine, so it holds
when the controller dies, its laptop sleeps, the network drops or `~/.sky` is lost. A replica costs at most about
`lease_minutes + autostop_minutes + 2` minutes (22 by default) after its last renewal.

```mermaid
sequenceDiagram
    participant C as Controller
    participant G as Gate
    participant V as vLLM
    participant S as SkyPilot skylet
    C->>G: POST /meritorder/lease, every cycle
    G-->>C: expires_in 900
    Note over C: dies or loses the network
    Note over G: 15 min without a renewal
    G->>V: SIGTERM, SIGKILL after 30 s
    G-->>S: the task ends
    S->>S: 5 min idle, autostop with down
    Note over S: the cluster is deleted
```

- **Leases come first.** They're renewed at the start of each cycle, before the ledger or settings are read, each
  deployment on its own, so a Postgres outage doesn't cut them. Status calls give up after 60 s (`STATUS_TIMEOUT`);
  when SkyPilot can't be asked, its last list stands in for up to an hour (`STALE_SECONDS`).
- **`wait_for: jobs`**, so an SSH session (the tunnel, someone logged in) doesn't keep a machine alive.
- **The gap.** SkyPilot sets autodown only after the machine is set up and the image pulled. A launch interrupted
  before then can leave a machine without it; the controller relaunches or re-arms it, and the sweep removes the rest,
  if `~/.sky` survived. Keep `~/.sky` on a volume ([SkyPilot's state](#skypilots-state)).
- The controller warns at startup when three missed cycles would outlast the shortest lease.

### When a replica fails

A failed replica's machine is deleted, and its output with it, so the controller reads why first:

- The gate keeps vLLM's last 200 lines in memory, runs `nvidia-smi` once for the driver and GPUs, and reads the image's
  CUDA version. `GET /meritorder/status` (with the key) returns it all. Anything that looks like a key or token is
  `[redacted]`, and request-logger lines are left out.
- When vLLM exits, the gate keeps answering until the controller has read its status, for at most 2 minutes
  (`MERITORDER_LINGER_SECONDS`).
- A replica that was never ready is relaunched after 10 minutes; one that was ready is relaunched at once, unless it's
  the second crash within an hour. When the gate doesn't answer, the controller reads `sky logs --tail 40` instead.
  Reading never holds a teardown up by more than 25 seconds.
- The reason (for example "the NVIDIA driver 535.129.03 (CUDA 12.2 at most) is too old for this image's CUDA 13.0.2")
  shows on the replica, in the controller's log, and as a `replica_failed` entry in the GPU activity log with the last
  40 lines.

### Scaling in

The highest-numbered replicas go, and a serving one isn't torn down under its requests:

1. It's published as `DRAINING`. Gateways send it nothing new within 5 seconds; its sessions move at their next turn.
2. It keeps serving, its lease renewed and billed.
3. It's torn down when nothing is running or waiting on it (checked from 30 seconds after draining started), or after
   `drain_minutes` (15).

A replica wanted again while it drains just serves again. One not yet serving is torn down at once. On Kubernetes a
scale-in patches the replica count, and the removed pod gets `termination_grace_seconds` (120).

### The sweep

Each cycle (except one where Redis had lost a record), the controller lists every SkyPilot cluster named
`mo-<install id>-*` and tears down each one no deployment wants: a renamed or removed backend, a failed teardown, a
launch that finished after a stop. Each is logged and recorded in the GPU activity log (`sweep`). Other installs'
clusters and anything else on the account are never touched. It runs while a SkyPilot deployment is configured or the
last sweep found leftovers, and once at startup.

### Reaching the replicas

Gateways and the controller reach each replica's gate on its open port. Where they can't, the controller opens an
**SSH tunnel** (`ssh -N -L`, with SkyPilot's per-cluster SSH config) and publishes the tunnel's address
(`MERITORDER_TUNNEL_HOST`, default `127.0.0.1`; in Compose, `controller`) as the replica's:

| `ssh_tunnel` | When a replica is tunneled |
|---|---|
| `auto` (default) | Where SkyPilot can't open the port (Vast, Mithril, Slurm; Lambda's `us-south-1`), and after 3 cycles of timeouts to the port |
| `always` | Every replica |
| `never` | None. A deployment that may launch on Vast, Mithril or Slurm is refused |

On Kubernetes and RunPod the port is published elsewhere, so the controller asks SkyPilot (`sky.endpoints`). A tunnel
carries all of a replica's traffic through the controller's host: a fallback, not the way to run a busy fleet. KV
events aren't tunneled.

#### Vast without the tunnel

`serve.vast_direct: true` asks Vast to map the gate's port to a public one, and gateways then call the replica there.

> [!WARNING]
> This is plain HTTP over the public internet. Prompts, replies and the replica's key travel **unencrypted**: anyone on
> the path can read them, and use the key on that deployment's replicas until you rotate the secret. The gate still
> refuses callers without the key, but that doesn't hide the traffic. There is no TLS on a replica; to keep traffic
> encrypted, leave this off and use the tunnel (SSH).

- **When Vast gives no port,** the replica is tunneled as before, after 3 cycles, and the controller logs why. Some
  hosts have no open ports, and SkyPilot can't ask for one that does.
- **It needs `vastai-sdk` 1.0 or later** next to SkyPilot, which the `-gpu` image installs. If you install SkyPilot
  yourself, check: it also accepts 0.2.5, which silently drops the mapping, so every replica ends up tunneled.
- **Refused** with `ssh_tunnel: always`, with `private_network: true`, and so on any `hipaa` backend. `ssh_tunnel: never`
  is still refused on Vast, because a replica may need the tunnel.

SkyPilot itself drops the ports a Vast task asks for (0.14.2 to 0.15.0), so the mapping is passed to Vast's API through
SkyPilot's `create_instance_kwargs`, and the public port is read from Vast. It hasn't run on a real Vast machine yet.

### Which clouds

`serve.clouds` limits where a deployment may launch, and `serve.regions` where in them; each region pairs only with
the clouds whose catalog has these GPUs there, so the launch and the price agree. Empty `clouds`: any cloud `sky check`
enables. The shipped config has two examples, off by default: `gpu-qwen-coder` (H100s: spot on AWS or GCP, or on demand there or on Lambda,
`MERITORDER_SKYPILOT=true`) and `gpu-small` (gpt-oss-20b on one A10 on Lambda, `MERITORDER_SKYPILOT_SMALL=true`).

A replica needs three things from a cloud: SkyPilot runs the vLLM Docker image there, the machine deletes itself when
its task ends ("autodown"), and the controller can reach the gate. SkyPilot 0.14.2, read from its source:

| Cloud (pip extra) | Deletes itself with | Gate port | Spot |
|---|---|---|---|
| AWS (`aws`) | The `skypilot-v1` IAM role (EC2 and S3 full access) | Security group per cluster | Yes, terminated when interrupted |
| GCP (`gcp`) | Your copied gcloud files, else the `skypilot-v1` service account | Firewall rule per cluster | Yes, deleted when preempted |
| Azure (`azure`) | Your copied `az login` token cache | Rule in the cluster's NSG | Yes, but stopped (disk bills) until the controller deletes it |
| Lambda (`lambda`) | Copied account-wide API key | One account-wide rule; `us-south-1` tunneled | No |
| RunPod (`runpod`) | Copied API key | Mapped public port | Yes |
| Nebius (`nebius`) | Copied service-account key | Security group per cluster | Yes, but stopped (disk bills) |
| Kubernetes (`kubernetes`), CoreWeave | SkyPilot's service account in its namespace | LoadBalancer service | Only on spot-labeled nodes |
| Vast (`vast`) | Copied API key | None: tunneled, unless [`vast_direct`](#vast-without-the-tunnel) | Yes |
| Fluidstack (`fluidstack`) | Copied API key | All open | No |
| Paperspace (`paperspace`) | Copied API key | Not managed; tunneled after timeouts | No |
| DigitalOcean (`do`) | Copied API token | All open | No |
| Mithril (`mithril`) | Copied API key | None: always tunneled | Yes |
| Seeweb (`seeweb`) | Copied API key | All open | No |
| Slurm (`slurm`) | No credential; only with Pyxis | None: always tunneled | No |

**Refused when the config loads:** OCI, Cudo, Shadeform, SCP, vSphere and IBM (no Docker images in SkyPilot 0.14.2),
and Hyperbolic, PrimeIntellect, Verda and Yotta (no autodown: a replica whose controller is gone would bill until
someone deleted it). With `clouds` empty, SkyPilot skips them by itself.

> [!WARNING]
> SkyPilot copies the credential files of **every** cloud it finds where the controller runs to **every** machine it
> launches: a Lambda replica gets your AWS keys too. Anyone who gets onto a replica can read them.

So:

- **Give SkyPilot keys of its own** that you can revoke: a separate Lambda, RunPod or Vast key; a Nebius service
  account limited to the project; a DigitalOcean token with droplet scopes only; for Azure, a service principal that
  is Contributor on one subscription (`az login --service-principal`). The controller warns at config load for each key
  it finds that SkyPilot will copy.
- **Keep other clouds' keys off the machines**: mount only the credentials of clouds you launch on, and set
  `remote_identity`:

```yaml
# ~/.sky/config.yaml where the controller runs (or the file SKYPILOT_GLOBAL_CONFIG names)
aws:
  remote_identity: NO_UPLOAD        # AWS machines delete themselves with the skypilot-v1 role; no keys copied anywhere
gcp:
  remote_identity: SERVICE_ACCOUNT  # GCP machines use the skypilot-v1 service account; your gcloud files stay here
# and for a cloud whose credentials are here but you don't launch on, e.g.:
# lambda:
#   remote_identity: NO_UPLOAD
```

Don't set `NO_UPLOAD` or `SERVICE_ACCOUNT` for Azure, Lambda, RunPod, Nebius, Vast, Fluidstack, Paperspace,
DigitalOcean, Mithril or Seeweb if you launch there: their machines need the key to delete themselves.

**Image size.** The `-gpu` image installs SkyPilot with every cloud above (`SKYPILOT_EXTRAS`), about 2 GB, of which
Azure is about 1 GB. `--build-arg SKYPILOT_EXTRAS=aws,gcp,kubernetes,lambda` builds a 0.8 GB one.

Everything in this table was read from SkyPilot 0.14.2's source (`sky/clouds/`, `sky/provision/`, `sky/skylet/`) in
November 2026; none of it has run on every cloud yet.

### Checking it on a real cloud

`scripts/skypilot_check.py` runs a full cycle through a running gateway and controller, on any cloud a replica can run
on (`--cloud`, Lambda by default). It picks the cheapest GPU that holds `gpu-small`'s model, prints the expected cost,
then starts one replica, sends requests pinned to it, checks it refuses calls without the key (and on `/metrics`),
scales to zero, starts again, stops the controller and checks the machine deletes itself within the lease plus
autostop, both in SkyPilot's list and the cloud's own. It needs `--yes-spend`, prints the time and cost at each step,
and always cleans up in a `finally`. Usually 45 to 75 minutes of one machine (about $1 to $1.60 on a Lambda A10). When
a start fails it prints each replica's reason and last 40 lines, and exits 1.

### SkyPilot's state

SkyPilot keeps its state in `~/.sky` of the controller's user (its local API server, SSH keys and its record of the
clusters) and reads cloud credentials from the usual places. Losing `~/.sky` doesn't leave a GPU running for long, but
keep it on a volume so the controller sees and stops its clusters at once:

- **Compose:** mount `~/.sky` (the `sky-state` volume) and the credentials into the `controller` service (commented out
  in `compose.yaml`).
- **Helm:** `controller.skypilot` gives the controller a writable home and mounts credential Secrets in it.

Details: [deployment](deployment.md).

## Cold starts

The first real start (one A10 on Lambda, gpt-oss-20b) took about **11 minutes**: about 8 to boot the machine, set it
up and pull the ~10 GB image, and about 3 to download ~13 GB of weights and load them. Those minutes bill without
serving, which is why [the break-even test](#the-break-even-test) counts them.

### What a start is made of

Every SkyPilot start is timed in phases: the controller marks the launch request and its return, and the gate marks
the rest (`startup` in `/meritorder/status` and every lease reply).

The phases: machine boots, image pull, SkyPilot setup, task start, GPU check, weights download, weights load
(vLLM's `Time spent downloading weights` and `Model loading took` lines), engine start (profiling, compile, CUDA
graphs, KV cache) and the first ready probe (up to one cycle).

A mark that isn't known merges its phase into the next. At first ready, the controller writes a `replica_ready` entry
to the GPU activity log and adds the total to the deployment's rolling average (`cold_start`: the last 10 starts),
which the break-even uses. On Kubernetes the start is timed as a whole. The GPUs page shows each replica's start
("started in 11.2 min", phases on hover).

### Faster starts

Savings are estimates for the Lambda A10 run, not yet measured.

| Change | On by default | Expected saving | Trade-off |
|---|---|---|---|
| Xet high-performance downloads (`HF_XET_HIGH_PERFORMANCE=1`) | Yes | None over vLLM 0.32's own default; keeps it for other images | Uses every core and the whole link |
| `serve.load_format: runai_streamer` or `fastsafetensors` | No (`auto`) | Perhaps 10 to 60 s of the load for 13 GB; more for large models | Not checked with every quantization |
| `serve.weights_cache: volume` | No | Most of the download after the first start, and part of the engine start | Kubernetes and RunPod only; bills monthly |
| A copy of the image near the GPUs (`SKYPILOT_DOCKER_*`) | No | Part of the pull | You keep the copy current |
| Pre-baked machine images | Not built | The whole pull, and the download if weights are baked in | One image per model, region and cloud |

- **Load formats.** Both are in vLLM v0.32.0's image. Both still download the repo first, so they shorten the load,
  not the download. `runai_streamer` takes `--model-loader-extra-config '{"concurrency":16}'` in `vllm_args`. Try one
  with `scripts/skypilot_check.py` before leaving it on.
- **The image pull.** SkyPilot runs a plain `docker pull` on every launch. With `SKYPILOT_DOCKER_USERNAME`,
  `SKYPILOT_DOCKER_PASSWORD` and `SKYPILOT_DOCKER_SERVER` set where the controller runs, the machine logs in to your
  registry first: copy the image to ECR or Artifact Registry in the GPUs' region and point `serve.image` at it (for ECR
  the password may be empty: the IAM role logs in). Lambda and other GPU clouds have no registry next to the GPUs.

### The weights cache volume

`serve.weights_cache: volume` keeps the Hugging Face cache, and vLLM's compile cache (`VLLM_CACHE_ROOT`), on a SkyPilot
volume where the GPUs run. The first start fills it; later starts skip the download.

```yaml
    serve:
      provisioner: skypilot
      clouds: [runpod]
      regions: [CA]                            # optional; must be the volume's region if set
      weights_cache: volume
      weights_cache_infra: runpod/CA/CA-MTL-1  # runpod/<region>/<data center>, or kubernetes[/<context>]
      weights_cache_gb: 50                     # the weights and some room: you pay for every GB a month
      weights_cache_usd_per_gb_month: null     # null: RunPod's published price; set it for a Kubernetes PVC
```

- **Where.** SkyPilot 0.14.2 has volumes on **Kubernetes** (a PVC; `ReadWriteMany` when `max_replicas` is above 1, so
  your storage class must allow it) and **RunPod** (a network volume in one data center, at least 10 GB). Anywhere
  else, or with `clouds`/`regions` that let a replica run away from its volume, the config is refused.
- **How.** The volume is `mo-<install id>-<deployment>-hf`, made with `sky.volumes.apply` before the first launch and
  mounted at `/mnt/meritorder-cache`.
- **Cost.** It bills every hour it exists. RunPod: $0.07 a GB a month for the first TB, $0.05 beyond (50 GB is about
  $3.50). A PVC costs what your storage class does, unknown unless `weights_cache_usd_per_gb_month` says. Known costs
  count in GPU spend and the GPU budget (not the burn rate or fleet caps).
- **Cleanup is yours.** Nothing deletes a volume by itself: not the sweep, a teardown, or removing the deployment.

```bash
meritorder gpu volumes                                  # this install's volumes, what they cost, what uses them
meritorder gpu volumes delete mo-ab12cd34-gpu-small-hf --yes
```

Deleting is refused while a replica uses the volume, and recorded in the GPU activity log (`volume_deleted`).

## Kubernetes

Teams with GPUs in their own cluster can have the controller run vLLM there (`provisioner: kubernetes`), through KServe
or llm-d, with the same break-even test, controls, safeguards, activity log and cost accounting as SkyPilot.

| | KServe (`api: kserve`, default) | llm-d (`api: llm-d`) |
|---|---|---|
| Merit Order creates | An `InferenceService` (`serving.kserve.io/v1beta1`) in Standard mode, autoscaler off (`serving.kserve.io/autoscalerClass: none`), `minReplicas` = `maxReplicas` | A `Deployment` of vLLM pods with your `InferencePool`'s labels and target port |
| You install first | KServe in Standard mode (no Knative) | llm-d's router: a Gateway, the `InferencePool` (`inference.networking.k8s.io/v1`; `v1alpha2` for older llm-d) and its endpoint picker |
| Which replica gets a request | The gateway, keeping a session on the pod with its cache (gateways in the cluster), else KServe's Service | llm-d's endpoint picker. Gateway affinity off unless `replica_affinity: true` |
| Endpoint | `endpoint:`, else `status.address.url` + `/v1` | `endpoint:` (required): the Gateway's `/v1` URL |
| Stop | The InferenceService is deleted | The Deployment is deleted; router and pool stay |

```yaml
kubernetes:                          # the cluster
  namespace: gpus                    # blank: MERITORDER_GPU_NAMESPACE (the Helm chart sets it), else the controller's own
  node_types:                        # a cluster has no price catalog: what one node costs you an hour (example rates)
    a3-highgpu-8g: {usd_per_hour: 88.0, gpus: 8, spot_usd_per_hour: 30.0}
    g6.12xlarge: {usd_per_hour: 4.60, gpus: 4}

backends:
  gpu-qwen-k8s:
    kind: self_hosted
    format: openai
    gpu_cost_per_hour: 44.0          # only when the node type has no price
    capacity_tokens_per_second: 4000
    serve:
      provisioner: kubernetes
      model: qwen3-coder-next
      accelerators: "H100:4"
      image: vllm/vllm-openai:v0.32.0-cu129
      vllm_args: "--max-model-len 262144"
      max_replicas: 4
      kubernetes:
        api: kserve                  # or llm-d, with inference_pool and endpoint
        node_type: a3-highgpu-8g     # a nodeSelector on kubernetes.node_type_label (node.kubernetes.io/instance-type), and the price
        hf_token_secret: hf-token    # a Secret in the namespace with an HF_TOKEN key, for gated models
        cpu: "90"                    # what one replica may use on its node: required for KServe
        memory: 900Gi
        cache_pvc: hf-cache          # optional
        # Also: namespace, node_selector, tolerations, labels, annotations, endpoint, gpu_resource.
        # llm-d: inference_pool: qwen-pool, endpoint: http://llm-d-gateway.gpus.svc.cluster.local/v1
```

- **Pods.** Each asks for the GPU count in `accelerators` (`H100:4` is `nvidia.com/gpu: 4`; `gpu_resource:
  amd.com/gpu` for AMD), tolerates its taint, gets `/dev/shm`, a Hugging Face cache (`cache_pvc`, else an emptyDir that
  downloads again every start) and a readiness probe on `/health`. `cpu` and `memory` become requests and limits.
  **KServe needs both**: without them it applies 1 CPU and 2 GiB, too little for vLLM, so the config is refused.
- **Reachability.** The endpoint must be reachable from the gateways and controller; from outside the cluster, set
  `endpoint:`. For an older KServe that calls Standard mode RawDeployment, set
  `annotations: {serving.kserve.io/deploymentMode: RawDeployment}`.
- **Prices.** A replica pays its share of its node: four GPUs of an $88 eight-GPU node cost $44 an hour (the spot rate
  with `use_spot`). While running, each pod is priced for the node it landed on, spot when the node has a spot label
  (Karpenter, EKS, GKE, AKS); that needs `controller.kubernetes.readNodes` in the Helm chart. With no priced node type,
  `gpu_cost_per_hour` is the price; with neither, the config is refused.
- **Utilization** is read from each ready pod's `/metrics` directly, not through the Service.
- **The API** is called over plain HTTPS: the service account in the cluster, or a kubeconfig in development
  (`kubernetes.kubeconfig`, `KUBECONFIG` or `~/.kube/config`, with `kubernetes.context`; tokens, client certificates or
  exec plugins). Setup and permissions: [deployment](deployment.md).

| What Kubernetes reports | What the controller does |
|---|---|
| A pod waits for a node (`Unschedulable`) | Waits: an autoscaler may add one. The 45-minute timeout still applies |
| Pods can't be created (`ReplicaFailure`: quota, PodSecurity, a webhook) | Fails: deletes it, 30-minute cooldown |
| The image can't be pulled (not found, unauthorized) | Fails; a pull error that may pass waits |
| `CreateContainerConfigError` (a missing HF token Secret) | Fails |
| vLLM crash-loops 3 times | Fails |
| The API doesn't answer or refuses | Answering replicas stay warm; a start waits. No credentials or permission and nothing answering: fails |
| The resource was deleted by someone else | Fails: traffic moves to APIs, 30-minute cooldown |
| The resource exists (a restart mid-run) | Replaced with the current spec, unless another install's label is on it: then the start fails |
| A stop | Deletes the resource and waits for its pods (grace period plus 60 s at most). Pods still there: retried next cycle, still billed |

**Stopping and the sweep.** A deployment switched off, removed, renamed or moved while it runs is stopped as soon as
the config loads. Every cycle while a Kubernetes deployment is configured, the controller also deletes InferenceServices
and Deployments in its GPU namespaces labeled `app.kubernetes.io/managed-by: meritorder` and
`meritorder.dev/install: <install id>` that no running deployment owns, recording each as `sweep`. Other installs'
resources, and anything KServe made, are left alone.

**Draining** is the gateways' job, as on SkyPilot: no new sessions while warm ones finish; then the resource is deleted.

#### KV events on Kubernetes

A pod has no gate. With `kv_events: true`, vLLM publishes on `kv_events_port` (5557) of every pod, on a ZeroMQ socket
without authentication, and the events carry the token ids of every prompt with its session. So the config is refused
until `kv_events_private_network: true` says the port is limited to the controller. A policy like this does it, on a
network plugin that enforces NetworkPolicies:

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: meritorder-kv-events, namespace: gpus}        # the GPU namespace
spec:
  podSelector: {matchLabels: {app.kubernetes.io/managed-by: meritorder, app.kubernetes.io/component: gpu}}
  policyTypes: [Ingress]
  ingress:
    - ports: [{port: 8000, protocol: TCP}]                       # vLLM's API: as open as before
    - ports: [{port: 5557, protocol: TCP}]                       # KV events: the controller only
      from:
        - namespaceSelector: {matchLabels: {kubernetes.io/metadata.name: meritorder}}
          podSelector: {matchLabels: {app.kubernetes.io/component: controller}}
```

Use the port your pods listen on (the InferencePool's target port behind llm-d). A controller outside the cluster
needs an `ipBlock` instead.

### Checked on kind

`scripts/kind/` runs the provisioner on a local kind cluster (Kubernetes 1.36.1, KServe 0.21.0, the InferencePool CRD
from Gateway API Inference Extension 1.6.2, Merit Order from its Helm chart), with eight fake `nvidia.com/gpu` and
`scripts/fake_vllm.py` standing in for vLLM. Setup: [deployment](deployment.md).

It verified KServe and llm-d resources, scaling, draining, stopping, per-pod prices from node labels, every failure in
the table above, and the chart's Role and NetworkPolicies. Real vLLM, GPU nodes, llm-d's router, KV events and cloud
CNIs still need a real cluster ([status](../reference/status.md)).

## Controls and safeguards

The console's **GPUs** page shows, per deployment: where each replica runs (cloud, region, zone, instance, spot or
on-demand; on Kubernetes the node), its uptime, load and sessions, its burn rate and costs this run and month, what
demand would pay at API prices, and why the controller is doing what it does. An activity log records every state
change, scale and admin action with who did it, every failed replica with its last output, and every swept cluster.

| Control | Effect |
|---|---|
| **Stop** (drain first) | No new sessions; warm ones finish for up to `drain_minutes`, then the replicas go. Skips the hold time |
| **Stop now** | Replicas go at once; their sessions continue on APIs |
| **Pin N replicas** | Runs N (up to `max_replicas`) regardless of demand, skipping the wait and any cooldown. If the start fails, the pin ends and the deployment cools down for 30 minutes. Pin again to retry |
| **Back to automatic** | Demand decides again |
| **Stop all GPUs** | Every deployment stops (at once or after draining) and none start until someone resumes the fleet |

Stops and pins can expire after a set number of hours (up to 90 days) and carry a reason. Gateways stop routing to a
stopped deployment within seconds. For a static server, Merit Order can only stop sending it traffic.

Organization safeguards apply on top, pins included: a monthly GPU budget, a fleet burn-rate cap and a replica cap
([access and budgets](access-and-budgets.md)). The burn-rate cap counts each replica at what it really burns when
that's more than expected.

If the controller stops while GPUs are up, the console flags it. SkyPilot replicas then stop when their lease runs
out; Kubernetes ones stay until the controller is back.

### What GPUs cost

Before a launch, a replica is priced at the cheapest catalog offer in its allowed places; while running, at its actual
cloud, region, instance and spot or on-demand price; on Kubernetes, at your node-type rates. `gpu_cost_per_hour` is only
a fallback (static servers, an unpriced node type, no SkyPilot where the controller runs). Cost accrues every cycle from
the start of provisioning until the replicas are down (`gpu_usage`, per hour), gaps in the controller's cycles
included.

Teams are charged for self-hosted tokens at the live price; the organization's spend counts the GPU time instead, idle
and starting included, so an idle GPU shows as a loss (decision 64). These are **list prices**: no discounts, credits,
disks or egress. Reports → Bills compares SkyPilot GPU cost with what AWS, Google Cloud and Azure billed for instances
tagged `meritorder-deployment` ([reporting](reporting.md)).

## Overflow

```mermaid
flowchart LR
    REQ["New session"] --> H{"GPU pool<br/>has headroom?"}
    H -- "yes" --> SELF["Self-hosted replica"]
    H -- "no" --> API{"Another route?"}
    API -- "yes" --> SPILL["Same model via API"]
    API -- "no" --> Q["Waits in vLLM,<br/>up to max_waiting, then 503"]
    SPILL -.-> SIG["Controller sees the demand<br/>and adds replicas"]
```

Up to 60% load (`routing.shadow_knee`) a self-hosted token is priced at 2% of its route's price
(`routing.shadow_floor`). Above that the price rises toward the full price, so new sessions drift to APIs before the
GPU is full. At 100% nothing new goes there while another route can take it. A saturated GPU that's a model's only
route still takes requests, which wait in vLLM until `max_waiting` (32) per replica are waiting. Set
`max_concurrency` so gateways see saturation within seconds. Details: [How it decides](../reference/how-it-decides.md).

## Schedules

![One weekday of demand: between 07:00 and 19:00 a scheduled GPU replica carries traffic up to its capacity at a flat cost, the peaks above it overflow to the API, and outside those hours the API takes everything.](../img/gpus-schedule.svg)

`serve.schedule` keeps replicas warm by the clock: the baseload on your GPU, the peaks on the API.

```yaml
    serve:
      schedule:
        - {tz: America/New_York, weekdays: mon-fri, hours: "07:00-19:00", min_replicas: 1}
        - {tz: America/New_York, weekdays: sat, hours: "09:00-13:00", min_replicas: 1}
      holidays: [2026-12-25, 2027-01-01]   # no window opens on these dates (in each window's timezone)
      schedule_outside: demand             # demand (default): the break-even test decides; off: no GPU at all
```

| Setting | Default | What it does |
|---|---|---|
| `tz` | `UTC` | IANA timezone. Edges follow its daylight-saving changes (07:00 is 07:00 local all year) |
| `weekdays` | `mon-fri` | `mon-fri`, `sat-sun`, `fri-mon` (wraps), `mon,wed,fri`, `daily` or a list |
| `hours` | `09:00-17:00` | `HH:MM-HH:MM`; an end before the start runs past midnight; `24:00` is midnight |
| `min_replicas` | 1 | Replicas kept warm in the window (at most `max_replicas`) |
| `holidays` | none | Dates on which no window opens |
| `schedule_outside` | `demand` | `demand`: the break-even test decides. `off`: no GPU (an admin pin still starts one) |

- **Inside a window** the deployment runs at least `min_replicas` whatever the demand, started without the usual
  wait. Demand can add more, up to `max_replicas`.
- **Warm-up.** A window counts from the expected cold start before it opens, so replicas are ready at 07:00.
- **After a window** its replicas go the way demand going away does: after `scale_up_after_minutes` and
  `hold_minutes`, with drain (with `off`, drained at once).
- `schedule_outside: off` can't be combined with `min_replicas` above 0.

The deployment's record has `schedule` (replicas kept warm now, time left, the next change), shown on the GPUs page's
"Schedule" line. Inside a window, its remaining time is the horizon the [spot math](#spot-math) uses.

## Spot math

With `use_spot: true` on SkyPilot, each replica about to start goes on **spot**, **on-demand**, or **nowhere** (the APIs
keep the traffic), by what it's expected to save over its expected life against what its start costs (`spot.py`):

```
gain = (value − cost) · e^(−λc) (1 − e^(−λH)) / λ  −  cost · (1 − e^(−λc)) / λ

cost   = price × (1 + margin)                          an hour
value  = API $/h of the traffic this replica would take, capped by its capacity at target_utilization
λ      = preemptions an hour (0 for on-demand)
c      = the expected cold start, in hours
H      = the demand horizon: what's left of the schedule window, else hold_minutes
```

`e^(−λc)` is the chance it gets through its start; `(1 − e^(−λH))/λ` is the time it's then expected to serve
(E[min(T, H)]); the last term is what it pays while starting. With λ = 0 (on-demand) it reduces to
`(value − cost) × H − cost × c`, which is the break-even test's start rule. Start when gain > 0; the code also reports
`breakeven = start_cost / (value − cost)`, the minutes of service it needs to pay for its start.

**Worked example.** Whisper on one AWS L4 at $0.35 an hour spot or $0.80 on-demand, margin 0.2, traffic worth
$1.80 an hour, a 12-minute cold start (c = 0.2 h), 718 minutes of the window left (H = 11.97 h), λ = 0.00095 (AWS):

| | Spot | On-demand |
|---|---|---|
| cost | 0.35 × 1.2 = $0.42/h | 0.80 × 1.2 = $0.96/h |
| value − cost | $1.38/h | $0.84/h |
| expected life | 0.99981 × 11.90 h = 714 min | 718 min |
| start cost | 0.42 × 0.19998 = $0.08 | 0.96 × 0.2 = $0.19 |
| **gain** | 1.38 × 11.90 − 0.08 = **$16.33** | 0.84 × 11.97 − 0.19 = **$9.86** |

Spot wins. The deployment's reason, in the activity log and on the GPUs page, spells out the same numbers.

**Which one.** Spot when its gain is positive and higher than on-demand's; on-demand when that pays more and
`on_demand_fallback` is on (default); else the APIs. A replica a schedule or `min_replicas` requires starts anyway, on
the cheaper hour of service: spot price plus λ × its start cost, against on-demand.

**λ, preemptions an hour.** `serve.spot_interruption_per_hour` when set, else each cloud's published figure:

| Cloud | What's published | λ used |
|---|---|---|
| AWS | [Spot Instance Advisor](https://aws.amazon.com/ec2/spot/instance-advisor/) monthly interruption bands; the g6 and g5 GPU types were in >20% (December 12, 2026) | >20% a month taken as 50%: −ln(0.5) / 730 h ≈ 0.00095 |
| Azure | [Eviction rate](https://learn.microsoft.com/azure/virtual-machines/spot-vms) per size and region, per hour, in bands 0-5% … 20+% | 0.05 |
| GCP | No rate published | One a day, 1/24 |
| Others | Nothing published | 0.05 |

The controller then counts its own spot hours and preemptions per cloud (`spot_exposure` in the record, `preempted` in
the activity log) and updates the rate as a Gamma-Poisson mean, both counts halved every 14 days:

```
λ = (λ_published × 48 + preemptions seen) / (48 + spot hours seen)
```

The published figure counts as 48 spot hours of evidence; a week of your own running outweighs it.

**After a preemption.** SkyPilot sees it at the next status, sets that (cloud, region) aside for 60 minutes, and the
controller reruns the math in the same cycle with the new λ: spot again elsewhere in the allowed list, on-demand, or
not at all (when no replica is left, the APIs take the traffic). A STOPPED or INIT cluster (Azure, Nebius) is torn down
first. The set-aside region is used again after an hour, or at once when it's the only place left.

The math is in the deployment's record (`spot`), its reason, the activity log and the GPUs page's "Spot math" line.

### Other GPU types

On SkyPilot, `accelerators` can list several GPU types with the same count: `["L4:1", "A10G:1", "L40S:1"]`. The first
is the one `capacity_*` is measured on; `capacity_factors` says what each other type carries against it, by GPU name
(`{A10G: 0.8, L40S: 2.0}`; unnamed counts 1).

- Each type gets its own spot and on-demand offer and value (its load divided by its factor); the option that saves
  the most wins. The record's `spot` has `accelerator`, `ranking` and `options`.
- The launch gives SkyPilot `ordered` candidates: the chosen type first, then the others that pay, each in its places.
- Replicas are counted in the chosen type. Kubernetes and static deployments take one type.

## Transcription on GPUs

A deployment can serve a speech-to-text model (Whisper, Voxtral, Qwen3-ASR on vLLM) as well as a chat model:
`serve.model` names a `kind: transcription` model, and its routes list the deployment next to the APIs it overflows
to. The controller sizes it in audio, not tokens (`capacity_audio_seconds_per_second`, default 60, and
`capacity_streams`, default 32) and values that audio at the overflow API's per-second price. A speech model with no
`image` gets `vllm/vllm-openai:v0.32.0`, which can decode audio.

The full setup, from HIPAA backends to a scheduled Whisper on spot L4s: [Speech and HIPAA](speech-and-hipaa.md).

## HIPAA on self-hosted GPUs

A self-hosted backend counts for a HIPAA team only with `hipaa: true`, and the config is refused unless the path to
its replicas stays private: SkyPilot on AWS only, with `ssh_tunnel: always` or `private_network: true`, and encrypted
disks checked before each launch; Kubernetes with `private_network: true`; static servers over `https://` or
`private_network: true`. The rules and what you sign: [Speech and HIPAA](speech-and-hipaa.md#hipaa-on-self-hosted-gpus).

## Inside the GPU pool

- **Continuous batching** is the engine's job (vLLM, SGLang). The gateway sends concurrently and never serializes
  requests per replica.
- **Replica choice** is the gateway's when it can address the replicas: a session goes back to the replica holding its
  KV cache unless that replica is gone, full, draining, or busy enough that rebuilding the cache elsewhere costs less.
  Otherwise (or with `replica_affinity: false`) KServe's Service or your load balancer picks. SkyPilot has none: the
  gateway always picks. On Kubernetes the gateway addresses pods directly, so it must run in the cluster. Behind llm-d,
  affinity is off unless set.
- **Eviction** is seen in vLLM's KV events (`kv_events: true`) or estimated from each replica's KV-cache metrics. On
  SkyPilot the gate relays the events to the controller with the deployment's key; no port is opened. Details:
  [caching and sessions](caching-and-sessions.md).
- **Priority scheduling**: free-upgrade requests go to vLLM with `priority: 10` (lower runs first), so traffic at its
  own floor goes ahead.
- **The vLLM command** is the same on SkyPilot and Kubernetes: `vllm serve <hf_id> --host 0.0.0.0 --port 8000` (on
  SkyPilot `--host 127.0.0.1 --port 8001` behind the gate; behind llm-d the pool's target port) `--served-model-name
  <the route's model id> --tensor-parallel-size <GPUs> --enable-prefix-caching --scheduling-policy priority
  --enable-prompt-tokens-details`, plus `--kv-events-config` with `kv_events` and `--load-format`, then `vllm_args`. A
  speech model gets none of the three chat flags.
- **Engine knobs** go in `vllm_args` (`--max-model-len`, `--max-num-seqs`, `--max-num-batched-tokens`, speculative
  decoding).

## Related

- [Speech and HIPAA](speech-and-hipaa.md): medical transcription on your GPUs and BAA-covered APIs
- [How it decides](../reference/how-it-decides.md): every GPU rule and threshold
- [Deployment](deployment.md): SkyPilot credentials, the `-gpu` image, Kubernetes permissions
- [Access and budgets](access-and-budgets.md): GPU budgets and fleet caps
