# Deployment

Merit Order runs from one container image under Docker Compose or Kubernetes (Helm). Start on Compose on one machine,
move to the chart when you need several gateways, rolling upgrades and managed Postgres and Redis.

![One machine running Docker Compose: harnesses call the gateway, which shares Postgres and Redis with the worker, and calls API backends and GPUs](../img/deployment-single-vm.svg)

To try it on your laptop in five minutes, follow the [quickstart](../quickstart.md). For one recommended path with a check at
each step: [one server](setup-one-server.md) or [Azure](setup-azure.md). This page is the reference for operators.

## Two ways to run it

| | Docker Compose | Kubernetes (Helm) |
|---|---|---|
| **For** | Trying it out, small teams, a single VM | Production at organizations with real spend |
| **Setup** | `docker compose up`, minutes | A cluster and Helm |
| **Availability** | One machine | Several gateways, restarts, rolling upgrades |
| **Scaling** | Manual | Gateway autoscales on CPU |
| **Postgres / Redis** | Containers in the compose file | Usually managed services (Redis 6.2 or newer) |
| **Secrets** | `.env` | A Secret, ideally synced by External Secrets ([Secrets](#secrets)) |

Both run Merit Order the same way:

- **Config** is environment variables plus one YAML file. Health checks are `/healthz` and `/readyz`. Logs go to stdout.
- **Migrations are a command**, `meritorder migrate`: a one-off service in Compose, a pre-install/pre-upgrade hook in
  Helm. Two runs at once are safe: each migration takes an advisory lock and checks again whether it was applied. A
  migration waits at most 10 seconds for a table's lock (`MERITORDER_MIGRATE_LOCK_SECONDS`), tries six times, then fails
  with nothing changed, to be run again.
- **CI checks both**: a Compose smoke test, and a Helm lint plus kubeconform. Nomad, ECS and Swarm aren't supported.

## Containers

One image runs every process; the command picks which. Two variants add heavy extras: `-gpu` adds SkyPilot for the
controller, `-compressor` adds torch and llmlingua. Compose builds all three from the repo (`meritorder:dev`,
`meritorder:gpu`, `meritorder:compressor`; `MERITORDER_IMAGE` renames them).

**Published images.** The release workflow runs on a pushed `v*` tag. Tag `v0.1.0` published
`ghcr.io/therick/meritorder:0.1.0`, `:0.1.0-gpu` and `:0.1.0-compressor`, and moved `:latest`, `:latest-gpu` and
`:latest-compressor`. The chart's default tag is its `appVersion`, `0.1.0`. 0.1.0 is a pre-release and lacks what
the [changelog](../../CHANGELOG.md#unreleased) lists as unreleased, parts of this page included. For those, build from `main`
(Compose does) and push to your own registry for Kubernetes.

| Service | Command | Required? |
|---|---|---|
| gateway | `meritorder serve`: the APIs, console at `/ui/`, reports, admin, SCIM | Yes |
| worker | `meritorder worker`: rollups, alerts, live prices, quality scores, bills, eval runs, batches, retention | Yes, for reports, alerts and live prices |
| migrate | `meritorder migrate`, once per upgrade | Yes |
| postgres | People, keys, config versions, prices, scores, ledger, GPU cost, eval runs | Yes |
| redis | Sessions, counters, GPU state, live feed, alerts | Yes |
| controller (profile `gpu`) | `meritorder controller` on the `-gpu` image | Only for the GPU tier |
| compressor (profile `compressor`) | `meritorder compressor` on the `-compressor` image, port 8090 | Only for `compression.model` |
| embedder (profile `embedder`) | `meritorder embedder`, port 8091: Model2Vec embeddings on CPU | No |
| clickhouse (profile `clickhouse`) | A copy of the ledger for long-range reports ([reporting](reporting.md)) | No |
| caddy (profile `tls`) | HTTPS for single-machine installs | No |

What the worker does, and when, is in [architecture](../reference/architecture.md). The `-gpu` image carries SkyPilot
0.14.2 (`--build-arg SKYPILOT=<version>`) in its own environment, with the extras of every cloud a replica can run on
(`SKYPILOT_EXTRAS`, about 2.0 GB, half of it Azure's CLI) plus ssh and rsync. GPUs on Kubernetes alone don't need it.
In Compose every service but the compressor is built with SkyPilot (`SKYPILOT_VERSION`, default 0.14.2; empty leaves it
out), so the gateway prices GPUs for the console's break-even itself, with the smaller `aws,gcp,kubernetes,lambda`
extras. In the chart only the controller has it, and it publishes those prices.

### Redis

- **6.2 or newer.** The gateways use `GETEX`. An older server answers it with an error. Compose runs Redis 7.
- **A worker needs it.** Alerts live in Redis, and the console reads them there. A worker
  without `MERITORDER_REDIS_URL` sends alerts to the log and the webhook only. Compose and the chart set it.
- **Nothing on disk.** Compose starts it with `--save "" --appendonly no`. The ledger in Postgres is the source of
  truth: an empty Redis seeds each spend counter from the ledger. A Redis restored from an old snapshot has counters
  that are behind, and people over budget get through until the worker's check corrects them (about two minutes). With a
  managed Redis, turn snapshots and AOF off, or accept those two minutes.
- **GPU state survives a flush.** The controller keeps it in Postgres too, publishes it again on its next cycle, and the
  gateways route to the GPUs again within a minute ([GPUs](gpus.md)).

`MemoryState` (no `MERITORDER_REDIS_URL`) is for development and a single gateway. It never evicts, so its memory grows
until the process restarts.

### The compressor and the embedder

Both load a model and serve it to the gateways; neither gets provider keys or the database address.

```bash
# first in .env: MERITORDER_COMPRESSOR_KEY=<random>, MERITORDER_COMPRESSOR_URL=http://compressor:8090
docker compose --profile compressor up -d
# first in .env: MERITORDER_EMBEDDER_KEY=<random>, MERITORDER_EMBEDDER=true
docker compose --profile embedder up -d
docker compose up -d gateway worker           # they read .env when they start
```

| Variable | What it does |
|---|---|
| `MERITORDER_COMPRESSOR_URL` | Where gateways reach it. Every process reads it: a team can't turn on model-based compression without it |
| `MERITORDER_COMPRESSOR_KEY`, `MERITORDER_EMBEDDER_KEY` | A shared secret (any long random string). Required unless the service listens on `127.0.0.1` only |
| `MERITORDER_COMPRESSOR_MODEL` | Default XLM-RoBERTa large (`microsoft/llmlingua-2-xlm-roberta-large-meetingbank`). Gateways ask for the same one |
| `MERITORDER_COMPRESSOR_DEVICE`, `MERITORDER_COMPRESSOR_THREADS` | `auto` (a GPU when there is one); threads default to the container's CPU limit |
| `MERITORDER_EMBEDDER_MODELS` | Default `minishlab/potion-base-32M` (129 MB) |
| `MERITORDER_COMPRESSOR_REVISION`, `MERITORDER_EMBEDDER_REVISION` | A Hugging Face commit. Empty: the commit the service pins. `main` follows the repository |
| `MERITORDER_COMPRESSOR_MAX_BODY_BYTES`, `_MAX_TEXTS`, `_MAX_CHARS` | 32 MB, 4,096 texts, 8 million characters per request; past that, 413 and the results go uncompressed |

Each service gets only its own key and `HF_TOKEN` from `.env` or the chart's Secret. Models download on first start into
the `hf-cache` volume (2.2 GB for XLM-RoBERTa large, 0.7 GB for multilingual BERT). The compressor handles one request at
a time and needs 4–5 GiB at its largest batch. On a CPU, XLM-RoBERTa large takes about half a second per 512-token
chunk, so most results miss the 1-second deadline: use multilingual BERT on CPUs, or a GPU
([measured](caching-and-sessions.md#measured-on-the-published-models)). Outside Docker: `uv sync --extra compressor`,
then `uv run meritorder compressor --model … --device cuda`.

## Compose: turning on more

```bash
docker compose -f compose.yaml -f compose.aws.yaml up -d   # your ~/.aws profile (SSO too) for Bedrock
docker compose --profile gpu up -d                         # the GPU capacity controller
docker compose --profile tls up -d                         # Caddy for HTTPS (MERITORDER_DOMAIN)
docker compose --profile clickhouse up -d                  # ClickHouse for very large ledgers
```

`docker compose up -d` alone starts postgres, redis, migrate (once), gateway and worker.

| To add | Set in `.env` |
|---|---|
| ClickHouse | `MERITORDER_CLICKHOUSE_URL=http://clickhouse:8123`, then `docker compose exec worker meritorder clickhouse backfill`. User and password `meritorder` unless `MERITORDER_CLICKHOUSE_USER`/`_PASSWORD` |
| Entra sign-in | `MERITORDER_OIDC_ISSUER`, `MERITORDER_OIDC_CLIENT_ID` |
| Google sign-in | Also `MERITORDER_OIDC_CLIENT_SECRET`, `MERITORDER_OIDC_HOSTED_DOMAINS`; groups: `MERITORDER_GOOGLE_GROUPS=true`, `MERITORDER_GOOGLE_GROUPS_CREDENTIALS` ([access](access-and-budgets.md#google-groups)) |
| Vertex AI | `GOOGLE_CLOUD_PROJECT`, `GOOGLE_APPLICATION_CREDENTIALS` (absolute path; mounted read-only at `/run/secrets/google-credentials.json`). `MERITORDER_VERTEX=false` turns it off; `MERITORDER_VERTEX_GEMINI_NATIVE=true` adds `vertex-gemini-native` |
| The Gemini API | `GEMINI_API_KEY` |
| Several copies on one machine | A distinct `COMPOSE_PROJECT_NAME`, `MERITORDER_IMAGE` and `MERITORDER_PORT` each, or the builds replace each other's images |

## Topology: production

![Production on Kubernetes: a load balancer in front of several stateless gateways, which share managed Postgres and Redis with the worker and one active GPU controller; ClickHouse, the compressor and the embedder are optional](../img/deployment-production.svg)

- **Gateways are stateless.** Scale them on CPU (HPA, 2 to 10 pods by default). A stopped pod lets its streams finish
  ([Stopping a gateway](#stopping-a-gateway)).
- **One controller is active**, by Postgres advisory lock; extra replicas stand by.
- **ClickHouse is optional** (`reporting.clickhouse.url`): ClickHouse Cloud or your own; the chart doesn't run it.

CI renders the chart and validates it with kubeconform on every change, and it has been installed on a local kind
cluster. Managed clusters (EKS, GKE, AKS) and External Secrets, Reloader and workload identity in a real cluster are
not yet checked: see [status](../reference/status.md).

**On AWS**, [`deploy/aws/production`](../../deploy/aws/production/README.md) is Terraform for all of it: EKS in Auto
Mode, RDS for PostgreSQL, ElastiCache for Valkey, Secrets Manager through External Secrets, Pod Identity for Bedrock, an
ALB with ACM and Route 53, and the chart. About $410–540 a month at idle. It's a draft that no one has applied yet.

**On Azure**, there's a [values file and a section below](#azure-aks), and no Terraform.

Running it once it's up (alerts, backups, upgrades, what to do when something fails): [Operations](operations.md).

## Azure (AKS)

[`deploy/azure/values.yaml`](../../deploy/azure/values.yaml) is a values file to copy.

> [!WARNING]
> **Not yet run on a real AKS cluster.** The chart renders and validates with this file. The Azure facts are from
> Microsoft's documentation, read on January 2, 2027. Try it in a test subscription first.

| Piece | Choose | Why |
|---|---|---|
| **Postgres** | Azure Database for PostgreSQL, flexible server, zone-redundant, General Purpose or larger | [A failover takes 60 to 120 seconds](https://learn.microsoft.com/en-us/azure/postgresql/high-availability/concepts-high-availability), sometimes longer, and loses nothing. Keys used lately go on working for 15 minutes |
| **Backups** | 35 days | [The default is 7](https://learn.microsoft.com/en-us/azure/postgresql/backup-restore/concepts-backup-restore) |
| **Redis** | Azure Managed Redis with the **Non-clustered** policy, 25 GB or smaller, high availability on, persistence off | Merit Order needs commands that [clustered policies refuse](https://learn.microsoft.com/en-us/azure/redis/architecture), and `OSSCluster` is the default. Azure Cache for Redis Basic, Standard and Premium [retire on September 30, 2028](https://learn.microsoft.com/en-us/azure/azure-cache-for-redis/retirement-faq) |
| **Ingress** | The application routing add-on's Gateway API, or Application Gateway for Containers | The add-on's NGINX had [support until November 2026](https://learn.microsoft.com/en-us/azure/aks/app-routing) |
| **Secrets** | Key Vault through External Secrets Operator | [Example](#cloud-secret-stores) |

**Addresses.** Postgres with its certificate checked against the image's list, which has both of
[Azure's root authorities](https://learn.microsoft.com/en-us/azure/postgresql/security/security-tls), and Redis on port 10000 over TLS:

```text
postgresql://<user>:<password>@<server>.postgres.database.azure.com:5432/meritorder?sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt
rediss://:<access key>@<name>.<region>.redis.azure.net:10000/0
```

- **Turn on access keys for Redis.** New caches [use Entra ID by default](https://learn.microsoft.com/en-us/azure/redis/entra-for-authentication),
  and Merit Order signs in to Postgres with a password and to Redis with an access key. If your policy forbids those, it
  can't connect yet.
- The server's built-in PgBouncer (port 6432) has [its own caveat](#performance-and-scaling). Use 5432.

**Foundry and Azure OpenAI without keys.** Create a user-assigned managed identity with a federated credential for
`system:serviceaccount:meritorder:mo-meritorder`, and give it *Cognitive Services User* on the Foundry resource (Azure
OpenAI: *Cognitive Services OpenAI User*). Owner and Contributor
[don't allow model calls](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/configure-entra-id). The
values file sets the annotation and the pod label AKS needs. In your `meritorder.yaml`:

```yaml
backends:
  foundry-claude:
    auth: {type: azure_ad, scope: "https://ai.azure.com/.default"}
```

**Bedrock from AKS, without AWS keys.** AWS can trust the cluster's own tokens. Make your cluster's OIDC issuer an
identity provider in AWS IAM, with a role that trusts the service account above, then mount a token meant for AWS:

```yaml
extraEnv:
  - {name: AWS_REGION, value: us-east-1}
  - {name: AWS_ROLE_ARN, value: "arn:aws:iam::123456789012:role/meritorder"}
  - {name: AWS_WEB_IDENTITY_TOKEN_FILE, value: /var/run/secrets/aws/token}
extraVolumes:
  - name: aws-token
    projected: {sources: [{serviceAccountToken: {audience: sts.amazonaws.com, path: token, expirationSeconds: 3600}}]}
extraVolumeMounts:
  - {name: aws-token, mountPath: /var/run/secrets/aws, readOnly: true}
```

### Timeouts on Azure

Answers stream for minutes, and a reasoning model can be silent for a while first. Two defaults here cut that off:

| In front | Default | Set |
|---|---|---|
| [Application Gateway for Containers](https://learn.microsoft.com/en-us/azure/application-gateway/for-containers/application-gateway-for-containers-components) | **60 seconds for the whole answer**, even while it streams; 5 minutes idle | `httpRoute.requestTimeout: 0s`, the chart's default, which [Microsoft recommends for streams](https://learn.microsoft.com/en-us/azure/application-gateway/for-containers/server-sent-events). With an Ingress instead, a `RoutePolicy` with `routeTimeout: 0s` |
| [Application Gateway](https://learn.microsoft.com/en-us/azure/application-gateway/configuration-http-settings) v2 | **20 seconds** without an answer (30 from its ingress controller) | 900: `appgw.ingress.kubernetes.io/request-timeout: "900"`. Connection draining to 600 |
| [Azure Front Door](https://learn.microsoft.com/en-us/azure/frontdoor/how-to-configure-origin) | 30 seconds for the origin | 240 is the most it allows, so a long answer that isn't streamed fails. Keep it off the model APIs; it suits the SCIM host |
| Application routing's Gateway API (Istio) | No limit on a route by default | `httpRoute.requestTimeout: 0s` says so |

Test it before people do: ask a model for something that takes over five minutes, through the real address.

## GPUs on your Kubernetes cluster

The controller can run open models on the cluster's own GPUs (`provisioner: kubernetes`, through KServe or llm-d). How
it decides is in [GPUs](gpus.md#kubernetes). To set it up, install KServe in Standard mode (for `api: kserve`) or llm-d's
router with its Gateway and `InferencePool` (for `api: llm-d`), pick a namespace for the GPU pods (with an `HF_TOKEN`
Secret for gated models), then:

```yaml
controller:
  enabled: true
  imageSuffix: ""            # Kubernetes alone doesn't need the SkyPilot image
  kubernetes:
    enabled: true
    namespaces: [gpus]       # a Role in each; the first becomes MERITORDER_GPU_NAMESPACE
    apis: [kserve]           # or [llm-d], or both (the default)
    readNodes: true          # optional: price each replica at its node's type
```

Then price each GPU node type under `kubernetes.node_types` and add a backend with
`serve: {provisioner: kubernetes, kubernetes: {...}}` (Config → YAML). The controller runs as its own ServiceAccount
(`<release>-meritorder-controller`), the only one bound to these Roles:

| Resources | Verbs | When |
|---|---|---|
| `inferenceservices.serving.kserve.io` | get, list, create, update, patch, delete | `apis` has `kserve` |
| `deployments.apps` | get, list, create, update, patch, delete for llm-d; list for KServe | Always |
| `inferencepools.inference.networking.k8s.io` (and `.x-k8s.io`) | get | `apis` has `llm-d` |
| `pods` | list | Always |
| `nodes` (ClusterRole) | get | `readNodes: true` |

These are exactly the calls it makes: no watches, events or services. It must reach the API server and the pods' port
(8000, or the InferencePool's target port); allow that in NetworkPolicies. Outside the cluster it uses a kubeconfig.
To try it without GPUs, `scripts/kind/setup.sh` builds a kind cluster with eight fake GPUs and `scripts/kind/check.py`
drives every lifecycle step ([what it verified](gpus.md#checked-on-kind)).

## SkyPilot GPUs

The controller launches one SkyPilot cluster per replica on your cloud accounts
([how](gpus.md#how-skypilot-runs-a-deployment)). It needs the `-gpu` image, the clouds' credentials and a writable
`~/.sky`. Replicas delete themselves when their lease isn't renewed, but keep `~/.sky`: a restarted controller then finds
and stops its clusters at once.

| Shared setting | Environment | What it is |
|---|---|---|
| `gpu_install_id` | `MERITORDER_INSTALL_ID` | 8 characters in every cluster name (`mo-<install id>-...`): two installs on one account never collide |
| `gpu_replica_secret` | `MERITORDER_GPU_KEY` | Replica keys derive from it: the controller, gateways and worker must share it |

The first process to need them stores them in Postgres; set them in the environment to pin them.

**Credentials.** Mount only the clouds you launch on: SkyPilot copies every credential it finds to every replica
([what replicas hold](gpus.md#which-clouds)). In Compose, uncomment the controller's `volumes:` and mount
`~/<path>:/home/meritorder/<path>:ro` per cloud, plus the `sky-state` volume. In Helm, list
`{secret: <name>, path: <path>}` under `controller.skypilot.credentials`.

| Cloud | `<path>` and its files | Contents |
|---|---|---|
| AWS | `.aws/credentials`, `.aws/config` | An IAM user's key (or none, with a role) |
| GCP | `.config/gcloud/` | Application default login, or a service-account key |
| Azure | `.azure/` (writable, not `:ro`) | `az login --service-principal`; in Helm, run it in the pod once, home on a claim |
| Lambda | `.lambda_cloud/lambda_keys` | `api_key = <key>` |
| RunPod | `.runpod/config.toml` | `api_key = "<key>"` |
| Nebius | `.nebius/credentials.json`, `NEBIUS_TENANT_ID.txt` | Service-account key, tenant id |
| Kubernetes, CoreWeave | `.kube/config` | A context that can make pods and services |
| Vast, Fluidstack, Seeweb | `.config/vastai/vast_api_key`, `.fluidstack/api_key`, `.seeweb_cloud/seeweb_keys` | The API key |
| Paperspace, DigitalOcean, Mithril | `.paperspace/config.json`, `.config/doctl/config.yaml`, `.config/mithril/config.yaml` | The CLI's config with its key |
| SkyPilot config | `.sky-config/config.yaml` | `remote_identity` per cloud; set `SKYPILOT_GLOBAL_CONFIG=/home/meritorder/.sky-config/config.yaml` |

Then `docker compose exec controller sky check` lists the usable clouds. OCI, Cudo, Shadeform, SCP, vSphere, IBM,
Hyperbolic, PrimeIntellect, Verda and Yotta can't run a replica in SkyPilot 0.14.2 and are refused. Where the controller
tunnels to replicas (always on Vast and Mithril), set `MERITORDER_TUNNEL_HOST=controller` (`MERITORDER_TUNNEL_BIND` sets
the listen address).

**Helm.** The root filesystem is read-only, so `controller.skypilot` gives the controller a writable home:

```yaml
controller:
  enabled: true
  skypilot:
    home:
      persistence: true        # a 1 Gi claim the chart makes (kept on uninstall); or existingClaim: <yours>
    credentials:
      - {secret: lambda-keys, path: .lambda_cloud}   # kubectl create secret generic lambda-keys --from-file=lambda_keys
      - {secret: aws-files, path: .aws}              # --from-file=credentials --from-file=config
```

Without a claim the home is an emptyDir, and a restarted pod forgets its clusters until their leases run out. With a
ReadWriteOnce claim, keep `controller.replicas: 1`. A cloud identity on
`controller.kubernetes.serviceAccountAnnotations`, or your own SkyPilot API server (`SKYPILOT_API_SERVER_ENDPOINT`),
also work. Gateways must reach each replica's port (8000, or what SkyPilot maps it to).

## Performance and scaling

Measured against zero-latency mock backends with real Postgres and Redis on one laptop (Apple M4 Max), so these are
Merit Order's own costs. Benchmark: `scripts/bench_gateway.py`.

| Request | Added before the request goes upstream |
|---|---|
| Chat, short or 2k-token prompt | ~0.6 ms |
| Agent turn, 30k tokens of history + tools | ~2 ms |
| Agent turn, 120k tokens of history + tools | ~6.5 ms (mostly parsing and hashing a ~500 KB body) |

Add the network hop and **two Redis round trips**: one pipeline for budgets, rate limits, session and GPU load, one to
save the session. With Redis in the same zone that should be about 0.5–2 ms (an estimate, not measured). Ledger writes,
counters and telemetry happen after the response. Models take 0.3–2 s to first token.

**Throughput:** about **1,100 requests/s per process** (one CPU core) against in-process mocks, scaling nearly linearly:
7,100 requests/s with 8 processes on one machine also running Redis, Postgres and the load generator. With a real HTTP
upstream that answers in 2.9 s, so the gateway also holds the provider connection, one process took **about 280
requests/s with 1,700 requests open at once**, a new task on every request (15 December). Below that it added about 10 ms
to the typical request:

| Open at once | Requests/s | Added, typical / slowest 1% | Gateway CPU |
|---|---|---|---|
| 432 | 136 | 9 / 77 ms | 38% |
| 864 | 270 | 7 / 98 ms | 42% |
| 1,728 | 278 | 2.1 s / 8.3 s (CPU bound) | 88% |

Gateways share only Redis and Postgres, so add pods, or processes with `--workers` (`MERITORDER_WORKERS`: a number, or
`auto` for one per CPU the container may use). Each process keeps its own Prometheus metrics, so on Kubernetes keep one
process per pod and let the autoscaler add pods. Connections to a provider are split into pools of 32: httpx's single
pool checks every connection each time a request starts or ends, which with hundreds of open streams took most of a
process (at 864 open: 81 requests/s and a 9 s typical wait before the split).

<details><summary>CPU cost of each feature (<code>scripts/bench_load.py</code>, 14 November)</summary>

One process, 64 connections, in-memory state (about three times the requests of a Redis-backed process, so compare rows
with each other). Load average about 5 at the start.

| Turned on | Short chat turn: requests/s, CPU | Agent turn, 12 tool results (100 KB): requests/s, CPU |
|---|---|---|
| Nothing, the code of 9 November (`6b5886c`) | 3,703, 0.27 ms | 508, 1.98 ms |
| Nothing | 2,951, 0.34 ms | 540, 1.87 ms |
| Token counts calibrated | 2,932, 0.34 ms | 534, 1.89 ms |
| `routing.levels` with three times the word lists | 2,784, 0.36 ms | 523, 1.93 ms |
| `model_choice: cost_per_success` | 2,885, 0.35 ms | 521, 1.93 ms |
| Learned router, shadow mode | 2,172, 0.46 ms | 520, 1.94 ms |
| Learned router, route mode | 2,047, 0.48 ms | 506, 1.99 ms |
| Rule-based compression | | 508, 1.98 ms |
| Model-based compression, results already decided | | 476, 2.11 ms |
| Model-based compression, a new result every request | | 219, 4.55 ms |
| GPU deployment (mock, two replicas), affinity off / on | 2,846 / 2,809, 0.35 / 0.36 ms | |

The learned router adds 35–40% to a short turn's CPU. Model-based compression adds 13% when results are decided and
more than doubles a turn with a new result (once per result). The rest are within the noise.
- Expected total cost (decision 62, 15 November): a chat turn 0.72 → 0.82 ms of CPU, a growing agent turn 3.50 → 3.55 ms.

</details>

**Sizing for 10,000 requests/s:** 10–16 gateway cores, one Redis node (~20 commands per request in three pipelines),
and Postgres taking 10,000 ledger inserts/s, the first part that would need work (batched inserts). An organization
spending $300k a month on LLMs makes about 5–50 requests/s. For months of report rows, add ClickHouse
([reporting](reporting.md)).

| Pool, per process | Default | Setting |
|---|---|---|
| Upstream, per backend (a stream holds one; past it, requests wait) | 2,000 | `MERITORDER_UPSTREAM_MAX_CONNECTIONS`, `MERITORDER_UPSTREAM_KEEPALIVE` (200) |
| Redis (waits for a free connection) | 200 | `MERITORDER_REDIS_MAX_CONNECTIONS` |
| Postgres | 10 | `MERITORDER_DB_POOL_SIZE`. Multiply by every gateway and worker process, and stay under the server's `max_connections` |

**PgBouncer.** Only worth adding once those connections don't fit. asyncpg, the driver, keeps prepared statements on each
connection, which [its documentation](https://magicstack.github.io/asyncpg/current/faq.html) says PgBouncer's transaction
and statement modes don't support. So either set `pool_mode = session`, or keep transaction mode and turn the statements
off with `MERITORDER_DB_STATEMENT_CACHE=0`. The GPU controller holds a lock for as long as it's connected, so give it a direct
or session-mode address either way. Merit Order hasn't been run behind PgBouncer yet: load-test yours first.

**PgBouncer in transaction mode** needs `MERITORDER_DB_STATEMENT_CACHE=0` on every process behind it: with the cache on,
nearly every query fails with "prepared statement does not exist". Connect the GPU controller to Postgres directly: it
holds a session lock.

**When Postgres or Redis is away** ([decision 128](../decisions/128-what-runs-while-a-store-is-away.md)):

| Setting | Default | What it does |
|---|---|---|
| `auth.outage_grace_minutes` | 15 | How long keys that were checked lately keep working without Postgres |
| `MERITORDER_REDIS_TIMEOUT_SECONDS` | 5 | How long a Redis command may take before the request gets a 503 |
| `MERITORDER_DB_COMMAND_TIMEOUT` | 60 (gateway), 900 (worker) | Seconds a Postgres statement may take |
| `MERITORDER_ALLOW_FILE_CONFIG` | off | `1` runs on the YAML file when the configuration saved on the console doesn't load. Otherwise `/readyz` fails |

`/readyz` answers 503 without Redis or the stored configuration, and 200 with `"status": "degraded"` without Postgres.

| Body limit | Size |
|---|---|
| Requests (`MERITORDER_MAX_BODY_MB`, Anthropic's own limit) | 32 MB |
| Sign-in and OAuth (`/auth/*`, `/oauth/*`) | 64 KB |
| SCIM | 1 MB |
| `/v1/files` / `/v1/messages/batches` | 512 MB / 256 MB; a batch input file `batches.max_file_mb` (200 MB) |
| A backend's answer, decompressed | 512 MB, then the connection is dropped as broken |

Larger bodies get a 413 before the handler reads them. The admin API checks the key or session before reading a body.
An ingress in front needs room too (nginx: `nginx.ingress.kubernetes.io/proxy-body-size`).

## Load test

A load test measures this deployment, as it runs, at no cost. It sends requests through your load balancer, every
gateway replica, auth, Redis, routing, compression and the ledger. Only the provider is replaced: a built-in fake answers
on the timing you choose. Admins start one on the console, or with the API:

```bash
curl -X POST https://gateway.example.com/v1/admin/load-tests \
  -H "Authorization: Bearer $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"mode": "ramp", "team": "default", "body": "mixed", "start_concurrency": 4, "max_concurrency": 256}'
```

The worker runs it, one test at a time, with a temporary key for you on that team. A ramp starts at
`start_concurrency` clients and adds half as many again every `step_seconds`. It stops at the first step that breaks
`stop_at`, at `max_concurrency`, or when `duration_seconds` runs out. Poll `GET /v1/admin/load-tests/{id}` for the
steps, and `POST /v1/admin/load-tests/{id}/cancel` to stop.

> [!NOTE]
> A load test never calls a real provider and never costs anything. Budgets, spend counters, router speeds, the learned
> router, judged labels, exploration, backend health and the response cache never see it. Each request still writes its
> ledger row, with backend `load-test` at $0 and the `load_test` tag ([decision 114](../decisions/114-load-tests-use-a-fake-provider.md)).

### Reading the results

Each step reports, for its concurrency:

| Field | What it is |
|---|---|
| `rps`, `requests`, `ok` | Requests finished a second, in all, and without error |
| `errors` | `rate_limited` (429), `server` (other errors, streams cut off), `timeout`, `connection` |
| `latency_ms`, `ttft_ms` | What a client saw: the whole request, and the first text of a stream |
| `added_ms` | The gateway's time: each request's time less the fake's own (`ttft_ms` + `output_tokens` / `tokens_per_second`). Includes the network to the gateway |
| `before_ms` | The part of `added_ms` before the provider call, as the gateway reports it |
| `replicas` | Requests per gateway replica, by host name (`MERITORDER_REPLICA` overrides it) |

`capacity` is the last step that held, with `limited_by`: `latency`, `errors`, `rate_limits`, `max_concurrency` or
`time`. The `recommendation` compares it with your busiest minute of real traffic in the last 7 days:
`replicas_needed = max(2, ceil(peak_rps × 2 / per_replica_rps))`. One test can't tell whether the gateway or the
database is the limit. Add a replica and test again: if capacity doesn't rise, Postgres or Redis is the limit.

Each step's clients start at random moments over one fake reply's time, so they don't arrive in waves. The fake answers
inside the gateway, so the test doesn't hold connections to a provider: the gateway's provider pools
(`MERITORDER_UPSTREAM_MAX_CONNECTIONS`, [above](#performance-and-scaling)) are measured only by real traffic.

### Settings

| Setting | Default | What it does |
|---|---|---|
| `mode` | `ramp` | `ramp` finds capacity; `steady` holds `concurrency` for `duration_seconds` |
| `team` | `default` | Whose routing, compression and rate limits apply |
| `body` | `chat` | `chat` (a short turn, ~1k tokens), `agent` (12 tool results, ~28k tokens) or `mixed` (80/20) |
| `stream` | `true` | Stream every request, or none |
| `apply_rate_limits` | `false` | `true` counts the test against the team's per-minute limits, which real people on it share |
| `fake.ttft_ms` | 400 | The fake's time to first token (0–10,000) |
| `fake.tokens_per_second` | 80 | Its writing speed (1–2,000) |
| `fake.output_tokens` | 200 | Its reply's length (1–4,000) |
| `start_concurrency`, `max_concurrency` | 4, 256 | The ramp's first and last step (up to 2,000) |
| `step_seconds` | 20 | Each ramp step (10–120) |
| `concurrency` | 32 | A steady test's clients |
| `duration_seconds` | 120 | The whole test's limit (ramp 60–900, steady 30–900) |
| `stop_at.p99_added_ms`, `stop_at.error_rate` | 250, 0.01 | A step past either one breaks: the ramp stops there |

The worker sends the load from one process to `MERITORDER_GATEWAY_URL` (the gateway Service on Helm). Point it at the
load balancer so the test spreads like real traffic. `MERITORDER_LOAD_TESTS=off` turns the runner off. If the
generator's own event loop falls behind, the recommendation says so: its numbers then understate capacity.

To measure one feature's CPU cost on one machine, use `scripts/bench_load.py` instead.

## Stopping a gateway

A rollout, a scale-in, a node drain or `docker compose up` after a change stops gateways with streams open. On SIGTERM a
gateway:

1. Refuses new connections and closes idle ones.
2. Lets open requests finish for `MERITORDER_SHUTDOWN_SECONDS` (570; 60 in `compose.yaml`; `--shutdown-seconds`). A
   Responses WebSocket is handled per turn: idle ones close (code 1012), a running turn finishes first, and a
   `response.create` sent meanwhile gets an error event (503, `gateway_stopping`) so the client reconnects.
3. Cuts what's still open. Each is written to the ledger as status 499 with what it used so far, marked
   `gateway stopping`. A request with no answer yet gets a 503.
4. Finishes background work: ledger rows, counters, telemetry, rows waiting to be retried.

Whatever stops the process must wait longer than that, or the streams and their ledger rows die anyway:

| Where | Grace period | Default |
|---|---|---|
| Helm | `gateway.terminationGracePeriodSeconds` | 600. The chart sets `MERITORDER_SHUTDOWN_SECONDS` to that minus `gateway.preStopSeconds` minus 25 (570), or to `gateway.shutdownSeconds` |
| Compose | `stop_grace_period` (`MERITORDER_STOP_GRACE_PERIOD`) | 90s, with `MERITORDER_SHUTDOWN_SECONDS` 60. Docker's own default is 10 seconds |
| Anything else (systemd, ECS, Nomad) | Its stop timeout | Above `MERITORDER_SHUTDOWN_SECONDS` plus half a minute |

On Kubernetes the chart's `preStop` hook sleeps `gateway.preStopSeconds` (5) so proxies stop sending to the pod before
it closes its listener. With nothing open a gateway stops at once.

**One gateway (Compose).** A stopping gateway takes no new requests, and Compose starts the new container only when the
old one has gone. So every new request is refused for as long as a stream stays open, up to the shutdown time. That is
why `compose.yaml` uses 60 seconds: a restart refuses requests for a minute at most and cuts longer streams (status 499;
the client retries). To let long streams finish and accept the gap, set both in `.env`:
`MERITORDER_SHUTDOWN_SECONDS=570`, `MERITORDER_STOP_GRACE_PERIOD=10m`. To avoid both, run two gateways behind a load
balancer and stop them one at a time, as the chart does.

WebSocket turns are held open through uvicorn's signal handler. Under another ASGI server they're cut at once (status
499). A live transcription session commits the turn being heard, tells the client how far its audio is transcribed, and
closes (1012); the client reconnects to another gateway ([speech and HIPAA](speech-and-hipaa.md)).
`tests/test_shutdown.py` checks all of this with a real process and SIGTERM.

## WebSockets behind a load balancer

`/v1/responses` (Codex) and `/v1/realtime` (live transcription) are WebSockets. Each connection is long-lived and
carries its own state; none needs stickiness. A proxy in front must:

- **Pass the upgrade** (`Upgrade: websocket` over HTTP/1.1). ALB, ingress-nginx and Caddy do it by themselves; an NLB
  passes TCP through.
- **Not cut a quiet connection.** uvicorn pings every 20 seconds, so any idle timeout above 20 s works. Set it well
  above anyway:

  | Proxy | Idle timeout |
  |---|---|
  | AWS ALB | `idle_timeout.timeout_seconds` (default 60, up to 4000) |
  | AWS NLB | TCP idle timeout (default 350 s, 60 to 6000) |
  | ingress-nginx | `nginx.ingress.kubernetes.io/proxy-read-timeout` (the chart sets 900) and `proxy-send-timeout` (default 60) |
  | Azure | [Its own table](#timeouts-on-azure): two of its defaults cut streams |
  | Caddy | None by default; `stream_close_delay` keeps WebSockets open across a reload |

- **Drain slowly.** Deregistration delay at or above `MERITORDER_SHUTDOWN_SECONDS` (ALB:
  `deregistration_delay.timeout_seconds`, default 300).
- **Allow large messages.** A second of audio is about 64 kB of base64; the gateway takes messages up to
  `MERITORDER_MAX_BODY_MB` (32 MB).

Count sessions per gateway with `meritorder_transcription_sessions_open`. The chart's autoscaler scales on CPU.

## Ingress and TLS

Merit Order is a plain HTTP service behind whatever you already use: a cloud load balancer, an ingress controller,
NGINX, Envoy. For HTTPS on one machine, use the Caddy profile (`MERITORDER_DOMAIN` is the certificate's hostname). The
chart can create an Ingress (`ingress.enabled`) or a Gateway API route (`httpRoute.enabled`).

- **Exposure.** Compose publishes the gateway on `127.0.0.1`; `MERITORDER_BIND=0.0.0.0` opens it to your network.
- **`/metrics`** shows spend and traffic totals, not prompts. Require a token with `MERITORDER_METRICS_TOKEN`. In Helm, put
  it in the Secret and set `metrics.tokenKey: MERITORDER_METRICS_TOKEN`. The chart refuses to put `/metrics` behind an
  ingress without one, unless you set `metrics.allowOpen`.
- **The console** has a strict Content-Security-Policy, refuses framing and loads nothing from elsewhere (fonts bundled).
- **`/docs` and `/redoc` are off**: they load scripts from a CDN on the console's origin. `MERITORDER_API_DOCS=on` serves
  them for development. `/openapi.json` is always served.
- **Forwarded headers.** Pass `Host` through: links the gateway writes (a batch's `results_url`) use it. Set two things:
  - `MERITORDER_PUBLIC_URL` (Helm: `gateway.publicUrl`): the addresses people use, comma-separated. Sign-in then uses only
    those. Without it, sign-in believes the `X-Forwarded-Host` and `X-Forwarded-Proto` of any request.
  - `FORWARDED_ALLOW_IPS` (Helm: `gateway.forwardedAllowIps`; default `127.0.0.1`): the addresses your proxy connects from.
    Until you do, everyone seems to come from the proxy, and 30 wrong passwords in a minute from one person stop password
    sign-in for all.

### Separate hosts

By default one host serves everything: the model APIs, the console, the admin API and SCIM. Split them when some of it
must be on the internet. Entra's provisioning service, for one, calls SCIM from Microsoft's cloud. `serve` says what
each host lets through, and every other path isn't routed at all.

| `serve` | What it lets through |
|---|---|
| `all` (default) | Everything, `/metrics` included |
| `api` | Models, files, batches, the MCP gateway and people's own usage, all with a key |
| `signIn` | `meritorder login`, agents' sign-in, and the console's pages where people approve them |
| `console` | The console with the admin and reporting APIs |
| `scim` | `/scim/v2` only |
| `metrics` | `/metrics` only |

```yaml
metrics: {tokenKey: MERITORDER_METRICS_TOKEN}
ingress:
  enabled: true
  className: internal
  host: llm.corp.example.com
  serve: [api, signIn, console]
  extra:
    - name: scim
      className: public
      host: llm-scim.example.com
      serve: [scim]
      tls: [{secretName: llm-scim-tls}]
```

- **Leave `signIn` on the host people give `meritorder login`.** It sends them to the console's pages on that same host.
- The groups' paths are in `charts/meritorder/files/paths.yaml`; a test fails when the gateway gets a path that's in none.
- This limits what a host routes, not who may use it. Every path still checks its own key, session or token.

### Network policies

`networkPolicy.enabled` (off by default; needs a CNI that enforces them) limits who connects: the
gateways' port 8080 from `networkPolicy.gatewayFrom` (empty: any source), the worker's metrics port from
`networkPolicy.metricsFrom`, and the worker, controller, compressor and embedder from the release's own pods only. The
release's pods are always added to `gatewayFrom`. List Prometheus's namespace in `metricsFrom`, or its scrapes are
dropped.

`networkPolicy.egress.enabled` also limits where the gateways, worker, compressor and embedder connect: DNS, each other,
and `egress.ports` (443, 5432, 6379) at `egress.cidrs` (anywhere, but not the cloud's metadata address). The controller
isn't limited, and a self-hosted model on another port needs a rule in `egress.extra`. Policies know addresses, not names: to allow
only certain hosts, use a firewall or proxy with the list below.

```yaml
networkPolicy:
  enabled: true
  gatewayFrom:
    - namespaceSelector: {matchLabels: {kubernetes.io/metadata.name: ingress-nginx}}
  metricsFrom:
    - namespaceSelector: {matchLabels: {kubernetes.io/metadata.name: monitoring}}
  egress: {enabled: true}
```

## Proxies, private certificates and egress

**An outbound proxy.** Set `HTTPS_PROXY` and `NO_PROXY` in `env`. Put your cluster's own names in `NO_PROXY` (`.svc`,
`.cluster.local`, your model servers). Postgres and Redis connections never use the proxy.

**Your own certificate authority.** When a proxy inspects TLS, or a server has a certificate your company signed, put the
public authorities and yours in one file. It replaces the image's list, so yours alone would break every provider.

```bash
docker run --rm --entrypoint cat ghcr.io/therick/meritorder:0.1.0 /etc/ssl/certs/ca-certificates.crt > ca-bundle.crt
cat corp-root.pem >> ca-bundle.crt
kubectl -n meritorder create configmap corp-ca --from-file=ca-bundle.crt
```

```yaml
caBundle: {configMap: corp-ca}
```

Every pod gets it, through `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE` and `AWS_CA_BUNDLE`. Postgres is the exception: name the
file in its address, `?sslmode=verify-full&sslrootcert=/etc/meritorder/ca/ca-bundle.crt`.

**What it connects to**, on port 443 unless it says otherwise:

| For | Hosts | If it's blocked |
|---|---|---|
| Providers you use | `api.anthropic.com`, `api.openai.com`, `<resource>.services.ai.azure.com`, `<resource>.openai.azure.com`, `bedrock-runtime.<region>.amazonaws.com`, `bedrock-mantle.<region>.api.aws`, `aiplatform.googleapis.com`, `openrouter.ai`, or others your configuration names (`base_url`) | That provider isn't used |
| Prices | `openrouter.ai`, `raw.githubusercontent.com` | Prices stop updating, and a new model without one isn't used |
| Quality scores | `epoch.ai`, or `artificialanalysis.ai` | Scores stop updating |
| Sign-in | Your identity provider: for Entra `login.microsoftonline.com` | Nobody can sign in |
| Keyless access | `login.microsoftonline.com` (Azure), `sts.<region>.amazonaws.com` (AWS), `sts.googleapis.com` and `iamcredentials.googleapis.com` (Google) | The provider refuses requests |
| Alerts | The host in `MERITORDER_ALERT_WEBHOOK_URL` | Alerts show on the console only |
| Models for the compressor and embedder | `huggingface.co` and the download hosts it redirects to | Those pods don't start |
| Your own | Postgres (5432), Redis (6379, or 10000 on Azure), MCP servers, a telemetry collector | |

Nothing is sent to Merit Order's authors: there's no telemetry, license check or update check.

## Configuration

`config/meritorder.yaml`, plus `include:`d files and environment variables, describes everything. The image ships the
default. Compose mounts the repo's `config/` over it read-only; in Helm, use `--set-file configFiles.<name>=...`.

**Stored versions win.** Once a configuration is saved from the console, the stored version in Postgres is what
gateways, the worker and the controller use, within seconds. The YAML is the starting point and the import/export
format. Config → History rolls back.

**Prices and scores aren't typed in.** The worker refreshes prices every 15 minutes from OpenRouter's catalog and
LiteLLM's price list; `price:` on a route overrides them (a negotiated discount). Quality scores come from Epoch AI by
default, daily ([evals](evals.md)).

```yaml
baseline_model: claude-sonnet          # counterfactual for savings reports
include: [models-open.yaml, models-embeddings.yaml]
quality: {source: epoch}

models:
  claude-opus:
    aliases: ["claude-opus-[0-9]*"]   # never a bare *, which takes a sibling model too
    quality: {coding: 5, general: 5}   # used with quality.source: config
    routes:
      - {backend: anthropic, model: claude-opus-5-5}
      - {backend: bedrock, model: anthropic.claude-opus-5-5}
teams:
  platform: {budget_usd_month: 20000, user_budget_usd_month: 500, allowed_backends: ["*", "!openrouter-free"]}
```

| Command | What it does |
|---|---|
| `meritorder check` | Which backends and models work with the current credentials |
| `meritorder prices refresh` | Write live prices, limits and quality scores to `prices.json`; holds back a price below a tenth or above ten times the stored one |
| `meritorder models discover` | Model IDs each enabled backend serves |
| `meritorder keys create / list / revoke` | API keys |
| `meritorder export --out file.jsonl` or `s3://…` | Export the ledger (`--format csv` or `parquet`) |
| `meritorder worker --backfill` | Rebuild hourly rollups from the ledger |
| `meritorder clickhouse backfill` / `status` | Copy ledger rows to ClickHouse / show the copy's state |
| `meritorder controller [--once] [--interval 60]` | Run the GPU capacity controller |
| `meritorder gpu volumes [list \| delete <name> --yes]` | Weights cache volumes and what they cost; nothing else deletes them |

Batches, evals, the learned router and harness setup have their own commands: see
[request flow](../reference/request-flow.md#batches-work-that-can-wait), [evals](evals.md), [routing](routing.md) and
[connect your tools](connect-your-tools.md).

## Secrets

Merit Order never stores provider keys. It reads them from the environment (`value_env`) or a file (`value_file`). A
configuration saved from the console is refused if it contains a literal key, and may read only the variables and files
the [saved-config rules](access-and-budgets.md#secrets-in-a-saved-configuration) allow. The YAML on disk isn't limited.
Widen the rules on the gateways and the worker:

| Variable | What it does |
|---|---|
| `MERITORDER_CONFIG_SECRET_ENVS` | More variables secret fields may read: names, a trailing `*` for a prefix (`CORP_LLM_KEY,VAULT_*`) |
| `MERITORDER_CONFIG_ENVS` | More variables `${NAME}` may name outside secret fields (a `base_url`, a region) |
| `MERITORDER_SECRETS_DIR` | Where `*_file` fields may read. Default `/run/secrets/meritorder`, where `secrets.mountAsFiles` mounts the Secret |

| Secret | Where | Notes |
|---|---|---|
| Provider keys | Environment or mounted file | From your secret store |
| `MERITORDER_DATABASE_URL`, `MERITORDER_REDIS_URL` | Environment | Same Secret |
| `MERITORDER_GOOGLE_GROUPS_CREDENTIALS` (optional) | Environment or file | None with GKE Workload Identity |
| `MERITORDER_CLICKHOUSE_PASSWORD` (ClickHouse only) | Environment or file | Also read from `/run/secrets/meritorder/`, so rotation needs no restart |
| Merit Order keys (`mo-…`) | Postgres | Shown once; stored as a SHA-256 hash of a random 256-bit token |
| Entra / Google / OIDC tokens | Not stored | Verified against the issuer's keys, exchanged for a short-lived `mo-` key |
| `MERITORDER_BATCH_KEY` | Environment, same on every gateway and worker | Seals batch uploads and GPU batch work. Without it, a gateway on Postgres refuses uploads. Rotate via `MERITORDER_BATCH_KEY_PREVIOUS` (read for `batches.key_grace_days`) |
| `MERITORDER_RESPONSES_KEY`, `MERITORDER_RESPONSES_OLD_KEYS` | Environment or file (`response_store.key_file`), same everywhere | Seals stored Responses. Without it, stored-mode requests get 503. Rotate by moving the old key to `_OLD_KEYS`; Config → Teams says when it's free |
| `MERITORDER_AUTH_KEY` (optional) | Environment, same on every gateway | Seals two-factor secrets. Changing it forces a recovery code or reset |
| `MERITORDER_FEATURE_KEY` (optional) | Environment, same on every gateway and worker | The learned router's hashing key. Unset: generated and kept in Postgres. Changing it voids recorded features |

Any long random string works for these keys: `openssl rand -base64 32`.

**The best key is no key.** For each cloud's own models, use the workload's identity:

| Models | Config | Identity |
|---|---|---|
| Claude on Bedrock | `auth: {type: aws_sigv4, service: bedrock-mantle, region: …}`, or `service: bedrock` on `bedrock-runtime` | IRSA or EKS Pod Identity, allowed to invoke the models ([below](#claude-on-bedrock)) |
| Claude and Gemini on Vertex | `auth: {type: google}` | GKE Workload Identity with `roles/aiplatform.user` |
| Azure OpenAI | `auth: {type: azure_ad}` | AKS Workload Identity with *Cognitive Services OpenAI User* |
| Claude in Foundry | `auth: {type: azure_ad, scope: "https://ai.azure.com/.default"}` | AKS Workload Identity with *Cognitive Services User* ([Azure](#azure-aks)) |

In Helm, put the identity on `serviceAccount.annotations` (AKS also needs `podLabels: {azure.workload.identity/use:
"true"}`). Third-party providers (Anthropic direct, OpenAI, the Gemini API, OpenRouter, xAI, DeepSeek, Moonshot, Z.ai,
MiniMax, Mistral) always need a key.

#### Claude on Bedrock

Bedrock has two endpoints, and each serves models the other doesn't. The shipped config has a backend for each.

| | `bedrock` (`bedrock-mantle`) | `bedrock-runtime` (`flavor: bedrock-runtime`) |
|---|---|---|
| Shipped routes | Opus, as the second choice | Opus, Sonnet (5.6), Haiku, Fable |
| Opus 5.6, Sonnet 5.6 | No | Yes |
| Model id | `anthropic.claude-opus-5-5` | `global.anthropic.claude-sonnet-5-6`, or `us.` to stay in the US |
| Price | List price + 10% | `global.` list price; `us.` + 10% |
| Token counting | Bedrock counts | The gateway estimates |
| IAM actions | `bedrock-mantle:CreateInference`, `CountTokens`, `GetModel`, `ListModels` | `bedrock:InvokeModel`, `InvokeModelWithResponseStream`, on the inference profile and on the model in every region it runs in; `bedrock:ListInferenceProfiles` for `models discover` |

- **Access.** AWS may not have opened the newest models to your account. The signs are a quota of 0 tokens a minute in
  Service Quotas, and calls refused with "not available for this account". Ask AWS Sales for access and Support for the
  default quota. Until then requests go to the next route, and the gateway tries that model on Bedrock less and less
  often; `MERITORDER_BEDROCK=false` stops it trying.
- **Agreements.** Each Claude model has an agreement to accept once per AWS account. AWS accepts it on the first call
  only if the caller may use `aws-marketplace:Subscribe`, which the gateway doesn't need otherwise: accept it as an
  administrator, from the model's page in the Bedrock console. The first calls can work without it, then stop.
- **Fable 5.2 and Opus 5.6 keep your data for 30 days**, on every provider, unless Anthropic or AWS has confirmed you
  for zero retention. On Bedrock you turn retention on first, from the model's card in the AWS console, and it applies to
  the whole account in that region. Until then AWS refuses the model ("data retention mode 'default' is not available")
  and requests go to the next route. Teams that need zero retention should stay on Opus 5.5.
- **Not on `bedrock-runtime`:** images and documents given by URL, Claude's own web search, and the Files API.

<details><summary>Bucket permissions for batches</summary>

- **Bedrock batches** (`batch.bucket`): the workload's role needs `bedrock:CreateModelInvocationJob`,
  `GetModelInvocationJob`, `StopModelInvocationJob`, `iam:PassRole` on `batch.role_arn`, and `s3:PutObject`, `GetObject`,
  `ListBucket`, `DeleteObject` on the prefix. The role Bedrock assumes reads and writes the same prefix.
- **Vertex AI batches**: `roles/aiplatform.user` and `roles/storage.objectAdmin` on the bucket.
- **`batches.storage.bucket`**: put, get, list and delete under the prefix. S3 the four actions above; Cloud Storage
  `roles/storage.objectAdmin`; Azure Blob *Storage Blob Data Contributor* on the container.

</details>

### Kubernetes: three ways to provide the Secret

Every component reads its environment from one Secret. Set exactly one of these (the chart refuses more):

| Value | What it does | Use for |
|---|---|---|
| `externalSecret.enabled` | The chart creates an `ExternalSecret`; [External Secrets Operator](https://external-secrets.io) syncs it from AWS, GCP, Azure, Vault… | Production (recommended) |
| `existingSecret` | A Secret you manage (Sealed Secrets, SOPS, CSI, by hand) | Production |
| `secretEnv` | The chart creates it from values | Trying it out: values land in Helm's release history |

The `ExternalSecret`, and with `migrations.enabled` the chart-made Secret and ConfigMap, are pre-install/pre-upgrade
hooks, because the migration needs `MERITORDER_DATABASE_URL` first. Helm doesn't track what a hook made, so:

- If an upgrade's migration fails, the old pods stay, but a pod that restarts reads the new Secret and config with the
  old image. Fix the migration and upgrade again, or upgrade back to the old values.
- `helm rollback` doesn't restore them: roll back by upgrading with the old values.
- `helm uninstall` leaves `<release>-meritorder-env` and `<release>-meritorder-config` (and the synced Secret). Delete
  them by hand.

### Rotating keys

| Approach | Values | When a key changes |
|---|---|---|
| **Rolling restart** (default) | `secrets.reloadOnChange: true` and [Stakater Reloader](https://github.com/stakater/Reloader) | Reloader rolls the pods. Works for every secret |
| **No restart** | `secrets.mountAsFiles: true` and `value_file:` on each backend | Files under `/run/secrets/meritorder/` refresh about a minute later. Provider keys only |

External Secrets syncs within `externalSecret.refreshInterval` (default 1 h; annotate with `force-sync` to pull at once).
Keep the old key valid until the new one is everywhere, then revoke it.

```yaml
# meritorder.yaml: the file when it's there, the environment otherwise
backends:
  openrouter:
    auth: {type: api_key, value_file: /run/secrets/meritorder/OPENROUTER_API_KEY, value_env: OPENROUTER_API_KEY}
```

### Cloud secret stores

Each example is a `ClusterSecretStore` (once per cluster) plus the chart's values. External Secrets signs in with its
own workload identity. The `serviceAccount` annotation gives Merit Order keyless access to that cloud's models.

**AWS Secrets Manager**: one JSON secret holding every variable.

```bash
aws secretsmanager create-secret --name meritorder/prod --secret-string '{
  "MERITORDER_DATABASE_URL": "postgresql://…", "MERITORDER_REDIS_URL": "rediss://…",
  "ANTHROPIC_API_KEY": "…", "OPENROUTER_API_KEY": "…"}'
```

```yaml
apiVersion: external-secrets.io/v1
kind: ClusterSecretStore
metadata: {name: aws-secrets-manager}
spec:
  provider:
    aws: {service: SecretsManager, region: us-east-1}   # ESO's IRSA role may read meritorder/*
---
# values.yaml
externalSecret:
  enabled: true
  secretStoreRef: {kind: ClusterSecretStore, name: aws-secrets-manager}
  dataFrom:
    - extract: {key: meritorder/prod}       # every JSON key becomes an environment variable
serviceAccount:
  annotations: {eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/meritorder}  # keyless Bedrock
```

**GCP Secret Manager and Azure Key Vault** hold one value per secret, so map each to a variable with `data` instead of
`dataFrom`. Key Vault names allow only letters, digits and dashes.

```bash
printf '%s' "$ANTHROPIC_API_KEY" | gcloud secrets create meritorder-anthropic-api-key --data-file=-
az keyvault secret set --vault-name my-vault --name anthropic-api-key --value "$ANTHROPIC_API_KEY"
```

```yaml
apiVersion: external-secrets.io/v1
kind: ClusterSecretStore
metadata: {name: gcp-secret-manager}
spec: {provider: {gcpsm: {projectID: my-project}}}
---
apiVersion: external-secrets.io/v1
kind: ClusterSecretStore
metadata: {name: azure-key-vault}
spec:
  provider:
    azurekv:
      vaultUrl: https://my-vault.vault.azure.net
      authType: WorkloadIdentity
      serviceAccountRef: {name: external-secrets, namespace: external-secrets}
---
# values.yaml, for GCP (Azure: its store's name and its own key names)
externalSecret:
  enabled: true
  secretStoreRef: {kind: ClusterSecretStore, name: gcp-secret-manager}
  data:
    - {secretKey: MERITORDER_DATABASE_URL, remoteRef: {key: meritorder-database-url}}
    - {secretKey: MERITORDER_REDIS_URL,    remoteRef: {key: meritorder-redis-url}}
    - {secretKey: ANTHROPIC_API_KEY,       remoteRef: {key: meritorder-anthropic-api-key}}
serviceAccount:
  annotations: {iam.gke.io/gcp-service-account: meritorder@my-project.iam.gserviceaccount.com}  # keyless Vertex
  # Azure: {azure.workload.identity/client-id: <id>}, plus podLabels: {azure.workload.identity/use: "true"}
env: {GOOGLE_CLOUD_PROJECT: my-project}
```

| Without Kubernetes | Do this |
|---|---|
| ECS | Secret ARNs in the task definition's `secrets` (`valueFrom`); Bedrock permissions on the task role |
| Cloud Run | `--set-secrets ANTHROPIC_API_KEY=meritorder-anthropic-api-key:latest`, as a service account with `roles/aiplatform.user` |
| Container Apps | Key Vault references: `--secrets name=keyvaultref:<secret-uri>,identityref:<identity>` |
| Compose | `.env` (git-ignored, plain text): fine for development, not for shared machines. Read into every Merit Order container, not Postgres, Redis, ClickHouse or Caddy |

## Helm values worth knowing

| Value | Default | Notes |
|---|---|---|
| `image.repository`, `image.tag` | `ghcr.io/therick/meritorder`, `""` | Empty tag: the chart's `appVersion`, `0.1.0`. That image lacks unreleased features this chart has values for |
| `image.digest`, `controller.imageDigest`, `compressor.imageDigest` | `""` | Pin the exact image ([verifying](#verifying-an-image)). Each variant has its own |
| `imagePullSecrets`, `priorityClassName` | `[]`, `""` | For every pod |
| `nodeSelector`, `tolerations`, `affinity` | `{}`, `[]`, `{}` | For every pod; `gateway`, `worker` and `controller` can each have their own, and their own `priorityClassName` |
| `caBundle`, `extraVolumes`, `extraVolumeMounts`, `extraEnv` | empty | [Private certificates](#proxies-private-certificates-and-egress); `extraEnv` takes `valueFrom` |
| `env` | `{}` | Non-secret environment for every component (`MERITORDER_GATEWAY_URL` defaults to the gateway Service) |
| `externalSecret` / `existingSecret` / `secretEnv` | off / `""` / `{}` | Where the env Secret comes from ([Secrets](#secrets)) |
| `secrets.reloadOnChange`, `secrets.mountAsFiles` | `true`, `false` | [Rotating keys](#rotating-keys) |
| `configFiles` | `{}` | Files mounted over `/app/config/<name>` |
| `gateway.autoscaling` | on, 2 to 10 pods at 70% CPU | `gateway.podDisruptionBudget.minAvailable` is 1 |
| `gateway.topologySpread` | `true` | Gateways on different zones and nodes when there's room; `gateway.topologySpreadConstraints` replaces it |
| `gateway.forwardedAllowIps` | `""` | The proxies to believe about who is calling ([Ingress and TLS](#ingress-and-tls)) |
| `gateway.terminationGracePeriodSeconds`, `.preStopSeconds`, `.shutdownSeconds` | 600, 5, blank (570) | [Stopping a gateway](#stopping-a-gateway) |
| `worker.metricsPort` | `9464` | The worker's batch metrics and its liveness probe; `0` turns both off |
| `controller.enabled` | `false` | Extra replicas stand by. Replaced, not rolled (`strategy: Recreate`) |
| `controller.imageSuffix` | `-gpu` | `""` for GPUs on Kubernetes alone |
| `controller.kubernetes.*` | `enabled: false`, `namespaces: []`, `apis: [kserve, llm-d]`, `readNodes: false` | [GPUs on your Kubernetes cluster](#gpus-on-your-kubernetes-cluster) |
| `controller.skypilot.*` | `enabled: true`, `home`: an emptyDir, `credentials: []` | [SkyPilot GPUs](#skypilot-gpus); `enabled: false` with Kubernetes alone |
| `compressor.enabled` / `embedder.enabled` | `false` | The service and its Service; needs `MERITORDER_COMPRESSOR_KEY` / `MERITORDER_EMBEDDER_KEY` in the Secret |
| `compressor.model`, `.device`, `.cache.existingClaim` | XLM-RoBERTa large, `auto`, `""` | For a GPU add `nvidia.com/gpu: 1` to `compressor.resources.limits`; a claim keeps the model across restarts |
| `compressor.replicas`, `.resources` | 1; 2 CPUs, 4–6 GiB | One request at a time per pod |
| `migrations.enabled` | `true` | `meritorder migrate` as a pre-install/pre-upgrade hook |
| `serviceAccount.annotations`, `podLabels` | `{}` | Workload identity for keyless Bedrock, Vertex, Azure |
| `metrics.serviceMonitor`, `.tokenKey`, `.grafanaDashboard.enabled` | `false`, `""`, `false` | Scrape the gateway and worker Services (with the Secret key holding `MERITORDER_METRICS_TOKEN`); a dashboard ConfigMap ([reporting](reporting.md)) |
| `metrics.allowOpen` | `false` | `/metrics` behind an ingress without a token |
| `metrics.prometheusRule.enabled` | `false` | Alerts for whoever runs it ([Operations](operations.md#alerts)) |
| `networkPolicy.enabled`, `.gatewayFrom`, `.metricsFrom`, `.egress` | `false`, `[]`, `[]`, off | [Network policies](#network-policies) |
| `ingress.enabled`, `.host`, `.tls`, `.serve`, `.extra` | `false`, `meritorder.example.com`, `[]`, `[all]`, `[]` | An Ingress for the gateway, and [separate hosts](#separate-hosts) |
| `httpRoute.enabled`, `.parentRefs`, `.hostnames`, `.serve`, `.extra` | `false`, `[]`, `[]`, `[all]`, `[]` | The same through the Gateway API |
| `serviceAccount.automountToken` | `false` | The cluster's API token in the gateway's and worker's pods. They don't use it, and workload identity doesn't either |
| `reporting.clickhouse.url`, `.database`, `.user`, `.cluster` | `""`, `meritorder`, `default`, `""` | External ClickHouse (`cluster`: your own replicated one); password as `MERITORDER_CLICKHOUSE_PASSWORD` in the Secret |

## The console demo

[dev.meritorder.dev](https://dev.meritorder.dev) is the real console (`ui/`) built with `vite build --mode demo`. It
needs no gateway: `ui/src/demo/` answers every call from `ui/src/demo/data.json`, signed in as a demo admin. Changes
work in memory until reload, a new request arrives every two to four seconds, and its clock starts when the data was
recorded. The demo code sits behind `__DEMO__` (false in the normal build), and the workflow checks the production
bundle has none of it.

### The sample data

`scripts/build_demo_data.py` writes `data.json` (about 2 MB, committed) without inventing numbers: it builds a gateway in
memory from the shipped config and prices, adds an invented organization (four teams, 17 people at example.com), sends
six weeks of invented traffic through the real router and pricing, and records every console call's answer. Nothing
leaves the machine. The same `--seed` gives the same organization.

```bash
uv run python scripts/build_demo_data.py            # after a change to what the console shows
cd ui && npm run build:demo && npm run preview:demo  # http://127.0.0.1:4174/
npm run e2e:demo                                     # every page and tab, no console error, no failed request
```

"The demo has no sample answer for …" means: run the script again, and add the call to `Demo.calls()` if it's new.

### Hosting it: dev.meritorder.dev on AWS

`deploy/aws/demo-site.yaml` is one CloudFormation stack (`meritorder-demo-site`, us-east-1) with no servers: a private
S3 bucket behind CloudFront (Origin Access Control), an ACM certificate, DNS aliases, strict security headers and CSP
(`tests/test_demo_site.py` keeps it equal to `vite preview`'s), and a GitHub OIDC deploy role that trusts only pushes to
`main`. `.github/workflows/demo.yml` rebuilds the data, tests and deploys on pushes to `main` that change the
console, code or config, monthly on the 4th, and by hand; PRs build and test only. Setup, the role and the repository variables: [deploy/aws/README.md](../../deploy/aws/README.md).

**Cost:** about **$0.50 a month** (the Route 53 zone). CloudFront's free tier covers 1 TB and 10 million requests a
month: over a million 0.7 MB visits. Past it, about $0.085 per GB and $0.01 per 10,000 HTTPS requests (North America and
Europe, November 2026). Any static host works: serve `ui/dist-demo`, send unknown paths to `404.html`, send the CSP. For
GitHub Pages, build with `DEMO_BASE=/meritorder/ npm run build:demo`.

## License and privacy

- **AGPL-3.0.** Running it unchanged inside your organization adds no obligations. If you change it and people use your
  version over a network, offer them its source: point `console.source_url` (`MERITORDER_SOURCE_URL`) at your
  repository. The console footer and `GET /about` link there.
- The `-compressor` image includes NVIDIA's CUDA libraries under NVIDIA's license ([NOTICE](../../NOTICE)).
- **No phone-home.** Metrics stay with you (`/metrics`, your OpenTelemetry endpoint). The worker downloads public price
  and benchmark data and sends nothing about your traffic. With `billing.sources`, it reads your own cost data.

## Supply-chain security

A gateway holds every provider credential an organization has, so the repo keeps its supply chain tight:

| Area | Policy |
|---|---|
| **Dependencies** | A small core (FastAPI, uvicorn, httpx, pydantic, PyYAML, redis, asyncpg, PyJWT + cryptography, botocore, websockets, python-multipart, tinytag, uvloop, httptools) plus opt-in extras. SkyPilot lives only in the `-gpu` image, in its own environment. ClickHouse and Kubernetes are reached over plain HTTP, with no client library. New dependencies need a written justification |
| **Lockfile** | `uv.lock` with hashes. `exclude-newer` in `pyproject.toml` is a fixed cutoff a few days back, bumped deliberately |
| **Updates** | Renovate waits 7 days. `pip-audit` (pinned, `uvx pip-audit==2.10.1`) and `npm audit` in CI. npm dependencies pinned exactly, install scripts off |
| **Releases** | `.github/workflows/release.yml`, on a `v*` tag: three images for linux/amd64 and arm64 on `ghcr.io/therick/meritorder` (`<version>`, `<version>-gpu`, `<version>-compressor`, and their `latest`). Each carries an SBOM and provenance (`provenance: mode=max`) and is signed keyless with cosign. The workflow verifies what it published and fails otherwise. No chart or PyPI package is published |
| **Images** | `python:3.14-slim`, non-root (uid 10001); the chart adds a read-only root filesystem and drops all capabilities. Base images, Compose images and CI services pinned by digest, Actions by commit SHA; Renovate (`docker:pinDigests`, `helpers:pinGitHubActionDigests`) proposes updates. SkyPilot's own dependencies are not yet pinned |
| **Models** | The compressor and embedder load at a fixed Hugging Face commit with `trust_remote_code` off, and hold no provider keys |
| **Reporting issues** | `SECURITY.md`: GitHub's private vulnerability reporting |

### Verifying an image

Check that this repository's release workflow built and signed an image from a `v*` tag, and see what's inside. With
[cosign](https://docs.sigstore.dev/cosign/system_config/installation/) 2 and Docker Buildx:

```bash
IMAGE=ghcr.io/therick/meritorder:0.1.0      # or -gpu, -compressor; better, the digest (…@sha256:…) you deploy
cosign verify "$IMAGE" \
  --certificate-identity-regexp '^https://github.com/therick/meritorder/\.github/workflows/release\.yml@refs/tags/v' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
docker buildx imagetools inspect "$IMAGE" --format '{{ json .SBOM }}'        # the packages inside (SPDX)
docker buildx imagetools inspect "$IMAGE" --format '{{ json .Provenance }}'  # how and from which commit (SLSA)
```

An image built anywhere else (a fork, a laptop) fails `cosign verify`. Clusters can enforce this at admission with
Sigstore's policy-controller or Kyverno's `verifyImages`, using the same identity and issuer.
