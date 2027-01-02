# Live checks runbook

How to run each check that 0.2.0 waits for ([ROADMAP](../../ROADMAP.md#020-the-live-checks)): what to set up, what
to send, where to look, and what counts as a pass. The ROADMAP is the checklist; tick a box there, and move the row
in [Status](status.md), once a check passes.

Each check says what it costs, and where the docs set no bar, the pass given here is a proposal: record the
numbers either way.

Most cost cents; the GPU cycles cost a few dollars; the routing checks need weeks of
real traffic more than money. A few checks can't be run yet: [Blocked or no tool yet](#blocked-or-no-tool-yet) lists
them.

## Before you start

```bash
export GW=http://localhost:8080          # or the deployed gateway's HTTPS URL
export KEY=<an admin's API key>          # meritorder login --admin, or the console's Keys page
uv run meritorder check                  # which backends have credentials and answer
```

- **Pin a backend** with `X-MeritOrder-Backend: <name>`. Only admins may; anyone else gets a 403. Every reply says
  where it went in `x-meritorder-backend`, `x-meritorder-model` and `x-meritorder-cost-usd`.
- **Media requests** (`/v1/rerank`, `/v1/ocr`, speech, images) don't read the pin header. To force one provider, use a
  test team whose `allowed_backends` lists only it.
- **Keep the check's traffic apart** where a bill is compared: a separate provider key, workspace or project, so its
  line on the bill holds only the check.
- **Write down** the date, versions and result next to the ROADMAP item, as the earlier passes are.

## Providers

### Smoke test per provider

**Cost:** a few cents per provider.

```bash
uv run python scripts/smoke_providers.py --gateway $GW --key $KEY --backend gemini --backend xai
```

The script runs these tests on each backend's cheapest priced chat model:

- OpenAI format: plain, streaming, and a tool call;
- Anthropic format: plain and streaming.

It also runs an embeddings test on the cheapest embedding model, if the backend has one.

**Pass:** every row prints `PASS` and the script exits 0. That means non-empty text, usage present in the stream, a
tool call with its arguments, and a `message_stop` event.

| Backend | Turn it on | Note |
|---|---|---|
| `bedrock` | `AWS_PROFILE`/`AWS_REGION` or `AWS_BEARER_TOKEN_BEDROCK`, and `MERITORDER_BEDROCK=true` | Passed 29 December with Opus 5.5, a cache read on the second turn included |
| `bedrock-runtime` | The same, with `bedrock:InvokeModel` and `InvokeModelWithResponseStream` allowed | Passed 29 and 30 December with Sonnet 5.5, Sonnet 5.6 and Haiku 5.5: plain, streaming, tools, and a cache read on the second turn. Left: Fable 5.2 (AWS refuses it until the account turns on data retention), Opus 5.6 (the same), and an error in the middle of a stream |
| `vertex` (Claude) | `GOOGLE_CLOUD_PROJECT`, ADC or `GOOGLE_APPLICATION_CREDENTIALS`, `MERITORDER_VERTEX=true` | A 429 means no Model Garden quota for Claude yet |
| `gemini` | `GEMINI_API_KEY` | Has embedding routes too |
| `xai` | `XAI_API_KEY` | One route: `grok` |
| `deepseek`, `moonshot`, `zai`, `minimax` | `DEEPSEEK_API_KEY`, `MOONSHOT_API_KEY`, `ZAI_API_KEY`, `MINIMAX_API_KEY` | **No routes yet**: the script skips a backend with none. Run `uv run meritorder models discover --backend deepseek`, then add a priced route under the model in `config/models-open.yaml` (the comment at its top shows the shape) |

### Gemini: thinking level, thought signatures, mid-stream errors

**Cost:** cents. Run once with `gemini` (a key) and once with `vertex-gemini-native` (`MERITORDER_VERTEX_GEMINI_NATIVE=true`).
`vertex-gemini` goes through Google's OpenAI-compatible endpoint and doesn't test these.

1. **Thinking level.**

   ```bash
   curl $GW/v1/chat/completions -H "Authorization: Bearer $KEY" -H "X-MeritOrder-Backend: gemini" \
     -H "Content-Type: application/json" \
     -d '{"model":"gemini-flash","reasoning_effort":"low","messages":[{"role":"user","content":"Is 221 prime?"}]}'
   ```

   **Pass:** a 200 with `reasoning_content`. Then try `high`: it should take longer and use more reasoning tokens.
2. **Thought signatures.** Send a request with a tool (the smoke script's `get_weather` will do).
   - The reply's `tool_calls[].extra_content.google.thought_signature` should be set.
   - Send the assistant turn back with a tool result. **Pass:** a 200.
   - Send it again with the signature removed. **Pass:** still a 200, because the gateway fills in Google's skip
     value. A 400 naming `MISSING_THOUGHT_SIGNATURE` fails.
3. **Mid-stream errors.** There's no way to cause one on purpose, so watch for one (a quota 429 during a long stream).
   **Pass:** the stream ends with an error event, then the usage so far, then `[DONE]`. The ledger row has
   `usage: estimated`.

### Responses API stored mode on OpenAI

**Cost:** cents.

**Setup:**
- `responses_store: true` on the `openai` backend (it's commented out in `config/meritorder.yaml`).
- `MERITORDER_RESPONSES_KEY`.
- A test team with `stored_responses: {enabled: true, retention_days: 1}`.

**Steps:**
1. Chain three turns with `POST /v1/responses`, each giving the last one's `previous_response_id`.
   **Pass:** `GET /v1/responses/{third id}/input_items` lists the earlier turns' items.
2. Expired at OpenAI: give a `previous_response_id` that OpenAI no longer has.
   **Pass:** a 200. The gateway resends the whole conversation after OpenAI's 400 or 404.
3. Delete mid-chain: `DELETE /v1/responses/{second id}`, then chain from the third.
   **Pass:** a 404 saying the response "was deleted or has expired". OpenAI's dashboard no longer lists the
   second response.

### Claude's web search

**Cost:** $10 per 1,000 searches, plus tokens. Set `max_uses` in the tool to cap a test.

**Steps:**
1. Anthropic format: send a `web_search_20250305` tool, pinned to `anthropic`.
2. Codex: `web_search = "live"` with a Claude model (see [Codex](#codex-cli)).
   - **Pass:** search results come back cited, and the ledger row counts the searches.
   - On Bedrock the tool is dropped and named in `x-meritorder-dropped-tools`.
3. An organization that hasn't enabled web search: use a key from an org with it off in the Claude Console.
   Nothing handles this case yet. **Pass:** the request fails with a clear error, not a 500 or a hang. Record what
   Anthropic sends back.

### Media

| Provider | Setup | Request | Pass |
|---|---|---|---|
| Azure Document Intelligence | `MERITORDER_AZURE_DOCINTEL=true`, `AZURE_FOUNDRY_ENDPOINT`, `AZURE_FOUNDRY_API_KEY` | `curl $GW/v1/ocr -H "Authorization: Bearer $KEY" -F file=@scan.pdf -F model=azure-read -F include_words=true`, then again with `azure-layout` | `pages`, `text` and `usage_info.pages_processed`; `x-meritorder-ocr-provider` names Azure. Read is $1.50 per 1,000 pages, layout $10 per 1,000 |
| Cohere | `COHERE_API_KEY`; a test team with `allowed_backends: [cohere]` | `curl $GW/v1/rerank -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"model":"rerank-fast","query":"capital of France","documents":["Berlin is in Germany.","Paris is the capital of France."],"top_n":1}'` | Paris first; `x-meritorder-backend: cohere` (without the team limit it may go to OpenRouter) |
| Voyage | `VOYAGE_API_KEY`; a team with `allowed_backends: [voyage]` | The same, with `"model":"voyage-rerank"` | The same, with `voyage` |
| Jina | `JINA_API_KEY` | **No route yet**: add a rerank route to `jina` in `config/models-media.yaml` first | The same, with `jina` |

## Bills and batches

### Anthropic caching savings against the bill

**Cost:** cents of traffic. You'll need an Anthropic admin key.

**Setup:**
- `ANTHROPIC_ADMIN_KEY`.
- In config, a bill source: `billing.sources: {anthropic: {type: anthropic, workspace_ids: [<test workspace>]}}`.

**Steps:**
1. Run a few multi-turn sessions through the test workspace's key. The `anthropic` backend caches for 5 minutes, and
   for an hour in long sessions where that pays.
2. Wait a day; Anthropic's day settles after one. Then fetch the bill:
   `curl -X POST $GW/v1/reports/bills/refresh -H "Authorization: Bearer $KEY"`.
3. In Reports → Bills, compare recorded and billed cache reads and writes for that day (`billed_by_kind`).
4. Compare `GET /v1/reports/summary?group_by=day` against what the bill implies.

**Pass:** cache tokens match the Claude Console. Recorded and billed agree within 5% or $1, so no alert fires.

### Each provider's cost data in Reports → Bills

**Cost:** free, except AWS Cost Explorer at $0.01 a request (about $5 a month) and GCP's query, billed to
`query_project`.

Add one source at a time under `billing.sources`; [Reporting](../guides/reporting.md#checking-costs-against-the-bills) shows the full example.

| Source `type` | Credentials | Needs |
|---|---|---|
| `anthropic` | `ANTHROPIC_ADMIN_KEY` | `workspace_ids` or `api_key_ids` |
| `openai` | `OPENAI_ADMIN_KEY` (an org owner's) | `project_ids` |
| `aws` | The AWS credential chain | `ce:GetCostAndUsage`, `ce:GetDimensionValues` |
| `aws_cur` | The AWS credential chain | `export: s3://…`; `s3:ListBucket`, `s3:GetObject`. Parquet exports need the `parquet` extra, which the Docker image lacks. The first refresh takes about a day |
| `gcp` | ADC | `table: proj.dataset.gcp_billing_export_v1_…`; BigQuery Data Viewer and Job User |
| `azure` | DefaultAzureCredential | `scope: /subscriptions/<id>`; Cost Management Reader |
| `azure_export` | DefaultAzureCredential or a SAS | `export: https://<account>.blob.core.windows.net/…`; Storage Blob Data Reader |

A source can't be listed twice for one account: `aws` with `aws_cur`, or `azure` with `azure_export`.

**Steps:**
1. Refresh with `POST /v1/reports/bills/refresh`. The reply gives each source's result: ok or error, the lines it
   read, and `complete_through`.
2. Read the comparison with `meritorder usage --bills` or in Reports → Bills.

**Pass:** each source is ok. Settled days have per-model rows of recorded against billed, and any unmatched lines
are explained. Days settle after 1 day (Anthropic, OpenAI), 2 (AWS, GCP) or 3 (Azure).

### A broken-off stream against the bill

**Cost:** cents.

1. Use a separate provider key, filtered in its bill source with `api_key_ids` or `workspace_ids`.
2. Start ten or so long streams and kill `curl` part way through each.
3. Find the rows: `GET /v1/reports/requests?tag=usage=estimated&status=499`. The prompt is estimated high (all as
   uncached input) and the output low (the streamed text's tokens).
4. After the day settles, compare the rows' total with the key's line on the bill.

**Pass:** no threshold is set. Record the gap: it tells us whether the estimate's lean is the right way round and how
big it is.

### Each provider's batch API

**Cost:** about half the live price for a handful of requests (Moonshot 40% off, xAI 20% off its listed models).
Bedrock needs at least 100 records.

**Setup:**
- `MERITORDER_BATCH_KEY`, the same on every gateway and worker.
- The worker must be running, because it polls and settles the jobs.
- Write a `req.jsonl` of 3–5 lines, each `{"custom_id", "method": "POST", "url": "/v1/chat/completions", "body"}`.
  Name a model that only the provider you're testing serves.

```bash
uv run meritorder batch submit req.jsonl --watch
uv run meritorder batch results <id> --out results.jsonl
```

Or over HTTP: `POST /v1/files` (`purpose=batch`), then `POST /v1/batches`; or `POST /v1/messages/batches` in
Anthropic's format.

**Pass, for every provider:**
- Results come back in the client's format.
- Each line has a ledger row with `service_tier: batch` at the batch price.
- The batch's `meritorder` field shows the estimate and the actual cost.
- The provider's console shows the job tagged `mo-<job id>`.
- After `batches.retention_days`, the provider's copy is gone.

What else to check per provider:

| Provider | Check |
|---|---|
| Bedrock | Set `batch.bucket: s3://…` and `batch.role_arn`. Input lands at `<prefix>/<batch>/<job>/input.jsonl` and results are read from `*.jsonl.out` under `output/`. The role needs `iam:PassRole`. |
| Azure | A global-batch or data-zone-batch deployment as the model; the v1 API's dotted `expires_after.*` fields; expiry 14 to 30 days |
| Gemini API | Each output line has `key` and `response` or `error`; an embeddings batch's pieces join into one reply per request |
| Vertex AI | Set `batch.bucket: gs://…`. Output lines carry the key in `request.labels.meritorder_key` |
| Moonshot | The `1d` window; temperature, top_p, n and penalties are stripped |
| xAI | A batch of more than 500 lines (it's sent in pieces) and results over 1,000 (they're paged); a model xAI doesn't discount needs `price.batch` on its route |

## Coding agents

### Codex CLI

**Cost:** a normal coding session.

**Setup:**
1. `uv run meritorder setup codex --model auto`, or `--model <name>`.
2. Before running it, copy your real `~/.codex/config.toml`. The command keeps a `.bak` and refuses invalid TOML.

**Pass, for setup:** your other keys and tables are untouched, and Codex starts on the `meritorder` provider.

**Steps:**
1. **Over WebSocket.** Do a real multi-turn task.
   - Watch `meritorder_responses_websocket_total` on `/metrics`. `event="local_chain"` should climb: turns are
     rebuilt from the open connection.
   - A `previous_response_not_found` means Codex fell back to resending everything.
   - A proxy in front must pass WebSocket upgrades.
   - Codex logging "Model metadata for auto not found" is expected.
2. **OpenAI's `namespace` and `tool_search` tools.** Run with a GPT model on the `openai` backend.
   **Pass:** no 400, and calls come back as `function_call` with a `namespace`, or as `tool_search_call`.
3. **`apply_patch` on Claude or Kimi.** Use `codex -m claude-sonnet`, or `-m kimi-k3.1`, on a task that edits
   several files. The grammar goes into the tool's description.
   **Pass:** the patches apply cleanly across the session. Record any malformed patch and the model that wrote it.

### pi

**Setup:** run `uv run meritorder setup pi`, then in pi pick "auto (Merit Order)" with `/model`.

**Pass:** a real coding session works end to end, and the session stays on one backend. Check the ledger rows for
that session's `x-session-id`.

### rtk alongside

Set up `rtk-oss` for Claude Code, Codex and pi ([how](../guides/connect-your-tools.md#shorter-command-output-with-rtk)).
In each, have the agent run one failing and one passing test. **Pass:** the task's coding outcomes show one failed and one
passed run. rtk's formats were taken from its source, so note its version.

## Sign-in and MCP

### `meritorder login` and Entra bearer tokens

The console's Microsoft sign-in, group mapping and SCIM passed on 8 Dec. What's left:

1. **Browser.** Run `uv run meritorder login --gateway $GW`, sign in with Microsoft and allow the computer. **Pass:** it
   prints "Signed in to", `meritorder token` prints an `mo-app-` token, and a model call with it works. Change
   `expires_at` in `~/.config/meritorder/sign-in.json` to `0`: `meritorder token` prints a new one without a browser.
2. **Device code.** On the Entra app, turn on "Allow public client flows". Run `uv run meritorder login --device --gateway $GW`.
   **Pass:** it prints "Logged in as <you> (team <team>)", and the key is saved in `~/.config/meritorder/api_key`.
3. **Entra token as the bearer.** Get a token whose `aud` is the app's client ID, or `auth.oidc.audience`:

   ```bash
   az account get-access-token --scope api://<client id>/.default --tenant <tenant id>
   ```

   The app needs an exposed API scope for this. Call `/v1/models` with that token.
   **Pass:** a 200 as you. An expired token, or one for another audience, gets a 401.

### Google Workspace and Google Groups

**Setup** ([Access and budgets](../guides/access-and-budgets.md)):
- An Internal consent screen, and a "TVs and Limited Input devices" OAuth client.
- `MERITORDER_OIDC_ISSUER=https://accounts.google.com`, with the client ID and secret.
- `MERITORDER_OIDC_HOSTED_DOMAINS`. It's required: the gateway won't start without it.
- For groups:
  - The Cloud Identity API turned on.
  - A service account with no IAM roles, given the Groups Reader admin role in the Admin console.
  - `MERITORDER_GOOGLE_GROUPS=true`.

**Steps:**
1. `meritorder login`, then approve at google.com/device.
2. On the People page, the Google groups column should show that Google answered.
3. Remove someone from a mapped group. **Pass:** every gateway sees the change within about 2 minutes.
4. Do it on Business and on Enterprise. Enterprise follows nested groups and Business doesn't.

### MCP sign-in on a deployed gateway over HTTPS

**Setup:** behind the load balancer, set `FORWARDED_ALLOW_IPS` to the balancer's addresses. Without it the
metadata says `http`, the resource check fails, and sign-in breaks.

**Steps:**
1. **Sign in.** Run `claude mcp add --transport http <server> https://<gateway>/mcp/<server>`, then
   `claude mcp login <server>` and Allow in the console. Do the same with `codex mcp add` and `codex mcp login`.
2. **Refresh.** Access tokens last an hour, with no setting to shorten that. Leave a session idle past an hour and
   use a tool, or call `POST /oauth/token` with `grant_type=refresh_token`.
   **Pass:** the tool works after the refresh. Reusing the old refresh token gets `invalid_grant`.
3. **Sign out.** `claude mcp logout` revokes the grant. `codex mcp logout` only forgets Codex's copy, so use My usage →
   Sign out for Codex. `GET /v1/me/agents` should no longer list it.
4. **Servers that need a credential.** Add one server with `auth: api_key` (`value_env: MERITORDER_MCP_…`) and one
   with `forward`. **Pass:** tools work. A refused credential shows as a 502 naming the server.

## GPUs

### The SkyPilot cycle on Lambda

**Cost:** 45–75 minutes of one A10, about $1–1.60. The script prints the worst case first and won't start without
`--yes-spend`.

**Setup:**
- `MERITORDER_SKYPILOT_SMALL=true` in `.env`.
- In `compose.yaml`, uncomment the controller's `sky-state` volume and the `~/.lambda_cloud` mount. Mount only the
  clouds you use: their credentials are copied to every replica.
- Check with `docker compose exec controller sky check`.

```bash
docker compose --profile gpu up -d
uv run python scripts/skypilot_check.py --gateway $GW --key $KEY --yes-spend
```

**Pass:** it exits 0, which means all of these held:
- the replica got warm;
- three pinned requests got a 200;
- the replica refused a request with no key, one with a wrong key, and `/metrics`;
- after scaling to zero, the cluster was gone from SkyPilot and from Lambda's instance list;
- the machine deleted itself within the lease, plus autostop, plus 10 minutes after the controller stopped;
- its cleanup left nothing.

### Another cloud

Run the same script with `--cloud <cloud>`. It prints the YAML to set when the deployment doesn't match.

The script doesn't cover these, so test them by hand on the GPUs page:
- **Spot preemption:** `use_spot`, then watch for the preemption in the activity log.
- **Scale-out:** `max_replicas` above 1, under load.
- **Drain:** Stop (drain first).
- **Prices against the bill:** in Reports → Bills. Only AWS, GCP and Azure machines are matched, by their
  `meritorder-deployment` tag; Lambda takes no tags.

### Vast without the tunnel

**Cost:** under a dollar, for one small GPU for about half an hour. Set `max_gpu_usd_per_hour` in the
safeguards first; it covers every GPU deployment.

This is plain HTTP over the internet, so send only made-up prompts, from a test install or with a
`MERITORDER_GPU_KEY` you change afterwards.

1. Use the `-gpu` image, or install `vastai-sdk` 1.0 or later next to SkyPilot.
2. On a test backend, set `serve.clouds: [vast]` and `serve.vast_direct: true`, with a small model, and scale it to one.
3. Send a request pinned to the backend, then the same request straight to the replica's address without a key.

**Pass:** the GPUs page shows a public address and no tunnel, the pinned request answers, and the one without a key is
refused. If the controller logs that Vast mapped no public port, that host had none open: note it and try another. How
often that happens is part of the result. Afterwards, nothing is left in Vast's instance list.

### Azure's self-delete with a scoped service principal

**Setup:**
1. Create a service principal that is Contributor on the subscription only.
2. Sign in with `az login --service-principal`.
3. Mount `~/.azure` writable for the controller.

**Run:** `skypilot_check.py --cloud azure`. Its step 5 is the self-delete.

**Pass:** the VM deletes itself with the principal's rights, not a copied personal login. Spot VMs are stopped
rather than deleted, and the controller then removes them.

### Weights cache and fast loaders

**Setup:**
- `serve.weights_cache: volume` and `weights_cache_infra: runpod/<region>/<dc>` (or `kubernetes`), with
  `weights_cache_gb`.
- On Kubernetes, also set `weights_cache_usd_per_gb_month`, or the volume's price shows as unknown. A PVC must be RWX
  when `max_replicas` is above 1.

**Pass:** the second start skips the download. Compare the start phases the script prints, and the GPUs page's
"started in". `meritorder gpu volumes` lists the volume; nothing deletes it for you
(`meritorder gpu volumes delete <name> --yes`). RunPod is about $0.07 per GB a month.

**Loaders:** try `serve.load_format: runai_streamer`, then `fastsafetensors`, with gpt-oss-20b's MXFP4 weights.
**Pass:** the weights-load phase is shorter, and requests still succeed.

### Real vLLM beyond one start

- **Other models:** change `serve.model`, `image` and `vllm_args`. The exact `vllm serve` line is in
  [GPUs](../guides/gpus.md).
- **Shutdown:** Stop should send SIGTERM, then SIGKILL after 30 s, and leave no orphaned process.
- **Replica affinity:** with two replicas and real sessions, `meritorder_gpu_cache_turns_total` should climb and
  `meritorder_gpu_replica_unreachable_total` stay flat.
- **KV events:** `kv_events: true` (the controller needs the `kv-events` extra, and vLLM 0.30 or later).
  **Pass:** per-session cache notes come from events, not ones marked *estimate*.
- **Batch preemption:** send a GPU batch, then live requests. **Pass:** live requests' time to first token stays near
  normal while the batch runs. Batch work runs at priority 20 and live at 0, under `--scheduling-policy priority`.
  Record the numbers.

## Kubernetes and Helm

### On a real cluster

**Reuse what `scripts/kind/` does:**
1. Install the chart: `helm upgrade --install mo charts/meritorder -f <values> --set-file configFiles.meritorder\.yaml=<config>`.
2. Run the checks: `KUBECONFIG=… uv run python scripts/kind/check.py`.
3. The checks expect the `meritorder` and `gpus` namespaces, `svc/mo-meritorder`, and its dev key in
   `MERITORDER_DEV_KEY`.
4. Swap kind's fake GPU and fake vLLM for real ones.

**Still to check by hand:**
- **The sweep:** not covered by `check.py`.
- **llm-d:** the backend's endpoint must be the Gateway's `/v1` URL. **Pass:** requests go through the endpoint
  picker.
- **Device plugin and cluster autoscaler:** a replica that's `Unschedulable` waits for a node, up to 45 minutes.
  **Pass:** a node appears and the replica starts.
- **NetworkPolicies:** set `networkPolicy.enabled`, and run on a CNI that enforces them.
- **EKS, GKE and AKS sign-in:** run the controller outside the cluster, with `kubernetes.kubeconfig` and `context`, so
  it signs in through `aws eks get-token`, `gke-gcloud-auth-plugin` or `kubelogin`.

### Helm with External Secrets, Reloader and workload identity

On AWS, applying [`deploy/aws/production`](../../deploy/aws/production/README.md) sets all of these up (with EKS Pod
Identity as the workload identity); its first apply is this check.

**Values to set:**
- `externalSecret.enabled`, with its `secretStoreRef` and `dataFrom`. The recipes are in
  [Deployment](../guides/deployment.md).
- `secrets.reloadOnChange: true`.
- `serviceAccount.annotations` for IRSA, GKE or AKS. AKS also needs `podLabels: {azure.workload.identity/use: "true"}`.

**Pass:**
- The synced Secret appears.
- Changing a value in the store, then forcing a sync, rolls the pods.
- A keyless Bedrock, Vertex or Azure call succeeds.

## Scale

### Load against Redis and Postgres over a real network

**Cost:** $0, because the provider is a built-in fake.

Point the worker at the load balancer with `MERITORDER_GATEWAY_URL`, then start a ramp from the console's Load test
page, or:

```bash
curl -X POST $GW/v1/admin/load-tests -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"mode": "ramp", "team": "default", "body": "mixed", "start_concurrency": 4, "max_concurrency": 512}'
```

Run it again with one more gateway replica.

**Pass:** capacity rises with the replica, and every replica gets a share. If capacity doesn't rise, Postgres or Redis
is the limit: record which, and its pool settings (`MERITORDER_DB_POOL_SIZE`, `MERITORDER_REDIS_MAX_CONNECTIONS`).

### ClickHouse at hundreds of millions of rows

**Setup:** a throwaway Postgres (migrated) and the ClickHouse to test. The script reads `MERITORDER_DATABASE_URL`,
`MERITORDER_CLICKHOUSE_URL` (`https://<host>:8443` for Cloud), `_USER` and `_PASSWORD`.

```bash
uv run python scripts/bench_ledger.py seed --rows 20000000 --days 365      # into Postgres
uv run meritorder worker --backfill                                        # Postgres's hourly rollup
time uv run meritorder clickhouse backfill                                 # the copy into ClickHouse
uv run python scripts/bench_ledger.py grow --database meritorder_x10 --times 10   # 200M rows, in ClickHouse only
uv run python scripts/bench_ledger.py reports --database meritorder_x10
uv run python scripts/bench_ledger.py sizes
```

**Pass:** report times stay close to the 60M-row baseline in [Reporting](../guides/reporting.md). ClickHouse Cloud is
charged by the hour, so tear it down after.

**A replicated cluster across machines:** run the same steps with `MERITORDER_CLICKHOUSE_CLUSTER` set, on three servers
and Keeper ([what it needs](../guides/reporting.md#a-replicated-cluster)). Stop one server during the backfill, then
start it again. **Pass:** the backfill finishes, the server catches up, and `meritorder clickhouse status` shows the
copy keeping up. Leave the setting unset on ClickHouse Cloud.

## Routing and quality on real traffic

These need weeks of real traffic, and most need the learned router recording: `routing.learned.mode: shadow`.

| Check | Turn on | Where to look | Pass |
|---|---|---|---|
| Token calibration | Always on | Models → Models and routes: the ×ratio per model; `meritorder_token_ratio` | Each model used is calibrated (3 or more full samples), and its ratio is steady. Record the ratios and spreads |
| Success chances | `routing.success.mode: shadow` | Reports → Learned router → Expected total cost: predicted against seen success by band, Brier score | Predicted and seen agree by band; the fitted layer beats the prior by more than 2 standard errors before it routes |
| What a failure puts at stake | `human_cost_usd` per team | The same panel: expected against actual cost per task | Failed tasks don't cost more than the stronger model would have. Record a measured time per failure if you can |
| Outcome signals | Learned router recording | Reports → Learned router: signal rates; `meritorder router report` | Each signal fires often enough to train (200 with a signal). With judged labels on, signals catch more bad answers than they flag good ones (J clearly above 0) |
| Coding signals | The same, with Claude Code, Codex and pi in use | Reports → Levels, by `client:` tag | Each agent's signals show up (tests, edits, exit codes) |
| Exploration | `teams.<t>.exploration.enabled` | Reports → Levels → "Is each level right for the work?" | 200 task starts per side within a quarter. "No failure signal" lines up with judged "good enough" |
| Pause share | Always on | Reports → Learned router → Pauses between turns; `meritorder router report`; `meritorder_session_pause_share` | The measured share isn't far from the 0.10 prior |
| Judged labels | `teams.<t>.judged_labels`, with `max_usd_month` | Reports → Learned router → Judged labels | Cost is near the estimate (`POST /v1/admin/judged-labels/estimate`); order bias about half; agreement with people, by hand (see below) |
| Measured scores | `uv run meritorder eval --models a,b --max-cost N` | Models → Evals | 10 or more graded hard tasks per type; the routing score falls inside the measured range. **The estimate comes first, and real runs have cost up to 3× it** |
| Compression | The compressor service; `teams.<t>.compression.model.enabled` | `scripts/bench_compressor.py --url http://127.0.0.1:8090 --pid <pid>` on an NVIDIA GPU and an x86 CPU | p95 under the 1-second deadline at 16k characters. See the next row for agents' success |
| Compression and agent success | `teams.<t>.compression.holdout: 0.2`, with the learned router recording | Reports → Compression; `meritorder usage --compression` | A verdict of *helps*, with 100 or more sessions on each side (a 10% difference in cost takes about 2,800). Do it for `commands` alone before turning that on widely |

## Blocked or no tool yet

Found while writing this runbook. Each needs a change before its check can run, or can only be done by hand.

| Check | What's missing |
|---|---|
| Fable 5.2 and Opus 5.6 on Bedrock | The account's data retention has to be turned on first |
| DeepSeek, Moonshot, Z.ai, MiniMax | No model routes on these backends; add them after `meritorder models discover` |
| Jina | No rerank route |
| Judges against people | Judged labels are only compared with outcome signals; nothing records a person's label |
| Claude web search, org without it | No handling written; the check finds out what happens |
| Broken-off streams | No pass threshold; the check measures the gap |
