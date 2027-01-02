# Status

Merit Order is **0.1.0, pre-production**. Everything in the [README](../../README.md#whats-in-the-box) is built and
tested in CI, most of it only against mocks of each provider's API written from the provider's docs. This page says
what has been checked against the real thing, and what 0.2.0 still waits for ([ROADMAP](../../ROADMAP.md)).

These docs describe `main`. What the 0.1.0 images don't have yet is under [Unreleased](../../CHANGELOG.md#unreleased).

> [!WARNING]
> Try it on the mock backends first, and set an organization budget (Controls, or `MERITORDER_ORG_BUDGET_USD`)
> before you send it real traffic.

## Tests

4,489 tests, 946 of them the real Redis and Postgres variants, which run in CI (CI fails below 95% line
coverage). Each gateway, storage and state test runs against both in-memory stores and real Redis and
Postgres. Provider HTTP and streaming are parsed from real wire bytes; retries, failover and the circuit breaker are
tested in CI.

## Checked live

| Area | Checked | How |
|---|---|---|
| OpenRouter | Smoke test, `auto` routing, prompt caching in a real session, recorded cost equal to the bill for every request | By hand |
| Anthropic, OpenAI | Smoke test (incl. OpenAI's Responses API); gateway-added Claude caching, turns 2+ at a tenth of the price | By hand |
| Mistral, Gemini on Vertex AI, Azure OpenAI | Smoke test, every check passing | By hand, 19 Nov |
| Foundry | Smoke test (Claude Haiku 5.5; Opus 5.5 plain) | By hand, 3 Dec |
| Claude on Bedrock | Opus 5.5 on bedrock-mantle; Sonnet 5.5, Sonnet 5.6 and Haiku 5.5 on bedrock-runtime: plain, streaming, tools, a cache read on the second turn | By hand, 29 and 30 Dec |
| Media endpoints | Speech to text (GPT Transcribe, Voxtral), text to speech (Voxtral), images (GPT Image, Nano Banana, FLUX, in a chat), rerank (OpenRouter), OCR (Mistral, Gemini on Vertex) | By hand, 7 Dec |
| Claude Code | Sessions on Claude Sonnet 5.5, GPT-5.6 Terra and Kimi K3.1: tools, streaming, cache reads | By hand |
| MCP gateway | A real Claude Code session against DeepWiki's server: tools pinned, calls logged, session marked untrusted; `claude mcp login` with Entra SSO and `logout` | By hand, 22 Nov and 7 Dec |
| Entra | The console's "Sign in with Microsoft", group-to-team mapping and SCIM provisioning against a real tenant | By hand, 8 Dec |
| OIDC | Verification with a real signing key: expired, forged, wrong audience or issuer, alg confusion, Google-shaped tokens | CI |
| Docker Compose | Fresh clone: migrate, gateway, worker, a request, the console, `setup`, the gpu and clickhouse profiles | By hand, 13 Nov |
| GPUs on Kubernetes | Local kind cluster with KServe 0.21, llm-d's InferencePool and a stand-in vLLM: up, scale, drain, down, five start failures, the Role | `scripts/kind/`, 14 Nov |
| SkyPilot | One replica on Lambda (one A10, gpt-oss-20b, real vLLM): cold-start phases, driver compatibility, GPU time in spend | By hand |
| Helm | Rendered with a chart-made Secret and with External Secrets, validated with kubeconform | CI |
| Compression | LLMLingua-2 on a laptop's CPU and GPU: rates, latency, identifiers intact, cache stable across turns and gateways | By hand |
| ClickHouse | Same numbers as Postgres for every report; 20M rows in both stores, 60M in ClickHouse | CI and by hand |
| ClickHouse, replicated | Three replicas in Docker: one down and back, one lagging, one added later, a repair, a schema change | By hand, 28 Dec |
| Console | Every page and role, keys, budgets, config, sign-in with a password or a key, invite links | Playwright, CI |
| Grafana | Dashboard queries against real Prometheus and Grafana | By hand |
| Load | ~1,100 requests/s per process, 7,100 with 8 (mock backends, in memory) | By hand, 14 Nov |

Tested against mocks or stand-ins written from each provider's docs, in CI: Gemini's native API, the seven bill
sources, vLLM KV events (over a real ZeroMQ socket), ten providers' batch APIs through the official SDKs, the Responses
API's stored mode and WebSocket transport through the official openai SDK, Codex-shaped requests and `apply_patch`,
live transcription against fake providers, the learned router and judged labels on synthetic traffic, routing on the
simulator (CI runs 1,000 tasks and fails if a task class spends more than 10% above the threshold).

## Still needs a live account or cluster

These are what 0.2.0 waits for ([ROADMAP](../../ROADMAP.md#020-the-live-checks)). [Live checks](live-checks.md) says
how to run each one.

| Area | Not yet checked |
|---|---|
| Providers | Claude Fable 5.2 on Bedrock (needs data retention turned on in the account), Claude on Vertex, the Gemini API, xAI, DeepSeek, Moonshot, Z.ai, MiniMax |
| Gemini | With a key and on Vertex: `thinkingLevel`, thought signatures, mid-stream errors |
| Bills | Anthropic caching savings against an invoice; each provider's real cost data in Reports → Bills; a broken-off stream's estimate against the bill |
| Batches | Each provider's real batch API (file shapes, Bedrock's S3 layout, Azure's v1 fields); vLLM preempting batch work |
| Stored responses | OpenAI's behavior for an expired `previous_response_id`, earlier turns in `input_items`, deleting mid-chain |
| Codex CLI | A real session over WebSocket; `apply_patch` on Claude or Kimi; OpenAI taking `namespace` and `tool_search` tools; Claude's web search live |
| pi | A real coding session |
| Company rollout | The sign-in helper on Windows and pushed by a device manager; department and cost center from a real Entra tenant; kill switches and the audit trail with several gateways under real traffic |
| Sign-in | `meritorder login` (browser and device code) and Entra tokens as bearer tokens on a real tenant; Google Workspace sign-in and Google Groups |
| MCP | A token refresh; servers that need a credential; a deployed gateway over HTTPS |
| GPUs | A full SkyPilot cycle on Lambda, then another cloud (scale, spot preemption, lease, autodown, prices vs. the bill); real vLLM beyond one start; replica affinity and KV events on real replicas; the weights cache on RunPod and a Kubernetes PVC; Azure's self-delete path; Vast's ports |
| Kubernetes | The sweep on a real cluster; llm-d's Gateway and endpoint picker; device plugin and autoscaler; NetworkPolicies; EKS, GKE and AKS sign-in; Helm with External Secrets, Reloader and workload identity; the chart's HTTPRoute, separate hosts and egress policy behind a real load balancer; [Azure's values file](../guides/deployment.md#azure-aks); a restore and a rollback ([Operations](../guides/operations.md)) |
| Media | Azure Document Intelligence, Cohere, Voyage and Jina |
| Routing on real traffic | Token calibration; cost-per-success chances; what a failure puts at stake; outcome signals and coding signals; exploration; judged labels against people; measured eval scores |
| Compression | Whether agents still succeed on compressed results in real work (they did in a [scripted test](../decisions/121-only-cut-what-saves-a-quarter.md)); line picking beyond a few [live sessions](../decisions/122-a-cheap-model-picks-the-lines.md) on made-up tasks; the compressor's latency on an NVIDIA GPU and an x86 CPU |
| Scale | Load against Redis and Postgres over a real network; ClickHouse at hundreds of millions of rows, Cloud, and a replicated cluster across machines |

## Known limits in the design

- **The level rules are word lists.** A listed word sets a coding task's level whatever it's about: "security" in
  "update the security page's footer" makes it level 4. A task described in other words gets the ordinary level 3.
  A client that knows better can send `X-Route-Floor` or `X-Route-Hint`.
- **A compacted conversation is leveled again from its summary,** which Claude Code puts in a user message, so the
  next task's level can be higher than the task had.
- **The learned router learns from weak signals.** Most answers get no signal, and it can move requests between levels
  but can't tell that every level is too low. Exploration (opt-in) measures that, only where a team turns it on.
- **Some scores are estimates** from general ability (marked * on the Models page), and published results come from
  runs at different efforts.
- **Expected total cost rests on assumptions:** chances read from scores until the fitted layer learns, failures
  taken as independent, and what a failure puts at stake tuned on the simulator. GPU demand is still counted by the
  threshold.
- **Token counts are estimates** corrected per model by its replies; a provider's "too long" is the backstop.
- **Not reported yet:** sessions that switched backends and the rebuild cost they paid, and what lower reasoning
  effort saved.
- **Not built:** resuming a Responses API background stream (`starting_after`), and batch embeddings on GPUs.
