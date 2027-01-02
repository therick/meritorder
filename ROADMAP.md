# Roadmap

No dates: a version ships when its checks pass. What's built is in the [README](README.md#whats-in-the-box); what's
been checked live is in [Status](docs/reference/status.md).

## 0.1.1 (now)

0.1.1 adds what a company pilot needs: browser sign-in for laptops, kill switches, an audit trail, settings for every team, a help
page and setup guides. 0.1.0 added batch adoption, structured output, the code
interpreter, HIPAA-eligible routing, GPUs for speech to text on a schedule and on spot, and live transcription
([CHANGELOG](CHANGELOG.md)). Everything is built and tested in CI, most of it only against mocks. Checked live so far:

- OpenRouter, Anthropic and OpenAI: smoke test (incl. the Responses API), `auto` routing, prompt caching in real
  sessions, OpenRouter's recorded cost against its bill.
- Mistral, Azure OpenAI, Gemini on Vertex AI, Foundry and Claude on Bedrock: smoke test. Entra sign-in, groups and SCIM. The
  media endpoints.
- Claude Code sessions on Claude Sonnet 5.5, GPT-5.6 Terra and Kimi K3.1.
- The Docker Compose stack from a fresh clone, with the gpu and clickhouse profiles.
- GPUs on a local kind cluster (KServe and llm-d's InferencePool) with a stand-in vLLM.
- One SkyPilot replica on Lambda (one A10, gpt-oss-20b, real vLLM): cold-start phases, driver forward compatibility,
  GPU time counted in spend.
- Model-based compression on the published LLMLingua-2 models, on a laptop's CPU and GPU.
- ClickHouse and Postgres reports at 20M rows, ClickHouse at 60M.

Treat 0.1.1 as pre-production: try it on the mock backends first, and set an organization budget (Controls, or
`MERITORDER_ORG_BUDGET_USD` in `.env`) before real traffic.

## 0.2.0: the live checks

0.2.0 comes once each check below passes against a real account or cluster. How to run each one:
[Live checks](docs/reference/live-checks.md).

**Providers**
- [ ] `scripts/smoke_providers.py` (plain, streaming, tool calls, embeddings, both formats) on Claude on
  Vertex AI, the Gemini API, xAI, DeepSeek, Moonshot, Z.ai and MiniMax. Passed: Mistral, Azure OpenAI and Gemini on
  Vertex AI (19 Nov); Foundry (3 Dec); Anthropic, Foundry, Mistral, OpenAI, OpenRouter, Gemini on Vertex AI and Azure's
  embeddings again after the audit fixes (7 Dec). Bedrock (29 and 30 Dec: Opus 5.5, Sonnet 5.5
  and 5.6, Haiku 5.5). Left there: Fable 5.2 and Opus 5.6, which need data retention turned on in the account, and an error in the
  middle of a stream.
- [x] The media endpoints (7 Dec): speech to text on GPT Transcribe and Voxtral, text to speech on Voxtral, images on GPT
  Image, Nano Banana and FLUX (and in a chat), rerank on OpenRouter, OCR on Mistral and Gemini; `provider_options`
  naming a standard field refused.
- [ ] Gemini with a key and on Vertex AI: `thinkingLevel`, thought signatures, mid-stream errors.
- [ ] Anthropic prompt-caching savings against an invoice.
- [ ] The Responses API's stored mode on OpenAI: an expired `previous_response_id`, earlier turns in `input_items`,
  deleting a response mid-chain.
- [ ] Claude's web search against the real API, including an organization that hasn't enabled it.

**Batch APIs and bills**
- [ ] Each provider's real batch API: file shapes, Bedrock's S3 layout, Azure's v1 fields, Gemini's output lines,
  Moonshot's window, xAI's discounted models.
- [ ] Each provider's real cost data in Reports → Bills (Anthropic, OpenAI, AWS Cost Explorer and CUR 2.0, GCP, Azure).

**GPUs**
- [ ] The full `scripts/skypilot_check.py` cycle on Lambda: images, the gate and tunnel, lease and autodown, firewall,
  vLLM serving gpt-oss-20b on an A10, nothing left after teardown. A replica has started and served; the rest hasn't
  passed yet.
- [ ] A real SkyPilot cycle on another cloud: start, serve, scale, spot preemption, drain, prices against the bill.
- [ ] Azure's self-delete path with a scoped service principal instead of the copied `az login` cache.
- [ ] Vast's ports: reaching a replica without the SSH tunnel.
- [ ] The weights cache volume on RunPod and a Kubernetes PVC; `runai_streamer` or `fastsafetensors` with gpt-oss's
  MXFP4 weights.
- [ ] Real vLLM beyond one start (`/dev/shm`, shutdown, other models and quantizations); replica affinity and KV events
  on real replicas; vLLM preempting batch work for live requests.
- [ ] Kubernetes: the sweep on a real cluster, llm-d's Gateway and endpoint picker, the device plugin and a cluster
  autoscaler, NetworkPolicies, EKS, GKE and AKS exec-plugin sign-in.
- [ ] A Helm install with External Secrets, Reloader and workload identity.

**Sign-in**
- [x] Entra sign-in, group mapping and SCIM from a real tenant (8 Dec).
- [ ] `meritorder login` (browser and device code) and Entra tokens as bearer tokens on a real tenant.
- [ ] Google Workspace sign-in and Google Groups (Groups Reader service account, Business and Enterprise) from a real
  domain.

**Routing and quality, on real traffic**
- [ ] Token calibration against providers' real counts.
- [ ] Cost-per-success chances against real outcomes, and what a failure puts at stake against real failure costs.
- [ ] A broken-off stream's estimate against the provider's bill.
- [ ] The learned router's outcome signals: how often each occurs, and how often it means a bad answer.
- [ ] Coding outcome signals on real agents (Claude Code, Codex, pi).
- [ ] Exploration: whether 4% of task starts reaches 200 per side soon enough, whether "no failure signal" tracks "good
  enough", each team's real pause share.
- [ ] Judged labels: how well real judges agree with people, and what samples cost.
- [ ] Measured quality scores (`meritorder eval`) on real models.
- [ ] Compression: whether agents still succeed with the rules for commands and with the model, from a `holdout` on real
  sessions. The model's latency on an NVIDIA GPU and an x86 CPU.
- [ ] A real coding session through pi.
- [ ] A real Codex CLI session over WebSocket, and `meritorder setup codex` against Codex's real config.
- [ ] Agents signing in to the MCP gateway with OAuth, refreshing and signing out, on a deployed gateway over HTTPS.
  Done against a local gateway: Codex 0.167, the MCP TypeScript SDK 1.32, and Claude Code with Entra SSO (7 Dec).
  Left: a token refresh, and HTTPS.
- [ ] A real Codex `apply_patch` session on Claude or Kimi: whether the models follow the grammar.

**Scale**
- [ ] Load against Redis and Postgres over a real network.
- [ ] ClickHouse at hundreds of millions of rows, on ClickHouse Cloud and replicated clusters.

## Next: a pilot

What a company needs for a pilot is built ([Roll out to a company](docs/guides/enterprise-rollout.md)). Still to try, and
what comes before everyone uses it:

- [ ] The Helm chart on a real AKS cluster, with a restore and a rollback.
- [ ] The sign-in helper on Windows, and pushed by a device manager.
- [ ] Department and cost center from a real Entra tenant.
- [ ] The worker and the reports at a whole company's volume.
- [ ] An outside security review.
- [ ] Postgres and Redis sign-in with Entra or IAM.

## Next: request security

Every layer is built, opt-in per team, and starts in shadow mode. What's left is running them on real traffic, and
the next step noted for each ([Security](docs/guides/security.md)).

| Layer | Built | Next |
|---|---|---|
| Screening (decision 71) | Hidden Unicode, keys in prompts and tool calls, risky tool calls, image links with data, untrusted content marking a session | Real traffic |
| MCP gateway (decisions 75, 85) | Tool definitions pinned, keys in tool traffic recorded or blocked, allow-lists, per-tool limits, OAuth sign-in | Per-person OAuth tokens; one endpoint joining several servers |
| Secret scanning (decision 79) | Keys, tokens and passwords redacted with stable markers, or blocked | Responses, as they stream |
| Input normalization (decision 81) | base64, hex, percent and escape encodings decoded; lookalikes flagged | ROT13, gzip, nested encodings, if numbers show a need |
| Injection signals (decisions 80, 84) | Risky tool calls held back; sessions after untrusted content routed to resistant models | Hosted detectors not planned in the request path |
| Moderation (decision 82) | OpenAI's moderation in parallel: shadow, route or refuse | Real traffic |
| Audit (decision 83) | A sampled review after the fact (Reports → Security) | Real traffic |

## Later ideas

Mentioned in the docs as not built. None is scheduled.

- Resuming a background response's stream (`starting_after`) ([Caching and sessions](docs/guides/caching-and-sessions.md)).
- An embedding feature source for the learned router ([decision 44](docs/decisions/044-learned-router-corrects-the-rules.md)).
- Batch embeddings on self-hosted GPUs, and Gemini batch embeddings on Vertex AI ([Request flow](docs/reference/request-flow.md)).
- Re-sealing held batch content with a new key after a rotation; today a grace period keeps older content readable.
