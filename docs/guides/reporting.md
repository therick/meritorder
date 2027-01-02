# Reporting

What was spent, what was saved and why, by whom and when. Every request becomes one ledger row in Postgres; reports,
the console, exports and alerts all read from it. Reports never contain prompt or response content.

![Reporting data flow: the gateway writes one ledger row per request to Postgres. The worker keeps hourly rollups, alerts and bill comparisons, and can copy rows to ClickHouse for long ranges. The reports API serves the console, the CLI and exports. Metrics go to Prometheus and OpenTelemetry.](../img/reporting-data-flow.svg)

Your own spend, from the CLI:

```bash
meritorder usage                    # your spend this month
meritorder export --format csv --start 2026-10-01 --end 2026-11-01 --out october.csv
```

Or the API the console is built on:

```bash
curl -H "Authorization: Bearer $MERITORDER_API_KEY" "https://llm.example.com/v1/reports/summary?start=2026-11-01&group_by=team"
```

Every report says which store answered it, Postgres or ClickHouse: `answered_by` in the JSON and the
`x-meritorder-answered-by` header.

## Savings that stand up to scrutiny

If finance finds one inflated number, they stop trusting the whole dashboard. So savings are measured against a
counterfactual and split by cause, never blended.

**A baseline per team**: what you'd have done without Merit Order.

```yaml
baseline_model: claude-sonnet       # everyone's default: API price, no proxy-added caching
teams:
  platform:
    baseline_model: claude-opus     # a team that would have used Opus
```

**Savings by cause.** Causes are computed in a fixed order, each against the result of the previous step, so they add
up exactly to baseline − actual with no double counting:

| Order | Cause | How it's counted |
|---|---|---|
| 1 | **Routing** | Baseline model's API cost − served model's API cost, both without caching we added |
| 2 | **Prompt caching** | Discount from cache breakpoints *we added*, minus cache-write premiums we paid (1-hour writes at their own price). Caching the harness set up itself isn't counted, nor caching added to evals or judged labels |
| 3 | **Self-hosting** | Served model's API cost − what the GPUs cost: per request its share of GPU time; for the organization the GPU time accrued, idle included ([below](#gpu-time-in-spend)). Can be negative. For batch work on a GPU, its batch price − the share |
| 4 | **Batch discount** | Served model's API cost − the same tokens at its batch price, for requests through a provider's batch API. Kept apart because a client could get it directly |
| 5 | **Compression (rules)** | What the tokens the rules removed from tool results would have cost on the served model: new tokens at input price, older history at cache-read price, including any long-prompt tier avoided |
| 6 | **Compression (model)** | The same for what model-based compression removed from what the rules left. Or for the lines line picking left out, less what picking them cost (a pick's own row is negative). Requests are tagged `compression: rules`, `lines` or `model`. Whether whole sessions end up cheaper is [measured apart](caching-and-sessions.md#does-it-help) |
| 7 | **Response cache** | What the request cost the first time, for each one answered from the response cache (not for evals or judged labels) |

A GPU request's batch price is what a provider's batch API would have charged: its fallback route's, else the model's
API route's (listed batch price, or that provider's discount: Moonshot 40%, xAI 20%), else half the API price.

**Edge cases that keep it honest:**

- **A refused attempt.** When a model refuses an `auto` request and another answers, the refusal's row has a baseline
  of $0 and its whole cost as negative routing savings; only the answer carries the baseline. Each row still adds up.
- **A baseline with no known price** makes no routing claim: the baseline is the served model's cost.
- **Escalation.** The first request of an escalation takes the failed attempt's baseline off its own, so its routing
  savings can be negative: that attempt wouldn't have happened without Merit Order.
- **List price on every row.** `list_cost` (served model at list price, no caching) lets you compute savings against
  list price from the API or an export; the console doesn't show it.
- **Negotiated prices.** A `price:` on a route replaces the list price. For 12% off Claude Sonnet:
  `price: {input: 1.76, output: 8.8, cache_read: 0.088, cache_write: 2.2, cache_write_1h: 3.52}`. Give the cache
  prices too: left out, cache reads cost 10% of input, writes the input price, 1-hour writes twice the input price.
- **Checked against the bills.** The worker compares the ledger with each provider's own cost data
  ([below](#checking-costs-against-the-bills)).

### Estimated rows

A stream that breaks off still cost something, but OpenAI-format backends report usage only in the last chunk, and
Claude's first event counts one output token. So a client that went away (499), a broken or cut-off stream (502), a
provider error mid-stream (500, 429, 529), or a 200 reply without usage would look nearly free. For those rows the
gateway fills in what the provider didn't say:

- **The prompt**, when no count came: the request's calibrated estimate, less what compression removed, all as
  uncached input (so it leans high).
- **The output**, when no count came: the text, reasoning and tool calls that streamed (so it leans low).
- **Hosted calls** that streamed before the count: OpenAI's hosted-tool calls and Claude's web searches, each at its
  price, a code interpreter at its container size.

A count the provider did send is kept as is; the estimate only fills a gap. The row is tagged `usage: estimated`, and
costs, savings, counters and budgets use it like any other (Breakdown → Tag → `usage` shows how much is estimated).
Estimates never calibrate the token estimator. A row is also tagged `usage: estimated` when a code-interpreter
container's size couldn't be found ([Access and budgets](access-and-budgets.md#what-gets-charged)); such a row waits
for the lookup, so it can appear a few seconds after the reply.

## GPU time in spend

A self-hosted GPU bills for every hour its replicas run, busy or not, but the ledger has one row per request. So spend
is counted in two parts ([decision 64](../decisions/064-gpus-counted-at-cost-to-run.md)):

- **Each GPU request** carries its share in `actual_cost`: its tokens at the deployment's
  `capacity_tokens_per_second`, at the hourly price. Its team and person pay that share.
- **The GPU's own cost** is the replica time the capacity controller accrues every cycle (`gpu_usage`): starting,
  idle and draining included, plus weights cache volumes. For the organization this replaces the shares.

```text
total spend   = the ledger + GPU idle
GPU idle      = GPU time accrued − the shares of the requests served on those GPUs
self-hosting  = (per request: API cost − share) − GPU idle
              = API cost the GPU-served requests avoided − what the GPUs cost
```

"GPU idle, unallocated" belongs to no team (the controller runs GPUs from everyone's demand), so it shows only at
organization level:

| Report | Where GPU idle goes |
|---|---|
| By day, hour or month, and totals | Into each period's spend, GPU column and self-hosting cause |
| By backend | Into the GPU backend's row: its spend is what it cost to run |
| By team, person, model or tag | A row of its own, `GPU idle, unallocated` |
| A lead's or person's view, or any report filtered to one | Not shown: their requests' shares only |

Summary rows have `api_cost`, `gpu_cost` (together `actual_cost`) and `gpu_idle_cost`. Only backends with GPU time
accrued in the period are set against it: a self-hosted backend no controller runs (your own vLLM with
`gpu_cost_per_hour` and no `serve:`) costs its requests' shares. If shares exceed GPU cost (capacity set too low), GPU
idle is negative and the total is still the GPU's cost.

Why it matters: a GPU up most of a day accrued $1.62 and served requests whose shares came to $0.0001. Counted by
shares, Dispatch said "−95%". Counted this way it says $1.62 spent (APIs $0 · GPUs $1.62), saved −$1.62.

## What's tracked

Spend (by user, team, tag, model, backend and hour, day or month, split into APIs and GPUs, with pace against
budgets), savings by cause, the GPU fleet (placement, load, burn, utilization, demand against cost, every state change
and admin action), routing (model mix, free upgrades, and per request the floor, the model served and `route_reason`),
caching (tokens read and written, hit rate, savings), operations (latency, time to first token, tokens/s, errors,
failovers), budgets (as admission counts them, and refusals by reason), bills, and batches (status, reservation
against actual cost, discount). Each batch request is also a ledger row (`service_tier: batch`, `batch_id`).

## Console views

| Page | Audience | Shows |
|---|---|---|
| **Dispatch** | Admins, finance, team leads | Spend today and this month (APIs · GPUs) against the cost without Merit Order, savings by cause, batch reservations. Live: the merit-order stack, the request feed (not finance), backend health (not finance), GPU fleet, what needs attention |
| **Reports** | Everyone, scoped to role | Overview, breakdowns by team, person, model, backend, day or tag; Requests (not finance); Batches; Levels; Work and Security ([Security](security.md)) (not users); Audit trail (admins); Refused, Learned router and Compression (admins, leads); Bills (finance, admins); CSV |
| **GPUs** | Admins, finance, team leads | Each deployment: replicas, price, uptime, load, sessions, burn, cost, demand coverage; stop, pin, stop-all (admins); activity log; what-if |
| **Controls** | Admins, finance | Org, GPU and team spend against budgets with projection; burn rate against its limit; safeguards and [kill switches](security.md#kill-switches) (admins) |
| **Backends** | Admins, team leads | Health, requests, errors, latency, time to first token, measured speed |
| **Models** | Admins | Routes, live prices and their source, held price changes, quality scores, token estimate accuracy, evals |
| **Teams** | Admins, finance, team leads | Each team's limits, policy and spend this month |
| **People, Keys** | Admins, team leads | Who's on which team, their spend and limits; API keys |
| **Tools** | Admins, team leads | MCP servers, their tools and calls ([Security](security.md)) |
| **Config** | Admins | Teams, Models, Backends, Routing, MCP, Access, Reporting (ClickHouse health), Help page, and the YAML; each save is a version |
| **Load test** | Admins | Load tests against a built-in fake provider |
| **My usage** | Everyone | Own spend, models used, budget remaining |

### Reports → Levels

Whether each level is too high or too low for the work, from your own traffic (decision 59), for admins and team
leads: `GET /v1/reports/levels/outcomes?days=30` (7, 30 or 90). It needs the learned router on (shadow is enough) and
teams that explore ([Routing](routing.md)). For each level it shows traffic and spend shares, and the success rate of
the served level, one down and one up, each task start weighted by 1 ÷ its arm's chance (dimmed under
`routing.benchmark.min_outcomes`, 200). A level is *too high* when the one below does at least 95% (`as_well`) as well
at the low end of its 90% interval, and *too low* when it's clearly under 95% of the one above.

Admins get recommendations: *Apply* writes `routing.level_map` (`POST /v1/admin/levels/apply`), *Dismiss*
(`POST /v1/admin/levels/dismiss`) holds until the evidence changes, and `routing.benchmark.auto_apply` lets the worker
apply those the learned router agrees with. Canaries (models newly cheapest or qualifying) and spend per day with
catalog changes marked appear below.

### The Requests view

Reports → Requests shows the ledger a page at a time, newest first. Filters run on the gateway over every row, and
live in the URL (`#reports/requests?team=eng&status=error`), so views can be shared.

- **Pages** of 25, 50, 100 or 200, with a match count: exact up to 10,000, then Postgres's estimate ("about").
- **Sort** by time (default), cost, savings or latency. Non-time sorts need a range of 7 days or less.
- **A row** opens its ledger fields: who, key, session, model asked for and served, level and reason, failed routes,
  costs, savings by cause, tags, status, latency. No content: the ledger has none.
- **Download CSV** streams every matching row with every ledger column and `savings_total`.

Scoping is applied after the filters, so no filter can widen it ([who sees what](#who-sees-what)).

`GET /v1/reports/requests` (JSON) and `GET /v1/reports/requests.csv` take the same optional, AND-ed parameters:

| Parameter | Matches |
|---|---|
| `start`, `end` | `ts` from `start` (inclusive) to `end` (exclusive): `YYYY-MM-DD` (midnight UTC) or ISO 8601 |
| `user`, `team`, `key`, `session`, `id` (the `x-meritorder-request-id`) | Exactly, clamped to the caller's role |
| `requested_model`, `served_model`, `backend`, `format` | The model asked for, the one that served, the backend, the client's API format |
| `status` | `success` (below 400), `error` (400+), a code (`429`) or a class (`5xx`) |
| `task`, `level`, `reason` | From `floor` (`coding:3`); `route_reason` contains this, ignoring case |
| `tag` | `name=value` or `name`; repeat for all-must-match |
| `min_cost`, `max_cost`, `min_savings`, `max_savings`, `min_latency`, `max_latency` | `actual_cost`, `savings_total` (USD), `latency_ms`, inclusive |
| `savings_cause` | `routing`, `caching`, `self_hosting`, `batch`, `compression`, `compression_model`, `response_cache`: rows where it isn't zero |
| `stream`, `batch`, `cache_hit`, `failover` | `true` or `false` |
| `sort`, `order` | `time` (default), `cost`, `savings`, `latency`; `desc` (default) or `asc` |
| `limit`, `cursor` | 1 to 1,000 (default 50); `next` or `prev` from a page. JSON only |

The JSON is `{rows, next, prev, limit, sort, order, total, total_exact, user, team, start, end, sort_range_days,
answered_by}`. Paging is by keyset on (sort value, `ts`, `id`), never offset, so new rows can't shift later pages. A bad
cursor is a 400. Indexes cover time, team, user, served model, key and session (schema migration 19; run
`meritorder migrate` in a quiet hour on a large ledger). Give a range when filtering by tag or reason. This view always
reads Postgres.

## Who sees what

A user sees their own usage; a team lead their team's, per person; finance all spend and savings but no per-request
detail (`/v1/reports/requests` and `/v1/console/feed` answer 403); an admin everything. Roles come from sign-in
([Access and budgets](access-and-budgets.md#people-and-teams)).

## Other ways to get reports

- **CLI:** `meritorder usage`; `meritorder usage --bills` (finance, admins); `meritorder usage --compression` and
  `meritorder router report` (admins, leads).
- **Weekly digests** per team, to a webhook (Slack, Teams, anything that takes JSON).
- **Alerts** to the same webhook and the console: budget thresholds (team, person, org, GPU), **spend spikes** (a
  person at 5× normal, usually an agent in a loop; [adjustable](access-and-budgets.md#organization-wide-safeguards)), GPU state changes and admin actions, provider outages and
  recoveries, changed prices or quality scores, a bill that differs from the ledger or can't be fetched, a new
  cheapest model at a level, and level recommendations. An alert the webhook didn't take is retried each cycle for up
  to a day (at most 100 kept). The console's list lives in Redis, so the worker and gateways must share one
  ([Deployment](deployment.md)). Team leads see alerts about their team and about shared things (backends, prices,
  scores); not organization-level ones.
- **Metrics** ([below](#prometheus-and-grafana)) and OpenTelemetry traces (a span per LLM call in GenAI conventions
  with cost, savings and backend; joins the client's `traceparent`; set `OTEL_EXPORTER_OTLP_ENDPOINT`).

## Exporting the ledger

`meritorder export` downloads one row per request (metadata only). Team leads get their team's rows, admins
everyone's. Finance sees aggregates only, so it uses `summary.csv`.

```bash
meritorder export --out ledger.jsonl                                   # this month so far, JSON lines
meritorder export --format csv --start 2026-10-01 --end 2026-11-01 --out october.csv
meritorder export --format parquet --start 2026-10-01 --end 2026-11-01 --out s3://finance/meritorder/2026-10.parquet
```

- `--start` is inclusive, `--end` exclusive (default: the first of this month to tomorrow).
- `s3://` targets use the standard AWS credentials; `MERITORDER_S3_ENDPOINT` for S3-compatible stores.
- Rows stream, so memory stays flat. A local file is written to `<out>.partial` and replaces the destination only when
  whole; a failed export leaves the destination as it was.
- In every CSV (`requests.csv`, `summary.csv`, `bills.csv`, `--format csv`), a cell starting with `=`, `+`, `-`, `@`,
  a tab or carriage return gets a leading `'`, so spreadsheets don't run it. JSON lines and Parquet keep values as is.
- **Parquet** needs the `parquet` extra: `uv sync --extra parquet`, or `pip install '.[parquet]'`. Row groups of
  100,000, Snappy-compressed; an empty range still gives a valid file.

| Columns | Parquet type |
|---|---|
| `id` | string (a UUID) |
| `ts` | timestamp, microseconds, UTC |
| `user_id`, `team`, `key_id`, `session_id`, `client_format`, `requested_model`, `floor`, `route_reason`, `served_model`, `upstream_model`, `backend`, `backend_kind`, `error`, `service_tier`, `batch_id`, `failed_over` | string |
| `tags` | map of string to string (CSV: a JSON object in one column) |
| `status`, `latency_ms`, `ttft_ms`, `pages` | int32 |
| `input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `output_tokens` | int64 |
| `units` (media: seconds, characters, images or documents) | double |
| `stream`, `upgraded`, `proxy_cache` | boolean |
| `actual_cost`, `served_api_cost`, `baseline_cost`, `list_cost`, `savings_*` | double, USD |

## Checking costs against the bills

Computed costs can be wrong: a price list error, tokens counted differently, a discount or tier the list doesn't show.
So the worker fetches each provider's own cost data and compares it with the ledger by provider, model and UTC day.

| Source | What it reads |
|---|---|
| `anthropic` | The Usage and Cost Analytics API (`/v1/organizations/analytics/cost` and `/usage`) |
| `openai` | The organization Costs API (`/v1/organization/costs`) per day and line item, with token quantities |
| `aws` | Cost Explorer (`GetCostAndUsage`): Bedrock by model and inference type, credits, GPU costs by tag |
| `aws_cur` | AWS Data Exports' CUR 2.0 files in S3 (gzipped CSV or Parquet), by manifest: every line item |
| `gcp` | The Cloud Billing export to BigQuery: cost and credits per day, service and SKU; GPUs by label |
| `azure` | The Cost Management Query API: cost per day, service and meter; GPUs by tag |
| `azure_export` | Cost Management exports in Blob Storage (FOCUS or actual/amortized; CSV or Parquet); Claude in Foundry by model from record tags |

`aws`/`aws_cur` and `azure`/`azure_export` read the same bill two ways: use one of each pair per account (the config
refuses overlaps). Cost Explorer needs only IAM but costs $0.01 a request (about $5 a month at the default schedule);
CUR needs a one-time export but has every line item. Azure's Query API needs no storage but is throttled; exports are
the way to read Claude in Foundry by model.

```yaml
billing:
  refresh_hours: 6
  lookback_days: 40
  alert_pct: 5                  # percent of what the ledger recorded
  alert_min_usd: 1
  sources:
    anthropic: {type: anthropic, workspace_ids: [wrkspc_01...]}             # ANTHROPIC_ADMIN_KEY
    openai: {type: openai, project_ids: [proj_...]}                          # OPENAI_ADMIN_KEY
    aws: {type: aws, accounts: ["123456789012"], auth: {type: aws_sigv4, profile: billing}}
    gcp: {type: gcp, table: billing-proj.billing_export.gcp_billing_export_v1_0123AB_456789_ABCDEF, location: US}
    azure: {type: azure, scope: /subscriptions/<id>/resourceGroups/llm}
    # or, instead of aws and azure for the same accounts:
    # aws-cur: {type: aws_cur, export: s3://example-billing/cur/meritorder-cur, accounts: ["123456789012"], auth: {type: aws_sigv4, profile: billing, region: us-east-1}}
    # azure-export: {type: azure_export, export: https://examplebilling.blob.core.windows.net/costs/exports/focus-daily, scope: /subscriptions/<id>/resourceGroups/llm}
```

**How a bill is compared.**

- **Fetching.** Every `refresh_hours` (6), the last `lookback_days` (40) are re-read and replaced, because providers
  restate recent days. Export sources read only manifests whose ETag changed. Admins can fetch now from Reports → Bills.
- **Partial days.** A day is settled once it's `settle_days` old (Anthropic 1, OpenAI 1, AWS 2, Google Cloud 2, Azure
  3). Younger days show as partial, never alert, and aren't in the totals.
- **Matching.** Bill names (`anthropic.claude-sonnet-5-5`, `Claude Sonnet 5.5 (Amazon Bedrock Edition)`) are reduced to
  words and matched to a model's route ids as a whole run of words ("Claude Sonnet 5" doesn't take "Claude Sonnet
  5.5"); the longest match wins. Map misses with `models: {"*nova pro*": nova-pro}`. Credits, refunds, taxes and
  non-USD lines are left out and shown. Batch-tier lines match too, and each side's batch share is shown.
- **Alerts.** A settled day whose bill and ledger differ by at least `alert_min_usd` ($1) and `alert_pct` (5%) raises
  one alert per source, once. A source that can't be fetched alerts every 6 hours.
- **GPUs.** SkyPilot tags instances `meritorder-deployment: <backend>`; the cloud sources fetch tagged costs and compare
  them with the controller's `gpu_usage`. Activate the tag as a cost allocation tag on AWS.
- **Not checked:** OpenRouter (its cost is already what it billed), backends no source covers, mock backends.

Give Merit Order its own Anthropic workspace, OpenAI project, AWS account, GCP project or Azure resource group, and
filter on it; otherwise other usage shows as gaps. Common causes of a real gap: 1-hour cache writes on a platform that
doesn't split them, a negotiated discount missing from `price:`, long-context lines, batch pricing, provisioned
throughput, reservations ($0 on the billed columns), and other users of the account.

<details><summary>Credentials, permissions and every source field</summary>

| Source | Credentials | Permissions | Filter |
|---|---|---|---|
| `anthropic` | Admin API key (`sk-ant-admin...`) in `ANTHROPIC_ADMIN_KEY` | Created by an org admin in the Claude Console (not the claude.ai Team plan) | `workspace_ids`, `api_key_ids` |
| `openai` | Admin key (`sk-admin...`) in `OPENAI_ADMIN_KEY` | Created by an org owner; read access to usage | `project_ids`, `api_key_ids` |
| `aws` | The AWS credential chain (environment, `auth: {profile: ...}`, instance role, IRSA) | `ce:GetCostAndUsage`, `ce:GetDimensionValues` | `accounts` |
| `aws_cur` | The AWS chain, signing for S3 in `auth.region` (default us-east-1). Parquet needs the `parquet` extra, which the Docker image lacks: build with `--build-arg EXTRAS="--extra otel --extra gcp --extra azure --extra kv-events --extra parquet"`, or export CSV | `s3:ListBucket` on the bucket, `s3:GetObject` on `<prefix>/<name>/*` | `accounts` |
| `gcp` | Application Default Credentials | `roles/bigquery.dataViewer` on the dataset, `roles/bigquery.jobUser` on `query_project` | `project_ids` |
| `azure` | `DefaultAzureCredential` (the `azure` extra; in the image) | Cost Management Reader on `scope` | `scope`, `resource_types` |
| `azure_export` | `DefaultAzureCredential`, or a SAS (read, list) as `auth: {type: api_key, value_env: AZURE_EXPORT_SAS}` | Storage Blob Data Reader | `scope`, `resource_types` |

Creating the exports: **AWS** Data Exports → Standard data export, CUR 2.0, "Include resource IDs", hourly or daily,
gzipped CSV or Parquet, "Overwrite existing data export file"; `export:` is `s3://<bucket>/<prefix>/<name>`. **Azure**
Cost Management → Exports, "Cost and usage details (FOCUS)", daily, month-to-date, "Overwrite data"; `export:` is
`https://<account>.blob.core.windows.net/<container>/<directory>/<export name>`. Monthly-granularity exports are
refused.

Other fields: `backends` (which ledger backends a source covers; default every backend of its type), `settle_days`,
`ignore` (bill line globs to leave out), `table`, `query_project`, `location`, `partitioned`, `services` (gcp and
aws_cur filters), `cost_column` (azure, azure_export, aws_cur), `gpu_tag` (default `meritorder-deployment`; `null`
skips GPU costs), `base_url` (anthropic, openai).

</details>

Read it on **Reports → Bills** (finance and admins), `GET /v1/reports/bills?start=&end=&by=day|month`,
`GET /v1/reports/bills.csv`, `POST /v1/reports/bills/refresh` (admins), or
`meritorder usage --bills [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--by month]`.

## Prometheus and Grafana

`/metrics` on each gateway (set `MERITORDER_METRICS_TOKEN` to require a bearer token):

| Metric | Type | Labels |
|---|---|---|
| `meritorder_requests_total` | counter | model, backend, status |
| `meritorder_rejected_requests_total` | counter | status, reason (auth, budget, rate limit, routing) |
| `meritorder_failovers_total` | counter | backend, status |
| `meritorder_ledger_rows_retried_total`, `meritorder_ledger_rows_dropped_total` | counter | dropped: reason (full, refused, failed, shutdown) |
| `meritorder_ledger_rows_waiting` | gauge | none: rows this gateway holds in memory until Postgres takes them |
| `meritorder_worker_last_cycle_timestamp_seconds` | gauge, on the worker's port | none: when it last finished a cycle. Alert when it's over 10 minutes old |
| `meritorder_worker_step_failures_total` | counter, on the worker's port | step |
| `meritorder_tokens_total` | counter | model, backend, kind (input, cache_read, cache_write, output) |
| `meritorder_cost_usd_total` | counter | model, backend, kind: `api`, `gpu_share` (already in the GPU's burn), `gpu` (a GPU no controller runs) |
| `meritorder_baseline_usd_total`, `meritorder_savings_usd_total` | counter | model, backend; cause |
| `meritorder_request_duration_seconds`, `meritorder_time_to_first_token_seconds` | histogram | model, backend |
| `meritorder_inflight_requests`, `meritorder_backend_available` | gauge | backend |
| `meritorder_compressor_duration_seconds`, `meritorder_line_pick_seconds` | histogram | none |
| `meritorder_gpu_replicas`, `meritorder_gpu_usd_per_hour`, `meritorder_gpu_utilization`, `meritorder_gpu_waiting_requests` | gauge | backend |
| `meritorder_token_ratio`, `meritorder_token_calibration_samples_total` | gauge, counter | model |
| `meritorder_session_pause_share` ([pauses](routing.md#the-cost-function)) | gauge | team |
| `meritorder_learned_router_total`, `meritorder_judged_labels_total`, `meritorder_compression_model_results_total`, `meritorder_line_picks_total`, `meritorder_stored_responses_total` | counter | outcome, result or event |
| `meritorder_gpu_cache_turns_total`, `meritorder_gpu_replica_unreachable_total` | counter | backend (expected, result) |

Counters are per process: sum across pods. GPU gauges come from the controller's shared state: use `max`. Security
metrics are listed in [Security](security.md).

Batch requests are counted only by whoever settles them, the worker on `MERITORDER_WORKER_METRICS_PORT` (9464 in
Compose and Helm, same token), as `meritorder_batch_requests_total`, `_tokens_total`, `_cost_usd_total`,
`_baseline_usd_total`, `_savings_usd_total`, `_gpu_requests_total`, `_handoffs_total` and `_poll_errors_total`.

All spend per hour, without counting GPU shares twice:

```text
sum(rate(meritorder_cost_usd_total{kind!="gpu_share"}[5m]) + rate(meritorder_batch_cost_usd_total{kind!="gpu_share"}[5m])) * 3600
  + sum(max by (backend) (meritorder_gpu_usd_per_hour))
```

The **Grafana dashboard** (`charts/meritorder/dashboards/meritorder.json`, built by
`scripts/build_grafana_dashboard.py`) shows spend, savings by cause, traffic, refusals, cache hit ratio, backend
availability, latency, GPUs and batches. Import it, or set Helm's `metrics.grafanaDashboard.enabled: true` for
Grafana's dashboard sidecar.

## Cost allocation tags

Requests can carry tags, and keys can have default tags:

```http
X-MeritOrder-Tags: project=checkout-rewrite,ticket=PLAT-1234
```

Every report can group by them. Where the same tag comes from several places, the directory's `department` and
`cost_center` (SCIM) win, then the team's `tags`, the key's, and last the header's. So a client can add tags but can't move
spend off an assigned cost center. Up to 32 tags (names up to 64 of letters, digits, `_`, `.`, `-`;
values up to 200 characters, no commas); more are dropped.

**Claude Code's agents** are recorded as tags, so Breakdown → Tag shows what each subagent cost:

| Tag | From | Meaning |
|---|---|---|
| `cc_agent` | `x-claude-code-agent-id` | The agent (main or subagent) that sent it |
| `cc_parent_agent` | `x-claude-code-parent-agent-id` | The agent that started that subagent |
| `cc_agent_type` | `x-claude-code-agent-type` | The subagent's type (`Explore`, `Plan`, your own) |
| `cc_request_class` | `x-claude-code-request-class` | `main`, `subagent`, `auxiliary` or `compaction` |

The last two need `CLAUDE_CODE_GATEWAY_HINT_HEADERS=1`, which `meritorder setup claude-code` sets.

**The gateway's own tags**, which clients and keys can't set: `usage` (`estimated`), `compression` (`rules`, `lines`, `model`),
`compression_arm` and `compression_holdout` ([the comparison](caching-and-sessions.md#does-it-help)), `compaction` (`responses`), `judged_label` (`replay`, `judge`, `line_picking`, `work_label`, `audit`; never counted as savings), `explore` and `explore_from`
(exploration), `escalation` and `escalated_from` (escalation), `budget_step_down`, `provider_options`, `ocr_annotated`, `image_edit` and `chat_image`, plus the [work types](#work-types) and
[Security](security.md) tags.

**Services built on the gateway** send their own attribution as tags and reconcile against the ledger.
`GET /v1/capabilities` (any key) describes what's offered: usage in every response, `x-meritorder-cost-usd` on
non-streamed replies, the ledger row by `x-meritorder-request-id` or tag (`/v1/reports/requests?tag=name=value`), the
tags header and its limits, `x-session-id`, embedding models, OCR, media, structured output, HIPAA routes, the MCP gateway, `/readyz`, route listing (`/v1/routes`) and data policy
enforcement.

## Storage and scale

- The ledger is a Postgres table partitioned by month. Postgres comfortably handles the millions of requests a month a
  $100k+/month organization generates.
- The worker keeps an hourly rollup (`usage_hourly`, by user, team, model and backend). Ranges over 7 days read it;
  shorter ranges and tag breakdowns read the ledger. Each cycle recomputes from 3 hours before its last start, and
  late-written rows mark their hour (`ledger_late_hours`) for recomputation. `meritorder worker --backfill` rebuilds it
  (a month at a time).
- For far more traffic, ClickHouse can hold a copy. Ad-hoc analysis goes through exports or ClickHouse's tables.

### ClickHouse for very large deployments

Optional, off by default ([decision 47](../decisions/047-clickhouse-copy-of-the-ledger.md)). Postgres stays the record: budgets, spend caps and
the Requests view always read it. With `reporting.clickhouse` set, the worker copies the ledger and the heaviest
reports read the copy.

```yaml
reporting:
  clickhouse:
    url: ${MERITORDER_CLICKHOUSE_URL:-}        # ClickHouse's HTTP interface; empty: off (the shipped config reads this)
    database: meritorder                       # created if missing
    # cluster: prod                            # your own replicated cluster (below); unset: one server, or ClickHouse Cloud
    user: default
    auth: {value_env: MERITORDER_CLICKHOUSE_PASSWORD, value_file: /run/secrets/meritorder/MERITORDER_CLICKHOUSE_PASSWORD}
    reads: large                               # large, all, or none (copy only)
```

`ttl_days` and `rollup_ttl_days` drop old rows and rollup in ClickHouse (default: keep).

Turn it on with `docker compose --profile clickhouse up -d` and `MERITORDER_CLICKHOUSE_URL=http://clickhouse:8123`, or
Helm's `reporting.clickhouse.url` (none bundled). The password goes in `MERITORDER_CLICKHOUSE_PASSWORD`, never the URL.
The user needs to create tables and insert, select and delete in its database. ClickHouse 24.8 or newer.

```bash
meritorder clickhouse backfill                                   # existing rows, from the ledger's first day; idempotent
meritorder clickhouse backfill --start 2026-01-01 --end 2026-07-01
meritorder clickhouse status                                     # reachable? how far the copy has got, rows and size
```

**The copy.** Every `copy_seconds` (30), the worker compares minute by minute, from 3 hours before the copy was last
complete, and sends what's missing in batches of `batch_rows` (50,000) in `RowBinary`, so costs arrive exact. A row
is never sent twice; an hour with duplicates or a mismatched rollup is deleted and copied again. Each hour copies under
a Postgres lock. If ClickHouse is down nothing is lost: it catches up a day at a time.

**Which store answers.** With `reads: large`, ClickHouse answers ranges over 7 days and tag breakdowns, when it holds
the whole range and is caught up (within 5 minutes, or 3 copy intervals); otherwise Postgres, also for 30 seconds
after a ClickHouse error. `reads: all` sends every eligible report there; `none` only copies.

| Report | Reads ClickHouse with `reads: large` |
|---|---|
| Summaries (`/v1/reports/summary`, `summary.csv`, `me`, dashboards, alert totals) | Ranges over 7 days, and tag breakdowns |
| Ledger export, GPU what-if and break-even, bills' ledger side | Ranges over 7 days |
| Work (`/v1/reports/work`) | Any range |
| Requests view, budgets and caps, the controller's demand, the learned router | Never |

#### A replicated cluster

For a ClickHouse cluster of your own, set `reporting.clickhouse.cluster` (or `MERITORDER_CLICKHOUSE_CLUSTER`, or Helm's
`reporting.clickhouse.cluster`) to its name in `system.clusters`. Unset, the tables are plain `MergeTree` on the server
the URL names. **Leave it unset on ClickHouse Cloud**, which replicates by itself.

The tables are then created `ON CLUSTER` as `ReplicatedMergeTree` and `ReplicatedSummingMergeTree`, at
`/clickhouse/tables/{shard}/<database>/<table>` in Keeper
([decision 115](../decisions/115-clickhouse-replicated-cluster.md)). It needs:

- **One shard**, with any number of replicas. More are refused: reports read one server, which must hold every row.
- **Keeper**, and the `{shard}` and `{replica}` macros on every server: the same shard, a different replica.
- **Every server up** the first time, when the tables are created.
- **A `<secret>` on the cluster** (or users in its definition), so that one server may ask the others about their tables,
  and the same user on every server. For a database `meritorder` it needs:
  ```sql
  GRANT CREATE DATABASE, CREATE TABLE, CREATE VIEW, DROP TABLE, DROP VIEW, ALTER, INSERT, SELECT ON meritorder.* TO mo;
  GRANT SELECT ON system.* TO mo;
  GRANT CLUSTER, REMOTE ON *.* TO mo;
  ```
- **A database of the usual kind.** One with the `Replicated` engine is refused: it copies schema changes itself.

The URL can be a load balancer over the replicas. A write waits for a majority of them. A query on a replica that lags
fails rather than answering wrong, and that report reads Postgres: one that doesn't have all of those writes yet would
answer short, and one with a delete still to apply would count a repaired hour twice. As on one server, an hour being
repaired is missing between its delete and its insert, usually for under a second.

| Servers up | The copy |
|---|---|
| Most of them (2 of 3) | Goes on. A replica that comes back catches up by itself |
| Half or fewer (1 of 2) | Waits; Postgres answers the reports, and nothing is lost. Use 3 replicas to ride out one |
| One is gone for good | Run `SYSTEM DROP REPLICA '<name>' FROM DATABASE <database>` on another, so it no longer counts toward the majority, and take it out of the cluster's definition |
| One is added | It gets the tables and rows when the worker next starts |

**Moving an existing copy.** Setting `cluster` on a database with plain tables is refused, and they're left as they are.
Nothing is converted or dropped. Copy into a new database instead:

1. Set `cluster`, and `database` to a new name such as `meritorder_r`. Reports read Postgres from here.
2. Run `meritorder clickhouse backfill`.
3. If you dropped old partitions from Postgres, only the old ClickHouse tables hold those rows. Copy them for the time
   before Postgres's first row. `FORMAT Native` matches columns by name, and the rollup fills itself:
   ```bash
   clickhouse-client -q "SELECT * FROM meritorder.requests WHERE ts < '2026-01-01' FORMAT Native" |
     clickhouse-client -q "INSERT INTO meritorder_r.requests FORMAT Native"
   ```
4. Drop the old database yourself once `clickhouse status` and the reports look right.

Going back to one server works the same way: unset `cluster`, with a new database.

Every query has a Postgres twin returning the same numbers (to below the 6 decimals reports show); CI runs every
report against both. Tables: `requests` (MergeTree, monthly partitions, ordered by day, team, user, model, backend,
time) and `usage_hourly` (SummingMergeTree via a materialized view). With `ttl_days`, reports past the TTL read
Postgres. To shrink Postgres, drop old monthly partitions (`DROP TABLE requests_2025_01`) once `clickhouse status`
shows they're copied; those months then need `reads: all`.

**Measured at scale** (2026-11-14, `scripts/bench_ledger.py`): a synthetic year of 20 million requests (2,000 people,
40 teams), on a laptop's Docker VM with Postgres 16.14 at 2 CPUs and 768 MB and ClickHouse 26.10.3 at 2 CPUs and 1 GB,
neither able to cache its tables. Treat the numbers as a floor. Per million rows on disk: Postgres 600 MB (370
table, 230 indexes), ClickHouse 104 MB; the hourly rollup (14.1 million rows) took 4.8 GB and 0.87 GB.

The backfill copied 20 million rows in 13 min 50 s (24,000 rows/s); in a container in the same VM, 10,600 rows/s.
Either way a year copies in under an hour. Report latency in seconds:

| Report | 7 days: PG / CH | 30 days: PG / CH | 365 days: PG / CH |
|---|---|---|---|
| Summary by team | 0.37 / 0.23 | 4.3 / 1.2 | 5.6 / 9.4 |
| Summary by model | 0.38 / 0.51 | 3.1 / 1.1 | 4.5 / 7.5 |
| Summary by person (2,000 rows) | 0.37 / 0.23 | 3.9 / 0.48 | 5.8 / 6.3 |
| Summary by day | 0.79 / 0.22 | 3.1 / 0.70 | 5.1 / 6.0 |
| A team lead's view | 6.5 / 0.14 | 11.6 / 0.48 | 3.7 / 4.3 |
| Tag breakdown (`tag:project`) | 0.42 / 0.19 | 2.3 / 0.94 | 12.8 / 14.3 |
| Bills: the ledger's side | 0.75 / 0.12 | 3.5 / 0.68 | 29 / 5.4 |
| GPU what-if | 0.71 / 0.29 | 6.2 / 1.5 | 44 / 16 |
| Export, one team (11,000 / 56,000 / 500,000 rows) | 4.9 / 0.38 | 28 / 3.1 | 250 / 45 |

ClickHouse is 3 to 10 times faster up to a month and on anything filtered or exported. Over a year, summaries are
about even: at this many people the rollup barely aggregates (0.7 rows per request), so give ClickHouse the memory to
cache it. At 60 million rows ClickHouse alone used 97 MB per million rows; a year's summaries took 10 to 14 s, a month's
under 3.1 s.

## Work types

What each task asks for: a feature, a bug fix, tests, a review, and so on (decision 78). A task is a person's prompt
and every request an agent sends to carry it out. It's labeled once when it starts, and every request carries the
label as tags, so Breakdown → Work, `group_by=tag:work`, CSVs and exports split by it. Only labels are kept.

| Tag | What it is |
|---|---|
| `task` | The task's id: 12 hex characters, new at each task start |
| `work` | Its work type: one of `classification.types`, or `other` |
| `work_by` | `rules`, or the embedding model's name |
| `work_did` | What the agent did so far: `edit_code`, `edit_tests`, `edit_docs`, `edit_config`, `ran_tests`, `ran_build`, `ran_git`, `ran_ops`, `ran_sql`, `web` |

Twelve types ship: review, tests, docs, ops, refactor, bugfix, design, data, explain, feature, writing, question. Edit
them under Config → Reporting → Work types, or in YAML:

```yaml
classification:
  embedding_model: potion-base-32m     # the default: Model2Vec on `meritorder embedder`
  min_score: 0.2                       # a best match under this leaves the task to the rules
  effort: {medium_requests: 5, hard_requests: 25}
  types:                               # replaces the shipped list; the first type whose wording matches wins
    - name: migration
      description: "Database migrations and schema changes"
      words: ['\bmigration\b', '\balembic\b']
      examples: ["add a migration for the new column", "the alembic upgrade fails"]
teams:
  platform:
    classification:
      mode: embeddings                 # rules (the default), embeddings, or off
      labels: {enabled: true, sample_rate: 0.02, max_usd_month: 10}
      types: []                        # this team's own, same fields, tried before the shared ones
```

A team's own types are tried first; one named like a shared type replaces it for that team. Name types consistently:
reports group every team's tasks by name.

| Mode | How it labels |
|---|---|
| `rules` (default) | The Claude Code subagent type (`x-claude-code-agent-type`), then a slash command (`/review`), then the first type whose wording matches the prompt's first and last 1,000 characters |
| `embeddings` | The prompt's embedding against each type's description and examples (mean of the three closest). The first answer waits at most `wait_ms` (300), else the rules' label stands; so does a score under `min_score`. Free on the local embedder; about $0.00001 a task on text-embedding-3-small, as `work-classifier:<team>` |
| `off` | No work tags |

On 29 test prompts, the embedding classifier on potion-base-32M was right 79% of the time, potion-base-8M 72%, the
rules 55%. That set is small: model labels are how to measure your own.

**Labels from a model** (off by default, monthly cap required): a cheap model (`auto` at level 3, or one you name)
labels a sample (2%) of task starts in the background, as `work-labels:<team>` (ledger tag
`judged_label: work_label`). **The sampled prompts go to that model**; only its answer is kept (`work_labels`). Labels
feed Reports → Work's agreement figures and teach the embedding classifier (per-type centroids, blended in by
n ÷ (n + 20)).

**Reports → Work** (`GET /v1/reports/work?start=&end=`; finance and admins every team or `team=`, leads theirs) shows
tasks, spend, per-task cost and requests, effort (medium from 5 requests, hard from 25), the levels given, what agents
did, which classifier labeled them, and how well the classifiers agree with the labels.

### The local embedder

`meritorder embedder` serves Model2Vec static embedding models behind OpenAI's embeddings API (`/v1/embeddings`,
`/v1/models`, `/healthz`) on CPU: 0.6 ms for 8,000 characters on a laptop. It's the work classifier's default and the
`local-embedder` backend in `config/models-embeddings.yaml`, so any application can use `potion-base-32m` (512
dimensions, 129 MB) or `potion-base-8m` (256, 30 MB) at no cost, with nothing leaving your machines. MIT-licensed;
fine for classifying and clustering, not the first choice for retrieval.

- Docker Compose: `docker compose --profile embedder up -d`, with `MERITORDER_EMBEDDER=true` and
  `MERITORDER_EMBEDDER_KEY` (any long random string) in `.env`.
- Helm: `embedder.enabled: true`, and `MERITORDER_EMBEDDER_KEY` in the env Secret.
- Other models: `MERITORDER_EMBEDDER_MODELS=minishlab/potion-base-32M,minishlab/potion-base-8M`, plus a route for each.

What's verified against live services and what isn't: [Status](../reference/status.md).
