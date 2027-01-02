# Merit Order feature sheet

Merit Order is a self-hosted, open-source (AGPL-3.0) LLM gateway. For each request sent with `model: "auto"`, it works
out how demanding the work is and sends it to the cheapest model and backend that's good enough, counting what it would
cost to rebuild the prompt cache somewhere else. It caches prompts for you, keeps sessions where their cache is, sends
work that can wait to batch prices or idle GPUs, starts and stops your GPUs at break-even, and records every request
with what it cost, what it would have cost without Merit Order, and why.

> [!WARNING]
> **Pre-production: version 0.1.0.** Everything below is built and tested in CI, but most of it only against mocks of
> each provider's API ([Honest limits](#honest-limits)). What the 0.1.0 images don't
> have yet is under [Unreleased](../CHANGELOG.md#unreleased). Don't send it real traffic without an organization budget set.

Numbers come from the shipped configuration (`config/meritorder.yaml`), its price list (`config/prices.json`,
November 12, 2026) and the worked examples in [Concepts](concepts.md). Where a number is an illustration rather than a
measurement, it says so.

![Your tools send requests to the Merit Order gateway, which levels the work, keeps the models that qualify, and picks the cheapest route among your GPUs and provider APIs](img/overview-merit-order.svg)

## How it saves money

| Lever | What it does | Example |
|---|---|---|
| [Cheapest qualifying route](#cheapest-qualifying-route) | The cheapest model at or above the work's level, priced for the whole session | Haiku 19× cheaper than Sonnet for a level-3 session |
| [Sticky sessions and caching](#sticky-sessions-and-prompt-caching) | Cache markers added, sessions kept where their cache is | $0.01 instead of $0.25 after a 20-minute pause |
| [Expected total cost](#expected-total-cost-the-default) | Counts a failure's cost to a person; escalates a struggling task (opt-in) | $3.08 vs $3.68 per finished task |
| [Reasoning effort](#reasoning-effort-by-level) | Low effort for simple work | $0.005 per 1,000 reasoning tokens not written |
| [Compression](#tool-output-compression-that-keeps-the-cache) | Long tool output shortened the same way every turn | $0.06 less on a 100,000-character test log |
| [Batches](#batch-prices-and-spare-gpu-capacity) | Work that can wait at batch prices or on idle GPUs | $75 instead of $150 |
| [GPUs at break-even](#self-hosted-gpus-at-break-even) | Open models on your GPUs when steady load pays | starts above $19.20 an hour of API spend |
| [Response cache](#response-cache-opt-in) | Exact repeats answered for $0 | $0.48 a day instead of $100 |
| [Budgets and caps](#budgets-and-runaway-agent-caps) | Requests refused before they're sent | a looping session stopped at $20 |

### Cheapest qualifying route

Every model has a 1 to 5 score for coding and for general work, from published benchmarks. A request gets a level.
Models scoring at least that level, with room in their window and allowed for the team, qualify, and every route of
each is priced for the rest of the session: `cost of a route = rebuild + expected turns × cost per turn`. `rebuild` is
zero where the cache is already warm; expected turns are the turns so far, kept between 3 and 30
(`routing.min_expected_turns`, `max_expected_turns`).

**Worked example** (router estimates, prices of November 12, 2026). A new coding session at level 3, 30,000 tokens in,
priced for three turns:

| Route | Score | Estimate for 3 turns |
|---|---|---|
| Claude Sonnet 5.6 on Anthropic (the shipped savings baseline, `baseline_model: claude-sonnet`) | 4.6 | $0.122 |
| Gemini 4 Argon (Vertex, Gemini API) | 3.4 | $0.102 |
| GPT-6.1 Terra (Azure, OpenAI) | 4.2 | $0.051 |
| **Claude Haiku 5.5 on Anthropic, Bedrock, Vertex or Foundry (chosen)** | 3.0 | **$0.0064** |
| Claude Haiku 5.5 on OpenRouter | 3.0 | $0.0067 |

Each row is the router's own estimate (`Router.estimate`). Sonnet's prices: input $2, cache read $0.10, 5-minute write
$2.50, 1-hour write $4, output $10 per million tokens. The estimates count a pause of 5 to 60 minutes on one later turn
in ten (decision 60), and OpenRouter's 5.5% fee for buying credits (decision 118), which is why Haiku goes direct. Haiku is about 19 times cheaper than
Sonnet here. A level-4 agent task ("fix the race condition") with 80,000 tokens goes to GPT-6.1 Terra at $0.116 for
three turns, against $0.562 on Claude Opus 5.5 through Anthropic, Bedrock, Vertex or Foundry. A request that names a
model always gets that model; Merit Order only picks the cheapest of its routes.

### Sticky sessions and prompt caching

Merit Order adds Claude's cache markers when the client set none, sets OpenAI's `prompt_cache_key`, and never changes
the early part of the prompt, so the provider's cache keeps hitting. A session stays on its route unless moving saves
at least 10% plus $0.01 (`routing.switch_margin_pct`, `switch_margin_usd`), and keeps its model outright within a task.
On the shipped Claude backends (`cache_ttl_seconds: 3600`) a session's first turn gets a 5-minute cache, and later turns
a 1-hour one only where that's expected to be cheaper (decision 120). Subagents keep their own routing state.

**Worked example** (arithmetic from Claude Sonnet 5.6's list prices). A 100,000-token conversation adding 2,000 tokens
a turn: the 1-hour cache costs $0.003 more per turn, and after a 20-minute break the next turn reads the prefix for
$0.01 instead of writing it again for $0.25. Moving an 80,000-token Claude Opus 5.5 session to a cold Claude backend
would cost $0.37 to rebuild, against $0.038 a turn where it is. Checked live: gateway-added Claude caching, turns 2+ at
a tenth of the price.

### Expected total cost (the default)

With `routing.model_choice: expected_cost`, `auto` picks the model with the lowest expected cost to finish the task:
the try, plus its chance of failing times what a failure costs (a person's time and the next attempt). The person's
cost (`human_cost_usd`, $1 by default) is for a failed level-5 agent task; each level below puts a third as much at
stake, so easy work goes to the cheapest model that meets its level. With the cascade on (opt-in), failing tests and
corrections lower the model's chance and the task escalates when continuing would cost more. `cost_per_success`
(opt-in) counts tokens only.

**Worked example** ([Routing](guides/routing.md)). A 30,000-token coding:3 task puts $0.11 at stake: Claude Haiku
($0.0064 a try, 70%) comes to ~$0.04 to finish, against GPT-6.1 Terra's ~$0.07 ($0.051 a try, 82%), so Haiku goes. A
level-5 agent task goes to Gemini 4 Carbon ($0.26 a try, at its launch price, which ended November 30, 2026) rather than Claude Fable ($1.22). With cost per success,
DeepSeek V4.1 Flash (a 62% chance) costs $0.0019 a try and $0.0054 per success, against Haiku's $0.0091, and for
level-5 coding Gemini 4 Carbon comes to $0.93 per success against Claude Fable 5.2's $1.74. On the routing simulator
(2,000 tasks, $15 per failed attempt), expected total cost spends $0.41 in model spend per finished task against the
threshold's $1.05, and no more on any kind of work; it finishes 97.7% of tasks against 97.5%, at $3.08 against $3.68
per finished task in total ($3.46 for always-Sonnet). The cascade finishes 0.1 points more at $3.09 and a
third more model spend, so it stays opt-in.

### Reasoning effort by level

For `auto`, effort follows the level: low for 1 and 2, medium for 3, high for 4 and 5 (`routing.effort_by_floor`), set
once per session so the cache holds. A client's own effort wins. Models' defaults differ (Claude Opus 5.5 and Haiku 5.5
default to medium, most others to high). Illustration: at GPT-6.1 Terra's $5 per million output tokens, each 1,000
reasoning tokens a level-1 question doesn't write saves $0.005. It isn't reported as its own savings cause.

### Tool-output compression that keeps the cache

Off by default, per team, tool results only: it can cost more than it saves when an agent goes back for what was cut.
**The rules** (`compression: {enabled: true}`) strip terminal codes,
collapse repeated lines, and cut results of 32,000 characters or more to 24,000 (`max_chars`): the first 60% and last 40%
(`head_fraction`), plus the first failures in between; results under 4,000 characters (`min_chars`) and file reads
(`skip_tools`) are left alone. **Rules for commands** (`compression.commands`) turn passing tests into a count and list
a repeated compiler error once with every place. **The model** (`compression.model`, LLMLingua-2 in its own service)
drops the least useful words from prose. **Line picking** (`compression.lines`) has a cheap model choose which lines of a
command's long output to keep; it never rewrites one, and file contents and diffs are left alone. Each result is cut the same way every turn, so the prompt cache holds. **To see
whether it helps**, `compression.holdout` sends a random share of sessions uncompressed, and Reports → Compression
compares what whole sessions cost and how often their tasks succeed.

Illustration: a 100,000-character test log becomes about 24,000 characters, roughly 25,000 fewer tokens: on Claude
Sonnet 5.6, $0.06 less on the turn it arrives and $0.0025 less on every later turn. Measured on the published
LLMLingua-2 models, the model removes 5 to 13% of a web page, docs or search result, and nearly nothing from code, logs
and JSON. With Claude Haiku 5.5 picking lines for Claude Sonnet 5.6, live sessions on made-up tasks cost 31% to 43% less when the agent
printed everything in full, with every task done right, and showed no clear difference when it shortened its own output. Nothing
has been measured on real work yet.

### Batch prices and spare GPU capacity

OpenAI's Batch API and Anthropic's Message Batches, each request routed among providers' batch APIs (ten supported)
and running GPUs' spare capacity. GPU work runs at low priority, never starts a GPU, and moves to a batch API after 12
hours. Batch APIs cost about half the live price (Moonshot 40% off, xAI 20%). Illustration: 10,000 summaries of 5,000
tokens in and 500 out on Claude Sonnet 5.6 cost $150 live and $75 at the batch price. Tested against mocks only.

### Self-hosted GPUs at break-even

vLLM through SkyPilot (AWS, GCP, Azure, Lambda, RunPod, Nebius, Kubernetes and CoreWeave, Vast, Fluidstack, Paperspace,
DigitalOcean, Mithril, Seeweb, Slurm with Pyxis), Kubernetes (KServe or llm-d) or your own servers. A replica starts
when the traffic it could serve would cost more than its hourly price plus 20% (`serve.margin`) at API prices for 10
minutes, and drains below break-even after at least 30 minutes of serving. While running, it's priced at 2% of the API
price up to 60% load, so it wins the work it qualifies for until it fills. A replica whose lease the controller stops
renewing deletes its machine. Savings are reported after the GPU's cost, idle time included.

**Worked example** ([Concepts](concepts.md#your-gpus-baseload-and-peakers)). The shipped `gpu-qwen-coder` deployment
(Qwen3 Coder Next on four H100s, fallback price $16 an hour) starts once its work would cost more than $19.20 an hour
at API prices. On November 11, 2026 spot prices, only level-1 work could pay: gpt-oss-20b on one L4 ($0.12 an hour) from
about 72,000 tokens a minute. Tested on a local kind cluster and one Lambda replica, not yet a full cloud cycle.

### Response cache (opt-in)

An exact-match cache per team (`response_cache: {enabled: true, ttl_seconds: 3600}`) or per request
(`X-MeritOrder-Cache: on`), keyed by team or user. Hits cost $0. Illustration: a pipeline sending the same $0.02 request
5,000 times a day pays for it about 24 times ($0.48) instead of 5,000 ($100). It stores content, so it's off unless a
team turns it on.

### Budgets and runaway-agent caps

Monthly budgets for the organization, each team and each person, a GPU budget and fleet caps, rate limits, a
per-session cap (`max_session_usd`) and a per-request ceiling (`max_request_usd`, $25 shipped), all checked before a
request is sent. Illustration: 128,000 output tokens on Claude Fable 5.2 ($40 per million) with 500,000 tokens in ($10
per million, written to the cache) has a worst case of $10.12, under the $25 ceiling; at $5, cheaper candidates are used or the request is
refused with what it would have cost. A team's `max_session_usd: 20` stops a looping agent session at $20, subagents
included.

### Savings by cause, checked against bills

Every request gets a ledger row (never content) with its cost, what the baseline model would have cost, and savings in
seven causes that add up with no double counting: routing, prompt caching, self-hosting, batch discount, compression by
the rules, compression by the model, response cache. The worker compares the ledger with Anthropic's, OpenAI's, AWS's,
Google Cloud's and Azure's cost data every 6 hours, and alerts when a settled day differs by at least $1 and 5%. So far
only OpenRouter's costs have been compared with a real bill (they matched for every request).

## How it judges and routes

- **Levels from the work, never length:** rules on wording and tools, no model call, visible on Reports → Levels.
  Tools say it's coding; hard wording ("race condition", "security") raises the level, the tool count doesn't.
- **Scores against a fixed bar:** Epoch AI's benchmark data, daily. A 5 is 69.9% on FrontierSWE-hard coding tasks, so a
  new model changes nobody else's score (decision 58). Fable 5.0, Terra 4.2, Sonnet 4.6, Haiku 3.0.
- **Your own evals** (`meritorder eval`) and a **learned router** proven in shadow mode (opt-in) refine both.
- **Every decision has a reason** in the ledger: `classified coding:4 (coding: 40 tools; hard wording (race
  condition): +1)`. How it all fits: [Concepts](concepts.md).

## Works with your tools, under your control

`meritorder setup claude-code`, `setup codex` and `setup pi` ([Connect your tools](guides/connect-your-tools.md)).
OpenAI Chat Completions and Responses, Anthropic Messages, embeddings, batches, live transcription, images, rerank and
OCR, each with one provider-neutral contract; 14 provider APIs plus any OpenAI-compatible server. Self-hosted with
Compose or Helm; local accounts or SSO, SCIM, virtual keys and roles; no content stored unless a team opts in; request
security and an MCP gateway, opt-in and shadow first ([Security](guides/security.md)).

For a company: laptops sign in through the browser, admins can stop a person, team, model, provider or everything in
seconds, every change leaves a record, one set of rules covers every team, and a page at `/help` tells people how to start
([Roll out to a company](guides/enterprise-rollout.md)).

## How it compares

Checked on November 15, 2026 against each product's current public docs. "Partial" means the product does part of it,
or does it a different way; the numbered notes below the table say how, with sources. A ✓ for Merit Order means built
and tested in CI, which for most rows means against mocks ([Honest limits](#honest-limits)).

| Capability | Merit Order | LiteLLM proxy | OpenRouter Auto Router | Cloudflare AI Gateway | Portkey | Not Diamond | RouteLLM | Kong AI Gateway | Requesty | Helicone |
|---|---|---|---|---|---|---|---|---|---|---|
| Quality-floor routing from the work | ✓ | partial (1) | ✓ (2) | ✓, beta (3) | ✗ (4) | ✓ (5) | partial (6) | partial (7) | partial (8) | ✗ (9) |
| Cache-aware routing | ✓ | partial (1) | ✓ (2) | ✓ (3) | ✗ | ✗ | ✗ | partial (7) | partial (8) | ✗ |
| Cost per success | ✓, opt-in | ✗ | ✗ | partial (3) | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ |
| Learned router from your outcomes | ✓, opt-in (10) | partial (1) | ✗ (2) | ✗ | ✗ | ✓ (5) | partial (6) | ✗ | ✗ | ✗ |
| Self-hosted GPU autoscaling at break-even | ✓ (11) | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ |
| Bill reconciliation | ✓ (12) | partial (13) | n/a: it is the bill | ✗ | ✗ | n/a | ✗ | ✗ | ✗ | ✗ |
| Savings attribution by cause | ✓ | partial (13) | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ |
| Self-hostable | ✓ | ✓ | ✗ | ✗ | ✓ | partial (5) | ✓ | ✓ | ✗ | ✓ |
| Open source | ✓ AGPL-3.0 | ✓ MIT core (14) | ✗ | ✗ | ✓ MIT (4) | ✗ | ✓ | partial (7) | ✗ | ✓ (9) |

Martian isn't in the table: its documentation now lists a gateway and other products, and its router pages return 404
([docs.withmartian.com](https://docs.withmartian.com/)). We couldn't confirm with Martian whether the router is still
offered.

<details>
<summary>Notes and sources for the table</summary>

1. LiteLLM's Auto Routing (beta since v1.94.0) puts each request in one of four tiers with a heuristic scorer whose
   dimensions include prompt length, or with an LLM classifier, keyword rules or a plugin. Tiers map to models you
   choose; there are no quality scores per model. Session affinity (off by default) and a prompt-caching check keep a
   session or a cached prefix on one deployment, but a move's rebuild cost isn't priced. With `adaptive: true` it
   learns within a tier's pool by Thompson sampling, crediting feedback to the model that served
   ([auto routing](https://docs.litellm.ai/docs/proxy/auto_routing)).
2. A decision model rates each request on eleven aspects, and the policy "weighs that rating against live prices, cache
   status, and benchmark performance" within a `cost_tier`. "Switching models costs extra while the new model rebuilds
   the prompt cache, so the router is restrained about it", and it also picks a reasoning effort per request. It
   learns from OpenRouter's aggregate usage, not from your outcomes
   ([Auto Router](https://openrouter.ai/docs/guides/routing/routers/auto-router)).
3. A classifier estimates the task's type and difficulty; a scoring step ranks models by expected quality against
   cost, and it "switches models only when the expected benefit outweighs the cost of losing the cache". Its launch
   benchmark reports cost per success, but that's a published result, not a routing objective you can set
   ([Auto Router docs](https://developers.cloudflare.com/ai-gateway/features/auto-router/),
   [launch post](https://blog.cloudflare.com/auto-router/)).
4. Conditional routing matches metadata, request parameters and the URL path with operators such as `$eq` and
   `$regex`, not the prompt's content. The gateway is MIT; semantic caching is in the hosted and enterprise versions.
   Palo Alto Networks acquired Portkey in 2026
   ([conditional routing](https://portkey.ai/docs/product/ai-gateway/conditional-routing),
   [GitHub](https://github.com/Portkey-AI/gateway)).
5. Pre-trained routers for chat and code, and custom routers trained on your prompts, responses and scores. A router,
   not a gateway. VPC deployment on enterprise tiers. Shadow mode isn't documented
   ([docs](https://docs.notdiamond.ai/docs), [router training](https://docs.notdiamond.ai/docs/router-training-quickstart),
   [pricing](https://www.notdiamond.ai/pricing)).
6. A research framework: learned routers between one strong and one weak model, trained on Chatbot Arena preference
   data, which you can retrain yourself ([GitHub](https://github.com/lm-sys/RouteLLM)).
7. The `semantic` algorithm matches prompt embeddings to model descriptions you write; consistent hashing gives
   header-based stickiness. AI Proxy Advanced is part of the enterprise offering, though Kong Gateway itself is open
   source ([AI Proxy Advanced](https://developer.konghq.com/plugins/ai-proxy-advanced/)).
8. An LLM you choose classifies the first user message against route labels you write, with a confidence threshold.
   A conversation's route is pinned for 60 minutes so prompt caches keep working; a switch's cost isn't priced
   ([auto routing](https://docs.requesty.ai/features/auto-routing)).
9. Latency-based, weighted and cheapest-option load balancing; no routing on the work. Mintlify acquired Helicone in
   March 2026, and the gateway is in maintenance mode. The repository is open source; its README and repository
   metadata name different licenses ([GitHub](https://github.com/Helicone/ai-gateway),
   [announcement](https://www.mintlify.com/blog/mintlify-acquires-helicone)).
10. Shown on synthetic traffic only; how it does on real traffic is what its shadow report is for.
11. Tested on a local kind cluster with a stand-in vLLM and one real Lambda replica, not yet a full cloud cycle.
12. Seven bill sources. Only OpenRouter's costs have been compared with a real bill; the others run against mocks.
13. "Spend capture rate" compares tracked spend with OpenAI's Organization Costs API; other providers are compared by
    hand ([spend capture rate](https://docs.litellm.ai/docs/proxy/spend_capture_rate)). Its auto-routing benchmark
    reports savings against a baseline, cache reads and writes included for supported Anthropic requests, as one
    figure rather than split by cause.
14. MIT core with a commercial enterprise license for some features ([GitHub](https://github.com/BerriAI/litellm)).

</details>

**What this shows.** Of the tools we checked on November 15, 2026, none combines most of these rows, but several
aren't unique. OpenRouter's and Cloudflare's Auto Routers both judge the task and weigh losing a prompt cache before
switching models; both are hosted only. Not Diamond trains routers on your data, with more history than Merit Order's
learned router. Azure's Foundry model router
([how it works](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-router-how-it-works)) and
Bedrock's Intelligent Prompt Routing ([docs](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-routing.html))
route with trained models, neither on cache signals or your own outcomes; the open-source
[vLLM Semantic Router](https://github.com/vllm-project/semantic-router) combines classifiers, rules and a semantic
cache. What we found nowhere else: starting and stopping your GPUs from what the traffic would cost at API prices,
savings split by cause, and costs checked against several providers' bills (LiteLLM does OpenAI's).

**Where others are ahead.**

- **A hosted service.** OpenRouter and Cloudflare run at very large scale, with nothing to deploy. Merit Order is
  something you operate: Postgres, Redis, a worker, and optionally a GPU controller.
- **Maturity and production use.** LiteLLM, Kong, Portkey and OpenRouter are used in production by many organizations.
  Merit Order is 0.1.0, and most of it has been tested only against mocks.
- **Provider breadth.** LiteLLM covers over 100 providers and OpenRouter hundreds of models. Merit Order has 14
  provider APIs plus any OpenAI-compatible server.
- **Enterprise features.** Kong and Portkey (now part of Palo Alto Networks) have broader guardrail catalogs and API
  management than Merit Order's request security and MCP gateway, and hosted detectors Merit Order leaves out of the
  request path on purpose (decision 71).


## Honest limits

Merit Order is 0.1.0. About 4,500 tests run in CI (95% line coverage floor), each gateway, storage and state test
against both in-memory stores and real Redis and Postgres. But most provider behavior is tested against mocks written
from the providers' docs.

**Checked live so far:** OpenRouter, Anthropic, OpenAI, Mistral, Foundry, Azure OpenAI, Gemini on Vertex AI and Claude on Bedrock (smoke tests, `auto` routing, prompt caching in real
sessions, OpenRouter's recorded costs against its bill), Claude Code sessions, the Docker Compose stack, GPUs on a
local kind cluster with a stand-in vLLM, one SkyPilot replica on Lambda, model-based compression on a laptop, and
ClickHouse reports at 20 million rows.

**Still needs live accounts:** smoke tests on Claude on Vertex, the Gemini API, xAI, DeepSeek, Moonshot, Z.ai and MiniMax, real batch APIs and bills, Anthropic caching savings
against an invoice, a full GPU cycle on a real cloud, Entra device login and Google sign-in, real Codex CLI and pi
sessions, and the routing signals (chances, outcome signals, judged labels, exploration) on real traffic.

**Known gaps in the design:** the level rules are word lists, so a listed word raises a task whatever it's about
("security" in "update the security page's footer" makes it level 4). Some scores are estimated from general ability.
Token counts are estimates corrected per model by its replies. Sessions that switched backends and the rebuild cost
they paid aren't reported yet, and neither is what lower reasoning effort saved.

The full list is in [Status](reference/status.md). What 0.2.0 waits for is in [ROADMAP.md](../ROADMAP.md).
