# Concepts

Merit Order asks two questions of every request sent with `model: "auto"`: **how hard is this work**, and **what's the
cheapest model that's good enough for it**. This page explains both, with real numbers, so you can predict where a
request will go.

![A request with model auto gets a level, the models that score at least that level qualify, and every route of those models is priced for the session; the cheapest wins](img/concepts-route-funnel.svg)

A request that **names a model** (`claude-opus`, `gpt-sol`, ...) skips both questions: it always gets that model,
and Merit Order only chooses where to run it ([below](#requests-that-name-a-model)).

The numbers here come from the shipped configuration and its price list (`config/prices.json`) on 11 and 12 November
2026. Prices and scores refresh on their own, so yours will drift.

## Levels

The level says how demanding the work is. Simple rules set it from the request itself, with no model call, so it's
instant and free.

| The request | Level |
|---|---|
| Plain text | general 2 |
| Plain text, the whole request under ~400 tokens: a question on its own | general 1 |
| Plain text with analyze, compare, plan, strategy, trade-offs, evaluate, reason | general 3 |
| Any tools, or text that looks like code (code fences, `def`, stack traces, file names, "refactor", "bug", SQL) | coding 3 |
| Coding with simple wording only (write tests, rename, typo, lint, docstring, bump a version) | coding 2 |
| Coding with hard wording (race condition, security, performance, migration, multi-file, flaky) | +1 per sign, +2 at most |
| Coding with the hardest wording (architecture, "design a…", system design, codebase-wide refactor) | coding 5 |
| Coding, and the new prompt says the last answer was wrong ("that's wrong", "still not working", "revert") | +1 |

Levels stop at 5. Where the lists overlap, the hardest wins.

**Tools say it's coding; wording says how hard.** An agent sends dozens of tools whatever the task, so the tool count
doesn't set the level (decision 61). Words are read from the last two messages a person wrote, not from tool results
or what the harness adds (Claude Code's CLAUDE.md reminders, Codex's AGENTS.md).

| Request | Level |
|---|---|
| "What's the capital of Portugal?" | general 1 |
| "Draft a reply to this customer email" (pasted) | general 2 |
| "Compare these three vendor proposals" | general 3 |
| "Why does this function return None?" with a code block | coding 3 |
| A coding agent (40 tools) asked to "write unit tests for the date parser" | coding 2 |
| The same agent asked to "add a --dry-run flag to the deploy command" | coding 3 |
| The same agent, 300,000 tokens into that task | coding 3, on a model whose window holds it |
| The same agent asked to "fix the race condition in the scheduler" | coding 4 |
| The same agent asked to "design a plugin system for the importers" | coding 5 |

**Length never raises the level.** A long conversation isn't harder work; it needs a model with room. Length only rules
out models whose window can't hold it ([Context windows](#context-windows)). The one place length counts is the short
question, and there it can only lower a level.

**A task keeps its level.** The level is set when a task starts (a new session, or a new prompt from a person) and
holds for every request of the task, so the model and its cache stay put while the agent works. Work that proves
harder goes up at the next prompt, never mid-task.

**Clients can take over.** `X-Route-Floor: coding:4` sets the level exactly and is never capped. `X-Route-Hint: cheap`
or `smart` moves it one down or up. Every `auto` reply says what it got in `X-MeritOrder-Floor`.

**Claude Code's side jobs get lower levels.** With its hint headers on, Claude Code labels each request. Side requests
(titles, summaries) are capped at level 1 and compaction summaries at level 3; conversation and subagent turns aren't
capped (Config → Routing → Claude Code request types).

**The rules are settings everyone can see.** Reports → Levels shows each rule and its word lists. Reports → Requests
shows why each request got its level, for example `classified coding:4 (coding: 40 tools; hard wording (race
condition): +1)`. Admins change them under Config → Routing → How requests get a level (`routing.levels`); a rule that
can't work (a level outside 1–5, an invalid or empty-matching pattern) is refused on save.

**A learned router can correct the rules** (opt-in). It learns from your traffic's outcomes, records what it would do
in shadow mode, and in route mode is used only when at least 80% sure ([Routing](guides/routing.md)).

## Scores

A score says how good a model is at a kind of work, **against a fixed bar**. The worker works it out once a day from
published benchmarks.

<a id="3-every-model-gets-a-score-for-each-kind-of-work"></a>

**What a score means.** By default (source `epoch`), a score is the model's chance of solving a task as hard as
**FrontierSWE**, a set of real, hard software-engineering tasks. A 5 is the **anchor**: what the best model, Claude
Fable 5.2, solved when the scale was fixed (69.9% for coding, 76.9% for general work, November 12, 2026). Every model
scores 5 × its chance ÷ the anchor, between 1 and 5. One that solves 60% as many such tasks scores 3.

| Model | Chance on a FrontierSWE-hard task (coding) | Coding score | General score |
|---|---|---|---|
| Claude Fable 5.2 | 69.9% | 5.0 | 5.0 |
| Claude Sonnet 5.6 | 65.0% ‡ | 4.6 | 4.2 |
| Gemini 4 Carbon | 61.2% | 4.4 | 4.3 |
| GPT-6.1 Terra | 58.2% | 4.2 * | 3.8 |
| GPT-6 Astra | 57.7% | 4.1 | 4.1 |
| Claude Opus 5.5 | 57.2% | 4.1 | 4.0 |
| Gemini 4 Argon | 47.3% | 3.4 | 3.5 |
| GPT-6.1 Sol | 44.3% | 3.2 | 4.0 |
| Claude Haiku 5.5 | 40.7% | 3.0 † | 2.1 |
| GPT-6 Luna | 31.5% | 2.3 | 1.3 |
| Gemini 3.8 Flash | 24.3% | 1.7 | 1.7 |
| Gemini 3.5 Flash-Lite | 4.8% | 1.0 * | 1.0 |

\* Estimated from general ability: no coding results published yet.
† Set by hand (`quality_override`). Epoch's refit put it at 2.9, which would send ordinary coding to GPT-6.1 Terra at
about ten times the price; our own coding evals had it pass 14 of 15 hard tasks.
‡ Read on December 30, 2026. Sonnet 5.5, which it replaced in the shipped routes, had 54.8%, 3.9 and 3.5.

**Why a fixed bar.** If the best model were always 5, each stronger release would lower every other score though none
got worse, and the same work would move to dearer models. With a fixed bar, a new model scores 5 if it beats the
anchor, and nobody else's score moves (decision 58).

**Where the numbers come from.** [Epoch AI](https://epoch.ai/benchmarks) (CC BY 4.0) places every model and benchmark
on one ability scale fitted across about 40 benchmarks; a model's own FrontierSWE and FrontierCode results refine its
coding score. Alternatives: the [Artificial Analysis](https://artificialanalysis.ai) index
(`ARTIFICIAL_ANALYSIS_API_KEY`), or scores written by hand (`config`), for example from [your evals](guides/evals.md).

| Setting (Config → Routing → Quality scores) | Options |
|---|---|
| Scale | `absolute` (default): a 5 is the anchor (`quality.anchor`, 0.6994 coding, 0.7685 general). `best`: the best model is 5. `range`: weakest 1, best 5 |
| Reference task | FrontierSWE keeps level 3 within reach of models like Sonnet. A harder one, such as Remote Labor Index, spreads models apart and sends more work up |

**Models the source doesn't cover aren't picked by `auto`**: an optimistic guess would always win. They still answer
requests that name them, and their GPUs never start for `auto` traffic. A `quality_override` (Config → Models) puts
one back; it's also how to record that your own evals disagree with the benchmarks.

## Which models qualify

A model qualifies for a request when:

- its score for that kind of work is **at least the request's level** (level 5 today means only Fable);
- the conversation plus room for the reply **fits its context window** ([Context windows](#context-windows));
- the team **may use it** (Config → Teams → allowed models and backends).

Under expected total cost (the default) or cost per success, a model below the level also qualifies when its chance
of solving work at that level is at least 60% (`min_success_chance`).

## The cheapest route

<a id="5-the-cheapest-qualifying-route-wins"></a>

Each qualifying model has one or more **routes**: the providers that serve it (Anthropic, Bedrock, Vertex AI,
OpenRouter, your GPUs, ...). Merit Order prices every route and picks the cheapest.

**Prices are what you pay.** OpenRouter charges 5.5% for buying credits, which no price list shows; Merit Order counts it
(`purchase_fee_pct`), so a direct provider at the same list price is cheaper. Your own negotiated discount counts too
(`discount_pct`). To use one provider first at the same price, set [`backend_order`](guides/access-and-budgets.md#settings-for-every-team).

**Prices are live.** The worker refreshes them every 15 minutes: OpenRouter routes from OpenRouter's catalog, direct
provider APIs from LiteLLM's price list, cross-checked. Long-prompt prices apply (Claude Haiku 5.5 costs five times as
much above 100,000 prompt tokens). A price change, a list that can't be fetched, or two lists that disagree raise an
alert. **Unpriced routes are never used**: an unknown price must never look free (GPU routes excepted: they're charged
by GPU time).

**"Cheapest" means the rest of the session.** Each turn resends everything before it, and providers charge far less
for the part they still have cached:

```
cost of a route = rebuild + expected turns × cost per turn

rebuild        = getting the conversation into this provider's cache: zero if it's already there,
                 else the context at the write price, less the cache read the first turn already counts
cost per turn  = the cached part at the cache-read price
                 + new tokens at the write price (what the conversation grew by, or ~2,000 for a new session)
                 + ~600 output tokens at the output price
write price    = the input price where the provider caches on its own (OpenAI, Gemini, most others);
                 Claude's cache-write price, 5-minute or 1-hour (whichever is cheaper, on a backend that allows an hour)
expected turns = the turns so far, kept between 3 and 30
```

The five Claude backends in the shipped config (Anthropic, two for Bedrock, Vertex AI, Foundry) can keep their cache for
an hour in place of 5 minutes, and do in long sessions where that's cheaper. The router expects a pause of 5 to 60 minutes on the share of later turns your sessions have
shown (one turn in ten with little data), and adds that share of a rebuild to routes whose cache lasts under an hour
(decision 60). A new coding session at level 3, 30,000 tokens in:

| Model (route) | Score | Rebuild | Per turn | 3 turns |
|---|---|---|---|---|
| **Claude Haiku 5.5 (Anthropic, Bedrock, Vertex, Foundry)** | 3.0 | $0.0032 | $0.0008, then $0.0012 | **$0.0064** |
| Claude Haiku 5.5 (OpenRouter) | 3.0 | $0.0034 | $0.0009, then $0.0012 | $0.0067 |
| GPT-6.1 Terra (Azure, OpenAI) | 4.2 | $0.027 | $0.006, then $0.009 | $0.051 |
| Gemini 4 Argon (Vertex, Gemini API) | 3.4 | $0.053 | $0.013, then $0.018 | $0.102 |

A level-4 agent task ("fix the race condition"), 80,000 tokens in:

| Model (route) | Score | Rebuild | Per turn | 3 turns |
|---|---|---|---|---|
| **GPT-6.1 Terra (Azure, OpenAI)** | 4.2 | $0.074 | $0.009, then $0.016 | **$0.116** |
| Gemini 4 Carbon (Vertex, Gemini API) | 4.4 | $0.148 | $0.018, then $0.033 | $0.231 |
| Claude Opus 5.5 (Anthropic, Bedrock, Vertex, Foundry) | 4.1 | $0.374 | $0.038, then $0.075 | $0.562 |
| Claude Opus 5.5 (OpenRouter) | 4.1 | $0.395 | $0.040, then $0.079 | $0.593 |

"Then" is the later turns, with a tenth of a rebuild for pauses. OpenRouter's Claude rows include its 5.5% fee for buying
credits (decision 118).

**Sessions stay put.** Within a task (tool results coming back, no new prompt) a session keeps its model outright. At a
new task, moving must save at least 10% plus $0.01 over the rest of the session. So a session moves only when something
is clearly cheaper, its cache expired, it was compacted, it outgrew its model, or its model is down on every route.
That's what stops a session bouncing between Bedrock and Anthropic, paying to rebuild each time. Subagents in a Claude
Code session keep their own routing state, so they never reset the main conversation's.

**Near-ties go to speed.** Routes within 2% of the cheapest compete on measured speed (20% under `balanced`
priority, 100% under `speed`; `X-MeritOrder-Priority` or per team).

### Threshold, cost per success, or expected total cost

`routing.model_choice` (or per team) sets how `auto` weighs a cheaper model's lower chance of success:

| `model_choice` | Picks | Use it when |
|---|---|---|
| `expected_cost` (default) | Lowest expected cost to finish the task: the try, plus its chance of failing times what a failure puts at stake | You want a person's time counted |
| `cost_per_success` | Lowest cost per solved task: a failed try is paid, then redone on the threshold's pick | You count tokens only |
| `threshold` | The cheapest model scoring at least the level | You want the simplest rule to predict |

**What a failure puts at stake** (`human_cost_usd`, $1 by default: a minute at $60 an hour) is for a failed level-5
agent task. Each level below puts a third as much at stake (level 3: a ninth), a request under 8,000 tokens less again,
and a correction the whole amount (decision 67). So easy work goes to the cheapest model that meets its level, as
with the threshold.

- **Expected total cost, level 3:** the 30,000-token task puts $0.11 at stake. Claude Haiku tries for $0.0064 with a
  70% chance (~$0.04 to finish); GPT-6.1 Terra for $0.051 with 82% (~$0.07). Haiku goes first. A level-5 task at
  90,000 tokens goes to Gemini 4 Carbon ($0.26 a try, 62%, at its launch price, which ended November 30, 2026) rather than Claude Fable ($1.22, 70%).
- **Cost per success, level 3:** DeepSeek V4.1 Flash (coding 2.4, a 62% chance) costs $0.0019 a try and
  $0.0019 + 38% × $0.0091 = $0.0054 per success, against Claude Haiku's $0.0064 ÷ 70% = $0.0091. DeepSeek wins.
- **The cascade** (opt-in, `routing.cascade.max_escalations: 1`): inside a task, failing tests or "that's wrong" lower
  the model's chance, and the task moves to a stronger model when continuing would cost more. On Haiku, a failed run
  and "that's wrong" take it from 70% to 24%: continuing (~$1.00) loses to escalating to Terra (~$0.28).

On the routing simulator, expected total cost spends 60% less per finished task than the threshold, no more on any
kind of work, and finishes 0.2 points more. Every rule: [How it decides](reference/how-it-decides.md); the measurements:
[Routing](guides/routing.md).

## Effort and output length

**Reasoning effort follows the level:** low for levels 1–2, medium for 3, high for 4–5 (`routing.effort_by_floor`), set
once per session so the prompt cache holds. A client's own effort always wins.

**Output isn't capped by a guess.** A request without `max_tokens` may write as much as the model can (128,000 tokens
for current Claude and GPT models), less what wouldn't fit in the window, under the per-request cost limit. Only a
model whose maximum isn't known gets `default_max_tokens` (16,000). A client's own `max_tokens` is kept, lowered only to
the model's maximum. Replies say what they got: `X-MeritOrder-Max-Tokens`, `X-MeritOrder-Max-Tokens-Source`.

## Context windows

<a id="7-context-windows-long-conversations"></a>

A **context window** is the most a conversation plus its reply can hold. Windows come from the live price data:

| Window | Models |
|---|---|
| ~1 million tokens | Claude, Gemini, DeepSeek, GLM, Kimi, MiniMax, MiMo, Muse Spark, Mistral Large 4, Qwen3.8 Flash, Nemotron 3.5 Super |
| 922,000 | GPT-6 and GPT-6.1 (Astra, Sol, Terra, Luna) |
| 524,288 | Llama 4 Maverick |
| 500,000 | Grok 4.7 |
| 262,144 | Qwen3 Coder (all three), Devstral 2, Mistral Small 4, Ministral 14B, Gemma 4 31B, Nemotron 3 Ultra |
| 131,072 | gpt-oss-120b, gpt-oss-20b |

The tool decides when to compact. Merit Order decides where the conversation can still go:

- **Models without room drop out.** For `auto`, a model isn't a candidate when the conversation plus the reply the
  client asked for (Claude Code asks for 32,000) fills its window past 95%. The cheapest model with room at the same
  level wins. The routing reason names what was ruled out, for example `ruled out gpt-oss-120b (131,072): window too
  small for about 300,000 tokens plus a 32,000-token reply`.
- **A session that outgrows its model moves,** even mid-task, to a model with room at the same level, paying one
  rebuild.
- **Too long for every model:** it goes to the largest window anyway, and the provider decides. A provider's "too long"
  sends an `auto` request to a bigger window. A named model can't move: the error is worded the way Anthropic's API
  words it ("prompt is too long: …"), whichever provider refused, so Claude Code compacts.

**How a conversation is measured.** Merit Order estimates tokens from what the text is made of (prose ~4 characters a
token, code ~3, hashes ~2, Chinese, Japanese or Korean ~1), counts images and PDFs the way each provider does, then
corrects the estimate per model from the real counts in its replies. The Models page shows each model's ratio.

<a id="11-setting-up-claude-code-and-pi"></a>

**What tools are told.** `/v1/models` reports each model's window, and for `auto` the largest window among the models
`auto` can pick for your team (1,048,576 tokens today). That's safe: a long conversation narrows the choice to the
million-token models instead of failing. `meritorder setup` passes it on to
[Claude Code, Codex and pi](guides/connect-your-tools.md).

## When something fails

Nothing reaches the client until the chosen route has started answering, so a failure moves the request on.

- **Busy, rate-limited or down:** the next route in the ranking. For a named model or a session mid-task, that's
  another provider of the same model; for a new `auto` task, the next cheapest qualifying route. An alert says where
  the traffic went.
- **A refusal:** for `auto`, the next qualifying model (team `refusal_fallback: false` turns this off).
- **A prepaid balance too low:** the same route again, asking for what it can pay for.
- **Budgets and limits** stop a request before it's sent, with a message saying which.

**Work that can wait** goes through the providers' batch APIs at about half price, or runs in your running GPUs' spare
capacity for almost nothing. Batch work never starts a GPU, and moves to a provider's batch API if it hasn't run in 12
hours ([Request flow](reference/request-flow.md)).

## Your GPUs: baseload and peakers

<a id="9-your-own-gpus-when-they-start-and-stop"></a>

Power grids run the cheapest generators all the time (baseload) and switch on expensive ones (peakers) for peaks.
Merit Order does the same: your GPUs, running an open model, are the baseload when there's enough steady work, and
the APIs are the peakers that are always there.

![Over one day, your GPU serves the steady part of the load up to its capacity from when it starts to when it drains; the APIs serve the peaks above it and everything while it is off](img/concepts-baseload-peakers.svg)

**A GPU starts when sustained demand pays for it.** Every minute the controller asks: what would the traffic this model
could serve cost at API prices? Traffic it could serve means requests at levels its score covers. One replica starts
when that spend per hour exceeds the replica's hourly price plus 20%, **for 10 minutes straight**. Replicas are sized
to run at 70% load. The shipped `gpu-qwen-coder` deployment (Qwen3 Coder Next on four H100s, fallback price $16 an
hour) starts once its work would cost more than $19.20 an hour at API prices.

**While it runs, it's the first choice.** A GPU you're already paying for costs almost nothing per token while it has
room, so the router prices it at 2% of the API price up to 60% load (`routing.shadow_floor`, `routing.shadow_knee`),
rising to the full API price at 100%, where new work spills to the APIs. Requests that went to the GPU only because it
had room don't count as demand, so idle capacity can't keep itself alive.

![Shadow price vs replica utilization](img/shadow-price.svg)

**It stops when demand no longer pays.** Below break-even for 10 minutes, after at least 30 minutes of serving
(`hold_minutes`), it **drains**: no new sessions, existing ones finish, and after 15 minutes (`drain_minutes`) the GPUs
are released. Starting takes 10–20 minutes for a big model while traffic stays on the APIs, so the delays and margins
avoid paying for start-ups that don't last. A start that fails or isn't ready within 45 minutes is shut down, and the
next try waits 30 minutes.

**Whether a GPU can ever pay** shows on Models → GPU break-even: for each open-weight model and level, the traffic one
replica needs, your busiest hour, and the cheapest machine across SkyPilot's clouds, spot or on-demand. On 11 November
2026 spot prices, only level-1 work could pay: gpt-oss-20b on one L4 ($0.12 an hour) from about 72,000 tokens a minute.

**A running GPU is spend, busy or not.** The 2% shadow price is for choosing routes, not what the GPU costs. Reports
count every hour it runs, starting and idle included, so a GPU up all day for a handful of requests shows as a loss.
Admins can stop, drain or pin deployments and cap GPU spend. Details: [GPUs](guides/gpus.md).

## Requests that name a model

A request for `claude-opus` gets Claude Opus, never another model. Merit Order still picks the route: the cheapest of
Anthropic, Bedrock, Vertex AI, Foundry and OpenRouter for the rest of the session, with the same stickiness, speed
tie-breaks and failover. If none of its routes can run, the request fails with each route's reason, unless the team
allows substituting a model at least as good (`substitute_unavailable`). A named model is never skipped for its
window. Claude Code sends Claude model names unless it's set to `auto`, which `meritorder setup claude-code` does.

## Where things are set

| What | Console | Config |
|---|---|---|
| Quality source, scale, reference, refresh | Config → Routing → Quality scores | `quality:` |
| A model's score override, its benchmark name | Config → Models | `quality_override`, `benchmark_name` |
| The name that means "choose for me" | Config → Routing → Automatic routing | `routing.auto_model` |
| How much cheaper a move must be | Config → Routing → Automatic routing | `routing.switch_margin_pct`, `switch_margin_usd` |
| Expected turns and tokens per turn | Config → Routing → Automatic routing | `routing.min_expected_turns`, `max_expected_turns`, `est_new_tokens_per_turn`, `est_output_tokens` |
| How long a backend's cache counts as warm | Config → Backends | `backends.*.cache_ttl_seconds` |
| Cost or speed; how often a new session checks another route's speed | Config → Routing → Cost or speed; Config → Teams | `routing.priority`, `priority_premium_pct`, `speed_check_every`; team `priority` |
| Which provider goes first at the same price | Config → Routing → Cost or speed; Config → Teams | `routing.backend_order`; team `backend_order` |
| Settings for every team | Config → Teams | `team_defaults`, `team_rules` |
| Refusal fallback; substituting a named model | Config → Teams | team `refusal_fallback`, `substitute_unavailable` |
| Threshold, cost per success or expected cost; lowest chance | Config → Routing; Config → Teams | `routing.model_choice`, `min_success_chance`; team `model_choice` |
| A failure's cost to a person; fitted layer; escalations | Config → Routing → Expected total cost; Controls | `routing.human_cost_usd`, `success.mode`, `cascade`; team `human_cost_usd` |
| Models and providers a team may use | Config → Teams | `allowed_models`, `allowed_backends` |
| Budgets, per-request cost limit | Controls; Config → Teams | `safeguards`, team budgets |
| Context windows, output limits | Models page (live data) | `context_window`, `max_output_tokens` |
| Savings baseline; output limit for unknown models | Config → Routing → Savings baseline | `baseline_model`, `default_max_tokens` |
| GPU deployments | Config → Backends; GPUs page | `backends.*.serve` |
| How requests get a level | Config → Routing → How requests get a level | `routing.levels` |

## Glossary

| Term | Meaning |
|---|---|
| **Harness** | The client driving the model: Claude Code, Codex CLI, pi, Cursor, an SDK app |
| **Session** | One conversation or agent run; the unit of stickiness and caching |
| **Task** | A person's prompt and every request an agent sends for it; it keeps one level |
| **Backend** | A configured place models run: `anthropic`, `bedrock`, `openrouter`, or your GPUs (`gpu-qwen-coder`) |
| **Route** | One model on one backend, with its price; a model can have several |
| **Level** | What an `auto` request needs, per kind of work, 1 to 5 (`coding:3`). Also called the quality floor (`X-Route-Floor`) |
| **Score** | A model's quality for a kind of work, 1 to 5, from published benchmarks or `meritorder eval` |
| **Anchor** | The chance of success that scores 5: 69.9% for coding, 76.9% for general work |
| **Rebuild cost** | The cost to process a session's context again on a backend whose cache is cold |
| **Headroom** | Spare capacity on a running GPU replica before it misses its latency target |
| **Shadow price** | The router's price for self-hosted tokens: about 2% of the API price while there's room, rising to the full price when full |
| **Baseline cost** | What a request would have cost on the baseline model (`baseline_model`) at its API price |
| **Ledger** | One row per request: who, model, backend, tokens, cost, baseline cost and savings by cause; never content |
