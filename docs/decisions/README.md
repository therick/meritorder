# Decisions

Each file records one architecture decision: what we chose, why, what we turned down, and what operators feel as a result. Decisions keep their numbers forever; when a later one changes an earlier one, the earlier file's status links to it.

To add one, copy the template below into `NNN-short-slug.md` (up to six words from the title) and add a row here. Use the next free number when you open the pull request, and renumber at merge if someone took it first.

```markdown
# NNN. The decision, stated as a sentence

**Status:** Accepted | Superseded by [NNN](NNN-slug.md) | Amended by [NNN](NNN-slug.md)\
**Related:** [NNN](NNN-slug.md)

## Context
The problem and the facts that forced a choice.

## Decision
What we do, with config keys and defaults exactly as shipped.

**Rejected:**
- An alternative: why not, in one line.

## Consequences
What operators notice, and what would make us revisit it.
```

## Core and API

| # | Decision | Status |
|---|---|---|
| 129 | [The gateway serves the page its users need, readable without signing in](129-a-help-page-on-the-gateway.md) | Accepted |
| 128 | [Known keys work through a Postgres outage; without Redis requests get a 503](128-what-runs-while-a-store-is-away.md) | Accepted |
| 1 | [Python for the core](001-python-for-the-core.md) | Accepted |
| 2 | [Our own backend adapters; no LiteLLM dependency](002-own-backend-adapters-no-litellm.md) | Accepted |
| 3 | [No Envoy](003-no-envoy.md) | Amended by [42](042-gpus-on-your-own-kubernetes.md) |
| 4 | [Docker Compose and Kubernetes both supported](004-compose-and-kubernetes.md) | Accepted |
| 9 | [Postgres and Redis are the only state](009-postgres-and-redis-only-state.md) | Amended by [47](047-clickhouse-copy-of-the-ledger.md), [49](049-batch-fills-running-gpu-headroom.md) |
| 10 | [Continuous batching only; async batch APIs out of scope](010-continuous-batching-only.md) | Superseded by [45](045-provider-batch-apis.md) |
| 12 | [Reporting UI in React/TypeScript](012-reporting-ui-in-react.md) | Amended by [18](018-control-panel-monitoring-first.md) |
| 17 | [Configuration versions in Postgres, YAML as the starting point](017-config-versions-in-postgres.md) | Accepted |
| 18 | [Control panel in Mantine, monitoring first](018-control-panel-monitoring-first.md) | Accepted |
| 25 | [Every process follows the stored configuration](025-every-process-follows-stored-config.md) | Accepted |
| 36 | [Gemini's native API behind Chat Completions; thought signatures ride on the tool calls](036-gemini-native-api-behind-chat-completions.md) | Accepted |
| 45 | [Provider batch APIs: each request routed at batch prices, results read back from the providers](045-provider-batch-apis.md) | Amended by [49](049-batch-fills-running-gpu-headroom.md), [108](108-batch-jobs-found-by-tag.md) |
| 54 | [The Responses API over WebSocket: chained on the connection from memory, HTTP upstream; compaction written by the gateway](054-responses-api-over-websocket.md) | Accepted |
| 57 | [Codex CLI's tools on every backend: custom tools as one-string functions, hosted tools left out where there's no equivalent](057-codex-tools-on-every-backend.md) | Amended by [104](104-extra-billed-items-need-price.md) |
| 88 | [Every endpoint is provider-neutral: one contract, declared capabilities](088-provider-neutral-endpoint-contracts.md) | Accepted |
| 105 | [The commands a person runs against a gateway read no `.env` from the folder they're run in](105-client-commands-read-no-dotenv.md) | Accepted |
| 108 | [A batch job the provider may have made is looked up by its tag, never submitted again](108-batch-jobs-found-by-tag.md) | Accepted |

## Routing

| # | Decision | Status |
|---|---|---|
| 6 | [Route by marginal cost, including cache rebuild cost](006-route-by-marginal-cost.md) | Accepted |
| 14 | [Open-weight catalog with prices from OpenRouter](014-open-weight-catalog-openrouter-prices.md) | Accepted |
| 23 | [A named model is never silently swapped; substitution is opt-in and never to a weaker model](023-named-model-never-silently-swapped.md) | Accepted |
| 24 | [Refusals are retried on another model only for `auto`](024-refusals-retried-only-for-auto.md) | Accepted |
| 26 | [No request queue in the gateway; a full GPU queues only as a last resort](026-no-request-queue-in-gateway.md) | Accepted |
| 27 | [Prices are live, never typed in](027-prices-are-live.md) | Accepted |
| 28 | [Quality scores come from published benchmarks, anchored to the best model](028-quality-from-published-benchmarks.md) | Amended by [58](058-quality-scores-on-a-fixed-bar.md) |
| 29 | [Routing state per conversation, not per session id; context limits move work instead of failing it](029-routing-state-per-conversation.md) | Accepted |
| 33 | [Grok, Mistral's own API, DeepSeek V4.1 Flash 1017, and scores for models Epoch barely covers](033-grok-mistral-api-and-score-fallback.md) | Accepted |
| 38 | [Levels come from the work; a long context only rules out models too small for it](038-levels-from-the-work-not-length.md) | Amended by [61](061-tools-say-coding-wording-sets-level.md) |
| 41 | [Token counts: an estimate by content, calibrated per model from what replies report](041-token-counts-calibrated-per-model.md) | Accepted |
| 43 | [Route by expected cost per success, opt-in, with chances read from the scores](043-route-by-cost-per-success.md) | Amended by [58](058-quality-scores-on-a-fixed-bar.md), [62](062-route-by-expected-total-cost.md) |
| 44 | [A learned router that corrects the rules' level from outcomes, opt-in, proven in shadow mode first](044-learned-router-corrects-the-rules.md) | Amended by [52](052-judged-labels-for-learned-router.md), [61](061-tools-say-coding-wording-sets-level.md), [101](101-caller-share-of-training-capped.md) |
| 52 | [Judged labels for the learned router: sampled in flight, replayed in the background, metered as the team's own](052-judged-labels-for-learned-router.md) | Accepted |
| 58 | [Quality scores on a fixed bar: a 5 is a fixed chance on the reference, not the best model you have](058-quality-scores-on-a-fixed-bar.md) | Accepted |
| 59 | [Your own traffic as the routing benchmark: exploration opt-in per team, coding outcomes from tool results, a two-sided report](059-own-traffic-as-routing-benchmark.md) | Accepted |
| 61 | [Tools say the work is coding; the task's wording sets the level](061-tools-say-coding-wording-sets-level.md) | Accepted |
| 62 | [Route by expected total cost to finish the task, a person's time included, by default; escalation inside a task opt-in](062-route-by-expected-total-cost.md) | Amended by [67](067-failure-cost-scaled-by-stakes.md) |
| 67 | [A failure costs what the request puts at stake; the tie band and the margin for moving are counted on money](067-failure-cost-scaled-by-stakes.md) | Accepted |
| 72 | [Named tiers, a route listing, and a caller's data policy](072-tiers-route-listing-data-policy.md) | Amended by [111](111-hipaa-routing-and-team-policy.md) |
| 87 | [A chat request with images, PDFs or audio goes to a model that reads them](087-attachments-go-to-models-that-read.md) | Accepted |
| 91 | [A stream is committed to after a short wait for content](091-stream-committed-after-short-wait.md) | Accepted |
| 92 | [A 403 or 404 that may be about one request opens no shared breaker](092-soft-403-404-no-shared-breaker.md) | Accepted |
| 93 | [An embedding tier stays on the model it first resolved to](093-embedding-tier-stays-pinned.md) | Accepted |
| 99 | [A price far from the last one is held for a day, counted from when the list first said so](099-price-outliers-held-a-day.md) | Accepted |
| 101 | [No caller is more than a share of a learned-router training run](101-caller-share-of-training-capped.md) | Accepted |
| 102 | [A quality refresh never takes a score away](102-quality-refresh-never-drops-score.md) | Accepted |
| 109 | [Structured output is a chat model's declared capability, and a schema no model gives is refused](109-structured-output-declared-capability.md) | Accepted |

## Caching and sessions

| # | Decision | Status |
|---|---|---|
| 122 | [A cheap model picks which lines of long output to keep, and never rewrites them](122-a-cheap-model-picks-the-lines.md) | Accepted |
| 121 | [A long result is cut only when that takes out at least a quarter of it](121-only-cut-what-saves-a-quarter.md) | Accepted |
| 5 | [The harness owns the conversation; no content stored](005-harness-owns-the-conversation.md) | Amended by [51](051-responses-api-stored-mode.md) |
| 13 | [Opt-in response cache may store responses](013-opt-in-response-cache.md) | Accepted |
| 16 | [Deterministic, rule-based compression first](016-rule-based-compression-first.md) | Accepted |
| 46 | [Model-based compression: our own LLMLingua-2 service, each result decided once, cuts stored by content hash](046-model-based-compression-llmlingua.md) | Accepted |
| 117 | [Rules for the output of known commands, read from the tool call](117-rules-for-known-commands.md) | Accepted |
| 118 | [Count the fee for buying credits as part of the price](118-count-the-fee-for-buying-credits.md) | Accepted |
| 119 | [Claude's cache lasts an hour only where that's expected to be cheaper](119-the-cheaper-cache-lifetime.md) | Amended by [120](120-an-hours-marker-rewrites-the-cache.md) |
| 120 | [Moving a warm 5-minute Claude cache to an hour is priced as a full rewrite](120-an-hours-marker-rewrites-the-cache.md) | Accepted |
| 51 | [The Responses API's stored mode: opt-in per team, the gateway holds the conversation, sealed, for a retention the operator sets](051-responses-api-stored-mode.md) | Amended by [54](054-responses-api-over-websocket.md), [111](111-hipaa-routing-and-team-policy.md) |
| 53 | [Claude's 1-hour cache from a session's second turn, priced at its own write price](053-claude-one-hour-cache.md) | Amended by [60](060-one-hour-cache-credited-for-pauses.md), [120](120-an-hours-marker-rewrites-the-cache.md) |
| 60 | [The 1-hour cache credited with the pauses it bridges, from each team's observed pauses](060-one-hour-cache-credited-for-pauses.md) | Accepted |

## GPUs

| # | Decision | Status |
|---|---|---|
| 7 | [SkyPilot for GPUs, provisioning as a plugin](007-skypilot-for-gpus.md) | Amended by [42](042-gpus-on-your-own-kubernetes.md), [56](056-skypilot-plain-clusters-with-gate.md) |
| 15 | [GPU scaling on addressable demand at API prices](015-gpu-scaling-on-addressable-demand.md) | Accepted |
| 22 | [GPU prices come from SkyPilot's catalog; SkyPilot runs in its own environment](022-gpu-prices-from-skypilot-catalog.md) | Amended by [40](040-costs-checked-against-provider-cost-apis.md), [50](050-cur-and-azure-exports-as-sources.md) |
| 31 | [GPU break-even sizes each model and prices it through SkyPilot](031-gpu-break-even-sizes-each-model.md) | Amended by [32](032-break-even-weights-and-quantizing.md) |
| 32 | [Break-even weights: real file sizes, quantizing, and the machine that pays](032-break-even-weights-and-quantizing.md) | Accepted |
| 39 | [The gateway picks the GPU replica; eviction from vLLM's KV events, else estimated from its metrics](039-gateway-picks-the-gpu-replica.md) | Amended by [56](056-skypilot-plain-clusters-with-gate.md), [98](098-kv-events-only-through-gate.md) |
| 42 | [GPUs on your own Kubernetes cluster: KServe or llm-d, over plain HTTP, priced per node type](042-gpus-on-your-own-kubernetes.md) | Accepted |
| 49 | [Batch work fills running GPUs' headroom; batch demand never starts one; more providers' batch APIs](049-batch-fills-running-gpu-headroom.md) | Accepted |
| 56 | [SkyPilot as plain clusters, one per replica, each behind a keyed gate with a dead-man lease; no SkyServe](056-skypilot-plain-clusters-with-gate.md) | Accepted |
| 63 | [Cold starts timed per phase, paid back in the break-even; the weights cache an opt-in volume that only an admin deletes](063-cold-starts-timed-weights-cache.md) | Accepted |
| 95 | [A GPU deployment's record is kept in Postgres; Redis has the published copy](095-gpu-deployment-record-in-postgres.md) | Accepted |
| 98 | [KV events leave a SkyPilot replica only through its gate](098-kv-events-only-through-gate.md) | Accepted |
| 112 | [GPUs for speech too, kept warm by the clock, and on spot only when the expected savings pay for the start](112-speech-gpus-schedules-spot-math.md) | Accepted |

## Identity and spend

| # | Decision | Status |
|---|---|---|
| 127 | [One place for what every team gets](127-one-place-for-what-every-team-gets.md) | Accepted |
| 126 | [Who may sign in, and what keys may do](126-who-may-sign-in-and-what-keys-may-do.md) | Accepted |
| 123 | [Laptops sign in through the gateway's console and hold an hour's token with a user's rights](123-laptops-sign-in-with-short-tokens.md) | Accepted |
| 8 | [Generic OIDC, Entra first](008-generic-oidc-entra-first.md) | Amended by [123](123-laptops-sign-in-with-short-tokens.md) |
| 19 | [The IdP owns identity; Merit Order owns teams; user records decide team and role](019-idp-owns-identity-teams-ours.md) | Amended by [65](065-record-lowers-key-role-allowed-secrets.md) |
| 21 | [Every cost is visible next to the switch that controls it](021-every-cost-next-to-its-switch.md) | Accepted |
| 37 | [Google sign-in: a Workspace domain is required, and email lists stand in for groups](037-google-sign-in-requires-workspace-domain.md) | Amended by [48](048-google-groups-via-cloud-identity.md) |
| 40 | [Costs are checked against providers' own cost APIs, daily, by model](040-costs-checked-against-provider-cost-apis.md) | Amended by [45](045-provider-batch-apis.md), [50](050-cur-and-azure-exports-as-sources.md) |
| 48 | [Google Groups from the Cloud Identity API, as a service account with the Groups Reader role](048-google-groups-via-cloud-identity.md) | Accepted |
| 50 | [AWS's CUR 2.0 and Azure's cost exports as bill sources, read by manifest; one source per bill](050-cur-and-azure-exports-as-sources.md) | Accepted |
| 64 | [GPUs counted at what they cost to run; savings after GPU cost; one budget total for every surface](064-gpus-counted-at-cost-to-run.md) | Accepted |
| 65 | [A person's record lowers a key's role, never raises it; a saved configuration reads only allowed secrets](065-record-lowers-key-role-allowed-secrets.md) | Amended by [96](096-lead-keys-for-own-team.md) |
| 66 | [An unknown price is refused, not served free; spend counters checked against the ledger, Redis without persistence](066-unknown-price-refused-counters-checked.md) | Accepted |
| 69 | [People sign in to the console with an account (a password here, or SSO), not a pasted key; keys are for harnesses and services](069-people-sign-in-with-accounts.md) | Amended by [73](073-two-factor-for-local-accounts.md), [85](085-agents-sign-in-with-oauth.md) |
| 73 | [Two-factor sign-in for local accounts: authenticator codes and recovery codes](073-two-factor-for-local-accounts.md) | Accepted |
| 74 | [Cheaper models as a budget runs out, not only a refusal at 100%](074-cheaper-models-as-budget-runs-out.md) | Accepted |
| 96 | [A team lead's keys are for people already on their team](096-lead-keys-for-own-team.md) | Accepted |
| 97 | [A provider add-on that costs extra needs a price on the route](097-billed-addons-need-route-price.md) | Accepted |
| 103 | [SCIM and sign-in meet on the object ID; where they don't, an email match can only take access away](103-scim-and-sign-in-share-oid.md) | Accepted |
| 104 | [What a provider bills on top of tokens needs a price on the route, or isn't sent](104-extra-billed-items-need-price.md) | Amended by [107](107-openai-search-prices-shipped.md), [110](110-code-interpreter-priced-by-container.md) |
| 106 | [Output tokens are what the total shows, when it shows more than the completion](106-output-tokens-from-total.md) | Accepted |
| 107 | [OpenAI's web search and file search prices are shipped; the reply keeps the hosted calls](107-openai-search-prices-shipped.md) | Amended by [110](110-code-interpreter-priced-by-container.md) |
| 110 | [Code interpreter is priced by the container, one 20-minute session each, at the size the request asked for](110-code-interpreter-priced-by-container.md) | Accepted |

## Security

| # | Decision | Status |
|---|---|---|
| 125 | [Kill switches are checked in memory and reach every gateway in seconds](125-kill-switches-reach-every-gateway.md) | Accepted |
| 124 | [Every change leaves a trail, recorded in one place whether or not the endpoint thought of it](124-every-change-leaves-a-trail.md) | Accepted |
| 71 | [Request screening starts in shadow, with fixed rules on what agents do, not a detector](071-screening-starts-in-shadow.md) | Amended by [79](079-secret-redaction-in-requests.md), [80](080-risky-tool-calls-held-back.md) |
| 75 | [An MCP gateway: servers registered once, reached with a Merit Order key, tools pinned](075-mcp-gateway-with-pinned-tools.md) | Amended by [85](085-agents-sign-in-with-oauth.md), [90](090-mcp-gateway-rewrites-every-answer.md) |
| 76 | [What agents bring, limited in their model requests](076-what-agents-bring-limited.md) | Accepted |
| 79 | [Secrets in requests: redacted with a marker that's the same every turn, or new ones blocked](079-secret-redaction-in-requests.md) | Accepted |
| 80 | [Risky tool calls are held back in the answer, not refused in the next request](080-risky-tool-calls-held-back.md) | Accepted |
| 81 | [Input normalization: base64 and hex decoded and read with the same rules](081-decode-base64-hex-before-screening.md) | Accepted |
| 82 | [Moderation: OpenAI's free endpoint on each task's first prompt; beside the call in shadow, before routing to act](082-moderation-on-new-prompts.md) | Amended by [94](094-moderation-skipped-is-not-pass.md) |
| 83 | [A sampled audit of untrusted content, checked by a model after the fact](083-sampled-audit-of-untrusted-content.md) | Accepted |
| 84 | [After untrusted content, route to the models that resist prompt injection best](084-injection-resistant-models-after-untrusted.md) | Accepted |
| 85 | [Agents sign in to the MCP gateway with OAuth, approved in the console](085-agents-sign-in-with-oauth.md) | Accepted |
| 90 | [The MCP gateway writes every answer again, and pins a server's instructions like a tool](090-mcp-gateway-rewrites-every-answer.md) | Accepted |
| 94 | [Moderation that may not see a prompt doesn't wave it through](094-moderation-skipped-is-not-pass.md) | Accepted |
| 111 | [HIPAA: routing by the operator's word, a team policy no header loosens, and no copy kept](111-hipaa-routing-and-team-policy.md) | Accepted |

## Reporting

| # | Decision | Status |
|---|---|---|
| 47 | [ClickHouse holds a copy of the ledger for large reports; Postgres stays the record](047-clickhouse-copy-of-the-ledger.md) | Accepted |
| 70 | [Attribution is tags: Claude Code's agent labels recorded as tags, 32 tags a request, and a capabilities answer for services](070-attribution-is-tags.md) | Amended by [72](072-tiers-route-listing-data-policy.md) |
| 78 | [Work types for reports: each task labeled once, by rules or a local embedding model](078-work-types-for-reports.md) | Accepted |
| 115 | [A replicated ClickHouse cluster: majority writes, and reads that see them](115-clickhouse-replicated-cluster.md) | Accepted |
| 100 | [Late ledger rows say which hour to recompute; the rollup remembers where it stopped](100-late-ledger-rows-mark-hours.md) | Accepted |
| 116 | [Whether compression helps is measured by holding sessions out at random](116-compression-measured-by-a-holdout.md) | Accepted |

## Evals

| # | Decision | Status |
|---|---|---|
| 20 | [Quality scores are measured with graded tasks; judges only where nothing else works](020-graded-task-quality-scores.md) | Superseded by [28](028-quality-from-published-benchmarks.md) |
| 30 | [Measured scores on the same scale as published ones, from hard tasks only](030-measured-scores-on-published-scale.md) | Accepted |
| 34 | [Evals try failed requests again, and reruns fill in what a run skipped](034-eval-retries-and-rerun-fill-in.md) | Accepted |
| 35 | [A codebase suite: real changes from this repository's history, graded by their own tests](035-codebase-suite-from-repo-history.md) | Accepted |
| 114 | [Load tests run the real path with a built-in fake provider](114-load-tests-use-a-fake-provider.md) | Accepted |

## Media and speech

| # | Decision | Status |
|---|---|---|
| 77 | [OCR: Mistral's API, priced per page, routed like embeddings](077-ocr-endpoint.md) | Amended by [88](088-provider-neutral-endpoint-contracts.md) |
| 86 | [Media endpoints, each in the API its clients speak, routed like embeddings](086-media-endpoints-in-client-apis.md) | Amended by [88](088-provider-neutral-endpoint-contracts.md), [113](113-live-transcription-realtime-sessions.md) |
| 89 | [An image in a chat is made by the images path, and answered in the client's format](089-images-in-chat-via-images-path.md) | Accepted |
| 113 | [Live speech to text is OpenAI's Realtime transcription session, with turns the gateway owns](113-live-transcription-realtime-sessions.md) | Accepted |

## Project

| # | Decision | Status |
|---|---|---|
| 11 | [AGPL-3.0-only license](011-agpl-license.md) | Superseded by [55](055-agpl-3-0-only-license.md) |
| 55 | [AGPL-3.0-only license](055-agpl-3-0-only-license.md) | Amended by [68](068-contributions-under-a-cla.md) |
| 68 | [Contributions under a CLA: a license grant to Espeto LLC, not an assignment; signed on the pull request through an in-repo workflow](068-contributions-under-a-cla.md) | Accepted |

## Still open

- An embedding feature source for the learned router ([44](044-learned-router-corrects-the-rules.md)). Judged labels ([52](052-judged-labels-for-learned-router.md)) are built, opt-in per team, and tested only against mocks.
