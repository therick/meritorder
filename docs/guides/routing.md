# Routing

Send `model: "auto"` and Merit Order picks the model and the backend for each task: the one with the lowest expected
cost to finish it, among the models good enough for the work. A session then stays where its prompt cache is warm,
unless moving saves more than rebuilding the cache costs.

![A request on auto gets a level from its wording; the models good enough for that level and with room become candidates; every route is priced as the expected cost to finish the task, with cache warmth and GPU load as inputs; the cheapest wins unless staying is within the switch margin](../img/routing-pipeline.svg)

Every rule as a diagram, and every threshold in one table: [How it decides](../reference/how-it-decides.md).

## Try it

```bash
curl -i $GW/v1/chat/completions -H "authorization: Bearer $KEY" -H "content-type: application/json" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "write unit tests for the date parser"}]}'
```

The reply comes from the model the router chose. The headers say what it did (an example):

```http
x-meritorder-model: deepseek-v4.1-flash
x-meritorder-backend: openrouter
x-meritorder-floor: coding:2
x-meritorder-cost-usd: 0.000412
```

Reports → Requests shows each request's full routing reason (the ledger's `route_reason`).

## How a model is chosen

### Three ways to choose

`routing.model_choice` (or a team's `model_choice`) sets what `auto` minimizes:

| Choice | Minimizes | A failure counts as |
|---|---|---|
| `threshold` | The cost of this request and the rest of its session, among models whose score meets the level | nothing: every model at the level is good enough |
| `cost_per_success` | [The expected cost per solved task](#cost-per-solved-task-opt-in) | its tokens, then the work redone on the threshold's pick |
| `expected_cost` (default) | [The expected total cost to finish the task](#expected-total-cost-to-finish-the-task) | the person's time at stake, then the next attempt |

All three keep the same floors, team policy, budgets and `X-Route-Floor`, and price a try with
[the cost function](#the-cost-function), cache rebuild included.

### The quality floor

The classifier gives each `auto` request a task type and a level from 1 to 5, its floor, from the wording of the last
two messages from the person, the tools sent, and the client's `X-Route-Floor` or `X-Route-Hint`. The rules are
`routing.levels`, shown under Reports → Levels and edited under Config → Routing → How requests get a level.

| Rule | Setting (default) | Floor |
|---|---|---|
| Plain text | `general` (2) | `general:2` |
| …and the whole request under `short_tokens` (400), no tools | `short` (1) | `general:1` |
| …with analysis wording | `analysis` (3), `analysis_words` | `general:3` |
| Any tools, or code-like text | `coding` (3), `coding_words` | `coding:3` |
| …and simple wording only: tests, renames, typos, lint, docstrings, "explain", version bumps | `simple` (2), `simple_words` | `coding:2` |
| …and hard wording: concurrency, security, migrations, performance, multi-file changes, unexplained symptoms ("under load", flaky) | `hard_raise` (1) per distinct pattern, up to `hard_signals` (2); `hard_words` | +1 or +2, at most 5 |
| …and the hardest wording: architecture, "design a", system design, proofs, codebase-wide refactors | `hardest` (5), `hardest_words` | `coding:5` |
| …and the newest prompt says the last answer was wrong | `correction_raise` (1) | +1, at most 5 |
| …with at least `agent_tools` (5) tools, only with `agent_by_tools: true` | `agent` (4) | `coding:4`, simple wording ignored |
| `X-Route-Hint: cheap` / `smart` | | −1 / +1, within 1–5 |
| `X-Route-Floor: coding:4` | | that floor, as is |
| Claude Code side request / compaction summary | `request_class_levels` (`auxiliary` 1, `compaction` 3) | capped |

What that gives a Claude Code or Codex session, which sends dozens of tools on every request:

| Prompt | Level | Reason |
|---|---|---|
| "write unit tests for the date parser" | `coding:2` | `coding: 32 tools; simple task wording (write (unit )?tests): level 2` |
| "add a --dry-run flag to the deploy command" | `coding:3` | `coding: 32 tools` |
| "fix the race condition in the job scheduler" | `coding:4` | `coding: 32 tools; hard wording (race condition): +1` |
| "the importer deadlocks under load, fix it" | `coding:5` | `coding: 32 tools; hard wording (deadlock, under load): +2` |
| "design a plugin system for the importers" | `coding:5` | `hardest wording (design (a\|the)): level 5` |
| "that's wrong, the tests still fail", after "write unit tests…" | `coding:3` | `…: level 2; the new prompt corrects the last answer (wrong): +1` |

**Tools say the work is coding; the wording sets the level** (decision 61). A coding agent sends the same tools for a
typo and for a redesign. `agent_by_tools: true` brings back the old tool-count rule for a team that wants it.

**The level holds for the task.** Levels are set only at a task boundary: a new session, a new human prompt, or a
compacted history. Mid-task turns keep the task's model and level, so the cache stays warm. A task that turns out
harder is raised at the next boundary: by a correction, harder wording, the [learned router](#the-learned-router) or the
[outcome report](#the-outcome-report).

**Length never raises the floor.** It only rules out models whose window is too small ([context windows](#context-windows)),
and lowers a request under 400 tokens to level 1 (decision 38).

<details><summary>How the wording is read</summary>

- Word lists are Python regular expressions, matched ignoring case, on the first 20,000 characters of the last two
  messages from the person. Where lists overlap, the hardest wins; each distinct hard sign counts.
- Skipped: user messages made only of tool results, and what the harness adds (Claude Code's `<system-reminder>`
  blocks and local command output, Codex's `<environment_context>` and AGENTS.md; `translate.HARNESS_TEXT`).
- Words for size ("quick fix", "one-liner") aren't on the simple list: hard work described that way failed at level 2.
- Corrections use the coding outcomes' list (`outcomes.CORRECTIONS`), on the newest message only.
- An empty list, `hard_raise: 0` or `correction_raise: 0` turns a rule off. A level outside 1–5, a bad or empty-matching
  pattern, or a misspelt key is refused on load or save. `X-Route-Floor` other than `coding:<1-5>` or
  `general:<1-5>` is a 400 naming the header.

</details>

### Every request says why

The routing reason names the floor and the rules that set it, with the listed word that matched, never the text around
it:

```text
classified coding:4 (coding: 32 tools; hard wording (race condition): +1)
mid-task: keeping session model gpt-terra at coding:4 (coding: 32 tools; hard wording …)
…; exploring: one level down from coding:3 (2.0% of task starts)
```

The ledger keeps it (`route_reason`); the console shows it under Reports → Requests and on the Dispatch feed.

### Named tiers

A caller can ask for a tier instead of a model: `frontier`, `standard`, `cheap`, `embed`, `ocr`, `transcription`, `speech`, `image` and `rerank` by default (decision 72).
Setting `tiers` replaces the whole list, so keep the ones you use. A
chat tier is `auto` at a fixed level. The gateway owns the mapping: change `tiers` and every caller follows.

```yaml
tiers:
  frontier: {level: 5}
  standard: {level: 3}
  cheap: {level: 1}
  embed: {kind: embedding}            # or {kind: embedding, model: text-embedding-3-small}
  review: {level: 4, task: coding}    # your own
  pinned: {model: claude-sonnet}      # a fixed model
```

A model named like a tier wins. `X-Route-Floor` overrides a tier's level. The ledger records the tier's name as the
requested model. **An embedding tier stays on the model it first resolved to** (`tier_pins`), since vectors from two
models can't be compared: if its model can't serve, requests fail and an alert names it. Set `tiers.<name>.model` to
move it. `GET /v1/routes` lists each tier's candidates with provider, price, data facts and extra charges
(`hosted_tool_per_1k`, `option_multipliers`).

### Where quality scores come from

Each model has a score from 1 to 5 per task type: 5 × its chance of solving a FrontierSWE task ÷ `quality.anchor`.

| Setting | Default | What it does |
|---|---|---|
| `quality.source` | `epoch` | Epoch AI's data; or `artificial_analysis` (free key in `ARTIFICIAL_ANALYSIS_API_KEY`); or `config` (scores written in the configuration) |
| `quality.refresh_hours` | 24 | How often the worker refreshes |
| `quality.scale` | `absolute` | What a 5 is: `absolute` (the anchor), `best` (the best model's chance) or `range` |
| `quality.anchor` | 0.6994 coding, 0.7685 general | The chance a 5 stands for: what Claude Fable 5.2 solved on November 12, 2026 |
| `quality.measured_best_rate` | unset | The best measured pass rate, for scores applied from [evals](evals.md) |
| `models.<name>.quality_override` | | Always wins |

A model the source doesn't cover isn't picked by `auto` unless it has a `quality_override`. **A fixed bar, not the best
model** (decision 58): with `absolute`, a new frontier model changes nobody's score but its own, so work doesn't drift
to dearer models with each release. With Artificial Analysis the anchor is a share of the index.

### When a session moves

A session moves only at a task boundary, and only if the move pays for its cache rebuild. Moving is free when the cache
is already gone: the session sat idle past its cache lifetime, a GPU replica evicted it
([caching](caching-and-sessions.md#gpu-replicas-which-one-holds-the-cache)), or the harness compacted history. Forced
moves happen mid-task: the conversation outgrew the window, an image or structured-output request the model can't
handle, or the model has nowhere to run.

**Free upgrades.** A strong open model running with headroom costs about nothing, so a task needing a medium model may
get it. It's sent at low vLLM priority (10; batch work 20), so traffic that needs the model goes first. The controller
leaves it out of the demand it sizes GPUs by ([GPUs](gpus.md)), and it happens only at task boundaries.

## Cost

### The cost function

For each candidate route `b`, over the session's expected remaining turns:

```text
cost(b) = rebuild(b) + expected_remaining_turns × per_turn(b)
```

| Route | `per_turn(b)` | `rebuild(b)` when cold |
|---|---|---|
| API | cached × cache-read + new × write + output × output price | prefix × (write − cache-read) |
| Self-hosted, headroom | 2% of the route's API-equivalent price ([shadow price](#shadow-price)) | the same, at the shadow price |
| Self-hosted, filling up | rises toward the API-equivalent price | × (1 − share still cached) |
| Self-hosted, full | skipped while another route has room; else waits in vLLM (`max_waiting` per replica) | |

`rebuild` is 0 where this model already holds a warm cache for the session. Another model on the same backend is cold.

- **Each turn** adds what the conversation grew since the last turn (at least 200 tokens; `est_new_tokens_per_turn`
  for a new session) and a reply of `est_output_tokens`. Remaining turns are the turns so far, within
  `min_expected_turns` and `max_expected_turns`.
- **Write price** is the cache-write price only where caching is explicit: Anthropic-format backends and Claude through
  OpenRouter. Elsewhere new tokens cost the input price. A backend with `cache_ttl_seconds` 3600 or more is priced at
  `cache_write_1h` (default twice input) where an hour comes out cheaper than 5 minutes, a full rewrite included if the warm cache is a 5-minute one ([caching](caching-and-sessions.md#how-long-claude-keeps-a-cache)).
- **Cache-read price** comes from the live list. A model listed without one doesn't discount cached input. Only a
  price with no known source (a GPU's, or one in the config without `cache_read`) defaults to a tenth of input.

**Pauses** (decision 60). A turn 5 to 60 minutes after the last finds a 5-minute cache gone but an hour's still there.
So each later turn on a route whose cache lasts under an hour also carries:

```text
pause share × cached tokens × (write price − cache-read price)

organization = (paused + 100 × 0.10) ÷ (turns + 100)
team         = (team's paused + 100 × organization) ÷ (team's turns + 100)
```

Gateways count later turns and paused ones by team, halving every 7 days (`session_pauses`). GPUs and batch requests
get none. A new session gets 5 minutes everywhere, so it carries the same share on a direct backend as on OpenRouter,
where the credit fee ([decision 118](../decisions/118-count-the-fee-for-buying-credits.md)) then makes it dearer.

To see it: Reports → Learned router → *Pauses between turns*, or `meritorder router report`, give the share routing uses,
the measured one and the counts behind it. Admins see the organization and every team; a team lead sees their own.
`meritorder_session_pause_share{team}` has the share routing uses.

**Stickiness.** A session moves only when the cheapest route beats staying by more than `switch_margin_pct` of
staying's cost plus `switch_margin_usd`. Otherwise: `staying on <backend> (move would not pay for cache rebuild)`.

Example, Claude Sonnet 5.6 ($2 input, $0.10 cache read, $4 1-hour write per million): a 120k-token session costs about
$0.012 a turn to stay. Moving to another Claude backend costs 118k × ($2.50 − $0.10) ≈ $0.28 with a 5-minute
cache, or ≈ $0.46 with an hour's, which the router picks for longer sessions; to OpenRouter, with its credit fee, about $0.30. The move must save more than that plus the margin.

| Setting | Default | What it does |
|---|---|---|
| `routing.switch_margin_pct`, `switch_margin_usd` | 10, 0.01 | What a move must save over staying |
| `routing.est_new_tokens_per_turn` | 2000 | New tokens per turn for a new session |
| `routing.est_output_tokens` | 600 | Reply length assumed per turn |
| `routing.min_expected_turns`, `max_expected_turns` | 3, 30 | Bounds on remaining turns |
| `backends.<name>.cache_ttl_seconds` | 300 | How long a cache stays warm when nothing says otherwise |

### Shadow price

Self-hosted tokens aren't free: capacity is finite. A self-hosted route is priced at its API-equivalent `price`
(written on the route; a route without one is never picked by `auto`) times:

```text
multiplier(load) = floor                                                 up to the knee
                 = floor + (1 − floor) × ((load − knee) ÷ (1 − knee))²    from the knee to just under 100%
                 = full: takes nothing new while another route has room    at 100%
```

with `routing.shadow_floor` 0.02 and `routing.shadow_knee` 0.6. Example, at 80% load: 0.02 + 0.98 × (0.2 ÷ 0.4)² =
0.265, so a token costs 27% of the API price. Load is the larger of vLLM's KV-cache use (at least 85%, plus 1.5 points
per waiting request, while requests queue) and, with `max_concurrency` set, in-flight requests from every gateway ÷
(`max_concurrency` × replicas).

![Shadow price vs replica load: 2% up to 60%, then rising with the square to the full API price at 100%](../img/shadow-price.svg)

### Which replica of a GPU deployment

When replicas can be addressed one by one (`static_urls`, SkyPilot clusters, Kubernetes pods), each is priced as a
route and the request goes to the cheapest:

```text
cost(replica) = rebuild(share of the prefix it no longer holds) + expected_remaining_turns × per_turn(at its own load)
```

- **The session's replica usually wins**: nothing to rebuild, and below 60% load every replica costs the same. A new
  session goes to the least loaded.
- **A busy warm replica can lose to an idle cold one**, with the usual margin. At $1 input, $0.10 cache read and 5
  turns, a 200k-token session on a replica at 90% load moves; a 10k-token one stays.
- **Skipped**: replicas not `READY`, full while another has room, or unreachable (for 60 s, using the deployment's
  endpoint instead). All full: queue on the one with the fewest waiting. Draining: only replicas warm for the session.
- **Load** is live with `max_concurrency` (in-flight counts shared every 2 s), else the controller's last vLLM sample.

The reason says what happened: `replica 3 (cold, 5% load) over replica 2 (100% warm (KV events), 91% load)`. With
`serve.replica_affinity: false` (the default behind llm-d) the load balancer picks, and the router counts 1/N as warm.

### Cost per solved task (opt-in)

With `model_choice: cost_per_success`, routes are ranked by what a solved task is expected to cost:

```text
expected(b) = cost(b) + (1 − chance) × redo
redo        = cost(t) ÷ chance(t)
```

`chance` is the model's chance at the request's level; `t` is the threshold's pick, where failed work is redone.
Example, coding:3, 30,000 tokens: Claude Haiku 5.5 meets the floor at $0.0064 a try and 70%, so $0.0091 per success.
DeepSeek V4.1 Flash scores 2.4, below the floor, but costs $0.0019 at 62%: $0.0019 + 0.38 × $0.0091 = $0.0054. It wins.

- **Chances** come from each model's score: a model exactly at a level solves it as often as a 5 solves the reference
  ([the formula and a table](../reference/how-it-decides.md#threshold-or-cost-per-success)). Without one, the
  threshold judges the model.
- **`min_success_chance`** (0.6) keeps out models that usually fail. If nothing reaches it, or the client sent
  `X-Route-Floor`, the threshold decides.
- **Levels don't change.** Reports → Levels lists the models below each level that are in reach, with their chance.

### Expected total cost to finish the task

The default (decisions 62 and 67). A cheap answer that has to be redone saves nothing, and a redo costs a person's
time:

```text
E(m)         = try(m) + (1 − P(m)) × (H × stakes + next attempt)
stakes       = (1/3)^(5 − level) × min(1, prompt tokens / 8,000); level 5 after a correction
next attempt = min over e of E(e | m failed), from a cold cache, while escalations are planned; else 0
```

| Part | What it is |
|---|---|
| `try(m)` | [The cost function](#the-cost-function) for the rest of the session |
| `H` | What a failed level-5 attempt costs a person: `routing.human_cost_usd` ($1, a minute at $60 an hour). 0 counts only tokens |
| `stakes` | A third of H less for each level below 5, less under 8,000 tokens, all of it after a correction |
| `P(m)` | The [success predictor](#the-success-predictor) |
| next attempt | The same model again or a stronger one. A failed task is harder for the next try too (`SPREAD`, 1 log-odds). Planned only up to `cascade.max_escalations` |

Example, coding:3, 30,000 tokens, H = $1: a ninth of H ($0.11) is at stake. Claude Haiku comes to about $0.040 to
finish, DeepSeek V4.1 Flash about $0.044 at 62%, so Haiku wins:

```text
classified coding:3 (coding: 1 tool); expected total cost: claude-haiku ~$0.040 to finish: try $0.0064, chance 70% (benchmark), difficulty 3.0 (level 3), a failure costs $0.11 of a person's time (of $1.00: 1/9 at level 3); deepseek-v4.1-flash ~$0.044, chance 62% (benchmark)
```

A one-line question puts 1/400 of 1/81 of H at stake, so it goes where the threshold would send it. The priority's
premium and the stickiness margin apply to the money in E, not the person's time.

#### The success predictor

`P(m)`, the chance m's answer needs no redo, is built in layers:

1. **The benchmark prior**: the model's chance at the task's difficulty (`config.apply_chances`), read between levels.
2. **The difficulty**: the routed level, or in learned-router route mode its difficulty and spread.
3. **The fitted layer**, `routing.success.mode`: a logistic model trained with the learned router on its rows:

   ```text
   logit P = prior logit + a + (b − 1) × prior logit + ability(model) + team + repository + project + opening prompt
   ```

   `a` and `b` calibrate the prior to your outcomes; `ability` is each model's record on your work. Repository and
   project are kept as keyed 8-hex hashes; opening-prompt features are hashed into 16,384 buckets. It routes only if it
   beats the prior on the newest fifth by more than twice the standard error (paired Brier score). It goes stale with a
   new feature key, changed level rules, or after `routing.learned.max_age_days`; then the prior decides.

The prior's FrontierSWE chances are more pessimistic than most traffic; the stakes keep that from buying strong models
for easy work.

#### Escalation inside a task

Off by default (`routing.cascade.max_escalations: 0`, up to 2): on the simulator it finished 0.1 points more at the
same total, for a third more model spend. Turned on, a task moves up when continuing costs more than escalating:
mid-task after `failures_now` (3) failures in a row, or at a human message that carries the task on
([the flow](../reference/how-it-decides.md#expected-total-cost)). The evidence moves the model's chance:

| Evidence (`outcomes.py`) | Log-odds |
|---|---|
| Tests failing after the last edit | −0.6 |
| Build or type check broken after it, no test passed | −0.4 |
| Each failed run in a row after the first (at most 5) | −0.3 |
| A fix loop: three edits to one file, each after a failed run | −0.8 |
| Each error tool result in a row after the first (at most 5) | −0.15 |
| A correction in the next prompt | −1.4 |
| Each file touched beyond 5 (at most 8); each core file edited beyond 5 | −0.08; −0.05 |
| Tests passing after the last edit | +0.5 |

- Never down inside a task, never for a named model (decision 23), never past the team's models, never once a budget
  is 90% spent, never into a refusal by `max_request_usd`.
- Requests of an escalated task are tagged `escalation` and `escalated_from`. The escalation's first request takes the
  failed attempt's baseline off its routing savings, once (Redis counters `task:`, `task-base:`).
- With the learned router on, the task's `route_features` row records both models' chances, costs, `human_cost`,
  `stakes` and difficulty. Reports → Learned router → *Expected total cost* compares predicted and seen success.

#### Is it the right default?

On the [routing simulator](#how-we-measure-routing): 2,000 tasks, seed 1, $15 per failed attempt
([scorecard](../routing-eval/scorecard.md)):

| Strategy | Success | Model spend per finished task | Total, counting failed attempts |
|---|---|---|---|
| Always Claude Opus | 97.7% | $1.56 | $4.08 |
| Always Claude Sonnet | 97.4% | $0.80 | $3.46 |
| `auto`, threshold | 97.5% | $1.05 | $3.68 |
| `auto`, cost per success | 96.8% | $0.40 | $3.47 |
| **`auto`, expected total cost (default)** | 97.7% | $0.41 | $3.08 |
| Oracle (lower bound) | 98.7% | $0.16 | $2.04 |

The default spends 61% less per finished task than the threshold and no more on any task class. H = $1 is far below the
simulator's $15 on purpose: the prior is pessimistic. CI fails a change that makes any class spend more than 10% over
the threshold. Every class and sensitivity run: [scorecard](../routing-eval/scorecard.md).

> [!TIP]
> Keep the default. Turn the learned router and `routing.success.mode` to `shadow`, then `route` once Reports → Learned
> router shows the fitted layer beat the prior. Try the cascade on one team (`cascade.max_escalations: 1`).

| Setting | Default | What it does |
|---|---|---|
| `routing.model_choice` | `expected_cost` | Or `threshold`, `cost_per_success`; per team `model_choice` |
| `routing.min_success_chance` | 0.6 | Lowest chance at the level; per team too |
| `routing.human_cost_usd` | 1.0 | H; per team `human_cost_usd` |
| `routing.success.mode` | `off` | The fitted layer: `shadow` records, `route` uses it once it beat the prior |
| `routing.cascade.max_escalations` | 0 | Escalations per task (at most 2) |
| `routing.cascade.failures_now` | 3 | Failures in a row before escalating mid-task |

## Learning from your traffic

### The learned router

The level rules are word lists. The learned router (decision 44) learns from your own traffic which requests are harder
or easier than the rules say:

```text
difficulty    = the rules' level + the weights of the request's features
learned level = difficulty rounded, 1 to 5
```

| `routing.learned.mode` | What happens |
|---|---|
| `off` (default) | Nothing is recorded or predicted |
| `shadow` | Features and outcomes are recorded; a level is predicted next to the rules'; nothing changes |
| `route` | The learned level is used when at least `min_confidence` (0.8) sure |

It's an item response model: work of difficulty `d` on a model scoring `q` shows a failure signal with probability
`sigmoid(slope × (d − q) + intercept)`. The scores say how good each model is; traffic says how hard each request is.
Corrections average to zero per task type (the rules stay right on average), and client tags only change how often a
failure is noticed. It applies only where the rules give a level; `X-Route-Floor` is never second-guessed, and Claude
Code's caps still apply. Named-model requests are recorded for training, never rerouted; batch requests never recorded.

#### What it learns from

The ledger keeps no prompt text, and neither does this. Each task start gets a `route_features` row: **words** (words
and pairs from the first and last 2,000 characters the rules read, hashed with a key into 65,536 buckets), **tags**
(which rules fired, tool-count and size bands, Claude Code's request class, effort, API format, client product) and the
**outcome**.

**The key** is `MERITORDER_FEATURE_KEY`, else one generated and kept in the store (`learned_router_key`). Words are
hashed with keyed BLAKE2b: whoever has rows and key can test a guessed word, not read a request. Set the variable to
keep the key out of the database. Changing it, or upgrading past feature version 4 (decision 61), makes stored rows and
models stale: train again.

| Signal | Seen when | Weight |
|---|---|---|
| A raised floor | The next request sends a higher `X-Route-Floor` or a new `X-Route-Hint: smart` | 1.0 |
| Corrected | The next prompt says the answer was wrong ("that's wrong", "undo", "revert", "still failing") | 0.7 |
| Sent again | The next request repeats every message after a success | 0.6 |
| Tests failing at the end | The last test run after the last edit failed | 0.5 |
| Stopped | The client disconnected mid-stream (Esc in Claude Code) | 0.4 |
| Build broken at the end | The last build failed and no test passed after it | 0.4 |
| Asked again elsewhere | The same person's new named session within 15 minutes shares half the hashed words | 0.3 |
| A fix loop | Three edits to one file, each after a failed run | 0.3 |
| A refusal | A model refused and `auto` moved on | 0.2 |
| Judged (opt-in) | A judge's verdict, either way | from agreement with the above |
| Tests passing at the end | The last run after the last edit passed | cancels a broken build and a fix loop |

Most answers get no signal, and no signal isn't a success: that's why the model is checked against the rules and
shadowed before it routes.

#### Judged labels

Off by default, per team (`teams.<name>.judged_labels`, Config → Routing → Judged labels; decision 52). A small sample
of task starts is replayed on a stronger model, and a judge from another family reads both answers (as A and B, in
random order) and says whether each was good enough.

> [!WARNING]
> Sampled prompts and answers are sent to two more models: the stronger one and the judge. Turn it on only where that's
> acceptable. The request's data-policy headers go with them; a sample with no allowed route is `skipped`.

| Setting | Default | What it does |
|---|---|---|
| `enabled` | false | |
| `sample_rate` | 0.01 | Share of eligible task starts |
| `stronger`, `stronger_level` | `auto`, 5 | A model, or what `auto` picks at that level |
| `judges` | `claude-opus`, `gpt-sol`, `gemini-carbon` | The first from another family than both answers |
| `max_usd_month` | none: required | Monthly cap; `enabled` is refused without it |
| `window_seconds` | 60 | A replay not started this soon is dropped |
| `skip_classes` | `auxiliary`, `compaction` | Claude Code classes never sampled |
| `min_level` | 2 | Lower levels aren't sampled |

The prompt is held in memory only (at most 16 samples per gateway, 2 at a time); only the verdict is written (the
`judged` column). Replays and judging run as the internal client `judged-labels:<team>`, tagged `judged_label`, against
budgets and the cap, never as savings; the worker alerts at 80% and 100%. In training a verdict weighs
`(n × max(J, 0) + 10 × 0.3) ÷ (n + 10)`, J being how well verdicts agree with outcome signals. *Turn on…* (or
`POST /v1/admin/judged-labels/estimate`) estimates the monthly cost from the last 14 days; real costs have run up to
three times that.

#### Training

`meritorder router train` (needs Postgres), the worker every `retrain_hours`, or Reports → Learned router → *Train
now*. Never in a gateway.

1. Read the last `train_days` of rows, at most the newest `train_requests`, each caller's share limited first.
2. Need 200 requests with an outcome and at least one signal.
3. Fit six times on halves of the oldest four fifths, and the rules alone.
4. **Use it only if it beats the rules on the newest fifth by more than twice the standard error.**
5. Save it in `router_models`; gateways load the active version on the next reload. `meritorder router use
   <version|none>` or *Use this one* goes back.

**One caller's share** (decision 101): no user over `max_user_share` and no team over `max_team_share` of a run, among
all requests and among those with a failure label, before the cut and again in the held-out fifth. Never under twice
an equal share, so one or two callers aren't limited. 1 turns it off. A run of 20,000 long requests takes about 7
minutes on a laptop.

#### Confidence and fallbacks

The prediction is the six fits' mean; its confidence comes from how far they spread.

| When | What decides | The reason says |
|---|---|---|
| No model trained | The rules | `learned router: no model trained yet, so the rules decide` |
| Stale (age, rules or key changed) | The rules | `learned router v4 is stale (trained 41 days ago, …)` |
| Under `min_confidence` | The rules | `learned router v4: coding:4, 62% sure (wording +0.6), under the 80% it needs` |
| It fails | The rules | `learned router v4 failed (ValueError), so the rules decide` |
| It agrees | Either | `learned router v4 agrees (coding:3, 91% sure)` |
| Shadow, disagrees | The rules | what the learned level would have picked and cost |
| Route, sure | Learned | what the rules' level would have picked and cost |

**The shadow report** (Reports → Learned router, `GET /v1/reports/router?days=7`, `meritorder router report`) shows
outcomes (`agrees`, `shadow`, `used`, `unsure`, `stale`, `missing`, `failed`, `named`), disagreements with each side's
cost and failure signals, judged samples, model versions, and how often sessions [pause](#the-cost-function).

| Setting (`routing.learned.`) | Default | What it does |
|---|---|---|
| `mode` | `off` | `off`, `shadow` or `route` |
| `min_confidence` | 0.8 | How sure it must be to route |
| `max_age_days` | 30 | Stale after (0: never) |
| `retrain_hours` | unset | Worker trains this often |
| `train_days`, `train_requests` | 30, 20000 | Training window |
| `max_user_share`, `max_team_share` | 0.05, 0.5 | One caller's share of a run |
| `keep_days`, `keep_models` | 90, 20 | Retention of rows and models |

### Your own traffic as the benchmark

Published scores describe someone else's tasks. Whether a level is right for *your* work, only your traffic can say
(decision 59). It needs the learned router on (shadow or route), which records a row per task start.

```mermaid
flowchart LR
    REQ["Task start"] --> X{"Team explores?"}
    X -- "about 96%" --> SERVED["At the level"]
    X -- "about 2% each" --> ARM["One level down or up"]
    SERVED & ARM --> ROW[("route_features row")]
    NEXT["Tool results,<br/>corrections, resends"] --> ROW
    ROW --> REP["Outcome report"]
    REP -- "admin applies" --> MAP["routing.level_map"]
```

#### Coding outcomes

An agent's next request carries its tool results. `outcomes.py` reads only what's new and keeps, per task: edits
(Claude Code's Edit/Write, Codex's `apply_patch`, pi's `edit`), test runs and builds with pass or fail (from the
runner's summary, or [rtk's](connect-your-tools.md#shorter-command-output-with-rtk), else the exit code, else
`is_error`), fix loops, turns, tokens, corrections and the kinds of files touched. No command, path or output is
stored: only counts and kinds. About 20 µs a turn (`meritorder_outcome_seconds`).

#### Exploration

Off by default, per team (`teams.<name>.exploration`, Config → Teams → Exploration): it knowingly sends some work to a
weaker model and some to a dearer one.

| Setting | Default | What it does |
|---|---|---|
| `enabled` | false | |
| `share` | 0.04 | Share of eligible task starts explored, half down, half up |
| `canary_share` | 0.2 | A [canary](#canaries)'s share of its level's task starts |

Drawn once per task, only at a new session or a new task with no cache warm. **Never** for a named model,
`X-Route-Floor`, a capped side request, a batch, an eval run, a pinned backend or the gateway's own requests; never
outside the team's models; never up once a budget is 90% spent; never past `max_request_usd`. Recorded as `arm`,
`arm_from`, `propensity` on the row and ledger tags `explore`, `explore_from`.

#### Canaries

A model newly cheapest at a level, or newly qualifying, serves only the canary share of that level on exploring teams,
until `routing.benchmark.canary_outcomes` (30) task starts or `canary_days` (14). The worker checks every 15 minutes and
alerts: "gpt-nova is now the cheapest at coding:3 (was claude-haiku)".

#### The outcome report

Reports → Levels → *Is each level right for the work?*, or `GET /v1/reports/levels/outcomes?days=30`: per task type
and level, spend, success by arm (weighted by 1 ÷ the arm's chance), and 90% intervals. A recommendation needs
`min_outcomes` task starts on each side and a clear difference: "coding level 3: level 2 does as well in 98% (n=412
explored, 9,870 served); consider lowering".

- **Apply** (or `POST /v1/admin/levels/apply` with `task`, `level`, `to`) writes `routing.level_map`
  (`{"coding:3": 2}`), applied after Claude Code's caps, never to `X-Route-Floor`.
- **Dismiss** (or `POST /v1/admin/levels/dismiss`, `undo: true` to reverse) holds until the evidence changes.

| Setting (`routing.benchmark.`) | Default | What it does |
|---|---|---|
| `min_outcomes` | 200 | Task starts each side needs |
| `as_well` | 0.95 | "Does as well" share of the served rate |
| `canary_outcomes`, `canary_days` | 30, 14 | When a canary is done |
| `auto_apply` | false | The worker applies a recommendation the learned router agrees with |

### How we measure routing

The routing simulator runs thousands of simulated tasks through the gateway's own `Router.decide`, `outcomes.py` and
`pricing.cost`, without calling a model. Task difficulty is calibrated to Epoch's FrontierSWE and SWE-bench Verified
fits. The scorecard reports success, spend per finished task and the total counting failed attempts. CI uses it to stop
changes that make the default worse ([evals](evals.md)).

```bash
uv run python scripts/routing_sim.py run --tasks 2000 --html     # every strategy, written to docs/routing-eval/
uv run python scripts/routing_sim.py check                       # the CI regression check
uv run python scripts/routing_sim.py replay rows/task_starts.jsonl --ledger rows/ledger.jsonl --policy one-down
```

The method and its limits: [how we measure](../routing-eval/how-we-measure.md). Latest numbers:
[scorecard](../routing-eval/scorecard.md).

## Special requests

### Older model names

A request naming another version (`claude-sonnet-4-5`) matches the model's aliases (`claude-sonnet-[0-9]*`) and gets
the current version, with `x-meritorder-upgraded-from: claude-sonnet-4-5`. `routing.upgrade_versions: false` makes it a
404 naming the current one. Write version aliases with a separator and a digit (`gpt-6-astra-[0-9]*`): `gpt-6-astra*`
would also match `gpt-6-astra-mini` and answer it at the flagship's price.

Settings the current version refuses are fitted to it (`formats/thinking.py`): an old thinking budget becomes adaptive
thinking with an effort from the budget (under 4,096 `low`, 16,384 `medium`, 32,768 `high`, else `xhigh`);
`thinking: {type: disabled}` becomes `between_tools` on Sonnet 5.5, and low effort on Fable, Opus 5.5 and the 5.6 models,
which always think.

### Images, PDFs and audio in a chat

`auto` and tiers rule out models known not to read what the request carries, anywhere in it, tool results included:
"ruled out qwen3-coder (no image input)". If none at the level reads it, the best the team may use that does is taken;
mid-task, the task moves at its level. A named model gets the request anyway (decision 87). `inputs` comes from
OpenRouter's `input_modalities` and LiteLLM's `supports_vision`, `supports_pdf_input`, `supports_audio_input` and
`supports_video_input`, or is set per model. A model neither list knows isn't ruled out.

### Requests with tools

A request with `tools` rules out models known not to call them, from OpenRouter's `supported_parameters` and LiteLLM's
`supports_function_calling`, or `tools: true|false` on the model. If every model at the level is known not to, it's
sent anyway. A named model always gets it.

### Requests for structured output

A request can ask for a JSON schema (`response_format: {type: json_schema}`, `text.format`, `output_config.format`, the
old `output_format`) or plain JSON (`json_object`). Each chat model declares `structured_output`: `schema` (follows a
schema), `json` (JSON mode only), `none`, or unset (unknown, never ruled out).

- `auto` rules out models known not to give it, as long as one at the level that may give it **can run** (enabled,
  allowed, not down). The same holds for the input and tool checks.
- None at the level can run: the best that can is taken ("x gives no JSON schema: using y"). Only down ones: a 503.
  None the team may use, or a named model known not to: a 400 naming the option and the models that can.
- A schema request mid-session on a model that can't give it moves the session.
- The value is per model, the most any route's list says (decision 109). A vLLM route has no list: set
  `structured_output: schema` on the model. A refresh that can't fetch a list never lowers a value.
- On OpenRouter it's sent with `provider.require_parameters: true`, so no provider drops the schema silently; the
  gateway then adds no optional parameters of its own.

### Context windows

Each model's window comes from the price data (`context_window`, overridable).

- **Candidates need room**: prompt (in that model's tokens) plus the reply (`max_tokens`, capped at the model's
  maximum) within 95% of the window (`router.fits`). Over 85% is noted. The reason names what was ruled out:
  `ruled out gpt-oss-120b (131,072): window too small for about 300,000 tokens plus a 32,000-token reply`.
- **Nothing fits at the floor**: the largest window gets it and the provider decides. A refusal reaches the client as
  "prompt is too long: …", which makes Claude Code compact.
- **Outgrowing mid-task** re-routes at the session's floor ("session outgrew X's context window").
- **"Too long" from a provider** (400/413): `auto` tries a bigger window; otherwise "prompt is too long: …".
- **The reply fits too**: without `max_tokens`, the allowance is cut to the room left
  (`x-meritorder-max-tokens-source: context`).

`/v1/models` reports each model's window, and `auto`'s as the largest `auto` can pick for the team.

### Counting tokens

The gateway estimates a prompt's size once per request and corrects it per model by what its replies report
(`tokens.py`). The estimate counts what the text is made of (letters, digits, punctuation, whitespace, non-ASCII by
UTF-8 length), plus 4 tokens a message, 3 a tool call or result, 300 for a request with tools. Prose lands near 4
characters a token, code nearer 3, CJK near 1. Images are counted as their provider counts them, from the header's
size (Claude: width × height / 750, at most about 1,600; OpenAI: 85 + 170 per tile; Gemini: 258 per tile). A PDF is
2,000 tokens a page (560 for Gemini); audio 10 a second (32 for Gemini).

| Calibration rule | Value |
|---|---|
| A full sample | a prompt of 20,000 estimated tokens; smaller ones in proportion |
| Too small to use | under 500 tokens |
| Mostly media | over 25% media: not used |
| Outliers | outside 0.4–2.5× the estimate: ignored |
| Step limit | ±25% once a model has 3 full samples |
| Few samples | leans on the model's family (`claude-*`, `gpt-*`), or on 1 |

Anthropic's exact count and sizes stated in "too long" errors count too. Ratios are saved every minute
(`token_calibration`), shown on the Models page and as `meritorder_token_ratio{model}`.

### Batches

A batch request is routed by the same `decide` with `batch=True`: only routes with a batch API, each at its batch
price, with no rebuild, stickiness or speed ranking. Running GPU deployments with `max_concurrency` qualify at their
[shadow price](#shadow-price), so a GPU with room wins; batch work never starts one. Levels, policies, windows and the
cost limit apply. Batch requests get no `route_features` row (decision 45). How a batch runs:
[request flow](../reference/request-flow.md).

### OCR

`POST /v1/ocr` reads a document (PDF, image, Word, PowerPoint) into text on Mistral's OCR models, Azure Document
Intelligence, or a chat model that reads images and PDFs. The contract is Mistral's OCR API, so its SDK and LiteLLM's
`ocr()` work unchanged (decision 88).

```bash
curl $GW/v1/ocr -H "authorization: Bearer $KEY" -F file=@scan.pdf                                      # JSON with `text`
curl $GW/v1/ocr -H "authorization: Bearer $KEY" -H "accept: text/markdown" -F file=@scan.pdf           # the text alone
curl $GW/v1/ocr -H "authorization: Bearer $KEY" -F file=@scan.pdf -F model=azure-read -F include_words=true
meritorder ocr scan.pdf --words
```

The reply is the same for every provider: `pages` (each with `markdown` and `dimensions`), `usage_info.pages_processed`
and `text`. Every block and word has Mistral's pixel corners and a 0-to-1 `bbox`. `x-meritorder-ocr-provider` and
`x-meritorder-ocr-features` say who read it.

| Option | Feature | Mistral OCR 4 | Mistral OCR 3 | DI read | DI layout | Chat model |
|---|---|---|---|---|---|---|
| `pages` (`[0, 2]` or `"0-3,7"`) | `pages` | yes | yes | yes | yes | no |
| a document at a URL | `urls` | yes (not in Foundry) | yes | yes | yes | no |
| `include_blocks` | `blocks` | yes | no | paragraphs | with roles | no |
| `include_words` | `words` | no | no | yes | yes | no |
| `confidence_scores_granularity: page` / `block` | `confidence` | yes | no | page | page | no |
| `confidence_scores_granularity: word` | `word_confidence` | yes | no | yes | yes | no |
| `table_format` (`markdown`, `html`) | `tables` | yes | yes | no | yes | no |
| `extract_header`, `extract_footer` | `header_footer` | yes | yes | no | yes | no |
| `include_image_base64` | `images` | yes | yes | no | no | no |
| `bbox_annotation_format`, `document_annotation_format` | `annotations` | yes | yes | no | no | no |

- **Never dropped.** A feature the named model's route can't honor goes to a route that can, else a 400 names it and
  the models that can. `provider_options` (an object) adds a provider's own options and is refused if it replaces a
  standard one.
- **Providers.** Document Intelligence (`azure-read`, `azure-layout`, backend `azure-docintel`, off until
  `MERITORDER_AZURE_DOCINTEL=true`). A chat model (`gemini-ocr`, `claude-ocr`, or olmOCR on vLLM) writes markdown;
  `defaults: {prompt: ...}` replaces its instructions. A document longer than it can write is a 400 naming the page.
- **Routing**: OCR models are never swapped. No model, or `ocr`, is the `ocr` tier (cheapest priced, unless
  `tiers.ocr.model`).
- **Prices** per page (`per_page`, `per_annotated_page`), counted before sending from the file's own bytes; an
  uncountable document counts as 1,000 pages unless `pages` is set. The ledger records `pages`.
- **Document Intelligence add-ons** that cost extra need a price on the route, or the request is a 400:

```yaml
models:
  azure-layout:
    routes:
      - backend: azure-docintel
        model: prebuilt-layout
        price: {per_page_addons: {ocrHighResolution: 0.006, queryFields: 0.01}}   # your prices, dollars a page
```

Text read from a document, or a transcript, is someone else's words: screening counts a shell command running
`meritorder ocr` or `meritorder transcribe` as untrusted content ([security](security.md)).

### Media endpoints

Speech, images and rerank each speak the API their clients already use (decision 86), routed by the OCR rule: a model
of the kind is never swapped; no model (or the kind's name) is the kind's tier; the cheapest healthy backend goes first,
with fallback. Team policy, data-policy headers, budgets, rate limits, the cost limit, the ledger and the opt-in
response cache apply as for chat.

| Kind | Endpoint | API | Unit | Shipped models |
|---|---|---|---|---|
| `transcription` | `POST /v1/audio/transcriptions` | OpenAI's | second of audio | `gpt-transcribe`, `gpt-4o-transcribe-diarize`, `voxtral-small-transcribe`, `voxtral-mini-transcribe` |
| `speech` | `POST /v1/audio/speech` | OpenAI's | character | `voxtral-tts`, `gemini-tts`, `gemini-tts-lite` |
| `image` | `POST /v1/images/generations`, `/v1/images/edits` | OpenAI's | image | `gpt-image`, `gpt-image-flare`, `nano-banana`, `gemini-flash-image`, `flux`, `flux-klein`, `seedream` |
| `rerank` | `POST /v1/rerank`, `/v2/rerank` | Cohere's | document | `rerank-pro`, `rerank-fast`, `voyage-rerank`, `qwen-reranker` |

Where a provider reports neither the amount nor tokens, the charge is an estimate tagged `usage: estimated`.
`GET /v1/capabilities` lists each kind's models.

#### What each model honors

A model that can't honor an option is skipped, or the request refused naming it. A model's `features` replaces its API's
defaults. `provider_options` adds a provider's own options and is refused if it names a standard field.

**Speech to text**

| Feature | Option | OpenAI-shaped (Whisper) | GPT Transcribe | GPT-4o Diarize | Voxtral |
|---|---|---|---|---|---|
| `timestamps` | `response_format` `verbose_json`, `srt`, `vtt` | yes | no | no | yes |
| `word_timestamps` | `timestamp_granularities[]=word` | yes | no | no | no |
| `diarization` | `response_format=diarized_json` | no | no | yes | yes |
| `known_speakers` | `known_speaker_names[]`, `known_speaker_references[]` | no | no | yes | yes |
| `prompt` | `prompt` | yes | yes | no | no |
| `keywords` | `keywords[]` | no | yes | no | yes (`context_bias`) |
| `logprobs` | `include[]=logprobs` | no | yes | no | no |
| `chunking` | `chunking_strategy` | no | yes | yes | no |
| `temperature`, `language` | the same | yes | yes | language | yes |
| `stream` | `stream=true` | yes (not `whisper-1`) | yes | yes | no |

**Live speech to text** (`/v1/realtime?intent=transcription`, kind `realtime`)

| Feature | Option | OpenAI Realtime | vLLM realtime | Transcribe Medical | Deepgram |
|---|---|---|---|---|---|
| `realtime` | a live session | yes | yes | yes | yes |
| `language` | `language` | yes | yes | `en-US` only | yes |
| `prompt` | `prompt` | yes (not `gpt-live-transcribe`) | yes | no | no |
| `keywords` | `keywords` | yes | no | no | yes |
| `diarization` | `diarization: true` | no | no | yes | yes |
| `medical` | `domain: "medical"` | no | no | yes | `nova-3-medical` |

**Text to speech**

| Feature | Option | OpenAI-shaped | Voxtral TTS | Gemini TTS |
|---|---|---|---|---|
| `instructions` | `instructions` | yes | no | yes |
| `speed` | `speed` other than 1 | yes | no | no |
| `voice` | `voice` | yes | yes | yes |
| `format:<f>` | `response_format` | all | mp3, opus, flac, wav, pcm | wav, pcm |

**Images**

| Feature | Option | OpenAI | OpenRouter | Gemini |
|---|---|---|---|---|
| `edits` | `/v1/images/edits` | yes | yes | yes |
| `mask` | `mask` | yes | no | no |
| `background`, `quality`, `compression`, `moderation`, `style` | the same (`output_compression`) | yes | first three | no |
| `aspect_ratio`, `resolution`, `seed` | the same | no (`size`) | yes | no (`size` maps) |
| `complexity`, `svg`, `animation`, `markup`, `input_fidelity` | the same (`frame_count` for animation) | yes | no | no |
| `format:<f>` | `output_format` | png, jpeg, webp, gif, svg | png, jpeg, webp | png |

**Rerank**: `max_tokens_per_doc` only on Cohere's own API.

#### Speech to text

```bash
curl $GW/v1/audio/transcriptions -H "authorization: Bearer $KEY" -F file=@call.m4a                        # {"text", "usage"}
curl $GW/v1/audio/transcriptions -H "authorization: Bearer $KEY" -F file=@call.m4a -F response_format=srt
meritorder transcribe call.m4a --language en
```

OpenAI's request. Voxtral answers JSON only, so the gateway writes `srt`, `vtt` and `diarized_json` from its segments.
Audio length is read before sending, so the cost limit applies; uploads may be up to 100 MB. Streaming uploads, live
sessions, GPU and API failover, HIPAA routing and the `realtime.*` settings: [speech and HIPAA](speech-and-hipaa.md).

#### Text to speech, images and rerank

```bash
curl $GW/v1/audio/speech -H "authorization: Bearer $KEY" -H "content-type: application/json" \
  -d '{"model": "voxtral-tts", "input": "Your build passed.", "voice": "en_paul_happy"}' -o done.mp3
curl $GW/v1/images/generations -H "authorization: Bearer $KEY" -H "content-type: application/json" \
  -d '{"model": "flux-klein", "prompt": "an orange lighthouse, flat illustration", "size": "1024x1024"}'
curl $GW/v1/rerank -H "authorization: Bearer $KEY" -H "content-type: application/json" \
  -d '{"model": "rerank-fast", "query": "capital of France", "documents": ["Berlin is in Germany.", "Paris is the capital of France."], "top_n": 1}'
```

- **Text to speech**: OpenAI's request; the reply is the audio. `voxtral-tts` ships with
  `defaults: {voice: en_paul_neutral}`; an OpenAI voice name counts as none where the provider lacks it. `input` plus
  `instructions` may be 20,000 characters.
- **Images**: OpenAI's requests and reply (`data[].b64_json`). Edits take JSON `images` or a multipart upload; file ids
  are refused; streaming isn't supported yet. Gemini makes one image per request: `x-meritorder-images`,
  `x-meritorder-images-declined` and `x-meritorder-images-failed` count them.
- **Images in a chat** (decision 89): a chat request to an image model, or with `modalities: ["image", "text"]` on
  `auto`, is made by the images path and answered in the client's format. It edits the images in the latest message,
  or the last image returned. From the CLI: `meritorder image "a red bicycle" -o bike.png`, `--edit bike.png`.
- **Rerank**: Cohere's v2 API (`query`, `documents` up to 1,000, `top_n`, `return_documents`). The `cohere`, `voyage`
  and `jina` backends are off until `COHERE_API_KEY`, `VOYAGE_API_KEY` or `JINA_API_KEY` is set.

### When a model refuses

Claude's `stop_reason: "refusal"`, OpenAI's `finish_reason: "content_filter"` and Gemini's `SAFETY` count as refusals.
For `auto`, a refusal before any content is retried on the next eligible model, invisibly; after content, or after
`routing.stream_commit_seconds` (10 s), it streams through. The refused attempt is billed and recorded
(`x-meritorder-refused-by`). A named model is never substituted. Teams can turn it off: `refusal_fallback: false`.

## Overrides

### Harness overrides

| Harness sends | Behavior |
|---|---|
| `model: "claude-sonnet-5-6"` | No model substitution; the cheapest backend for it, or the first in `backend_order` |
| `model: "auto"` | The classifier and router choose |
| `X-Route-Floor: coding:3` | Sets the floor, whatever `model_choice` |
| `X-Route-Hint: cheap` / `smart` | Nudges the floor down / up |
| `reasoning_effort` / `output_config.effort` | Passed through, translated across formats to the nearest level the model accepts (`effort_levels`). For `auto` without one: `routing.effort_by_floor` |
| `max_tokens` (or none) | Kept, capped at the model's maximum. Without one, as long as the model can write, less what won't fit the window or `safeguards.max_request_usd` ($25 shipped). `x-meritorder-max-tokens` and `-source` say why |
| `n` | 1 to 128; the cost limit counts every choice |
| `service_tier` | `auto`, `default`, `standard`, `standard_only`, `flex` pass. `priority` and unknown tiers are a 400: no price for them |
| `X-MeritOrder-Backend: <name>` | Pins the backend (admins and eval runs) |
| `X-MeritOrder-Priority: cost` / `balanced` / `speed` | How much more a faster route may cost: 2%, 20%, 100% |
| `x-claude-code-session-id` | The session |
| `x-claude-code-agent-id` | A subagent's own thread (own model, level, cache) |
| `session-id`; `thread-id` with `x-codex-parent-thread-id` | Codex CLI's session; a Codex subagent's thread |
| `x-claude-code-request-class: auxiliary` / `compaction` | Floor capped. Sent only with `CLAUDE_CODE_GATEWAY_HINT_HEADERS=1`, which `meritorder setup claude-code` sets |

| Setting | Default | What it does |
|---|---|---|
| `routing.effort_by_floor` | `{1: low, 2: low, 3: medium, 4: high, 5: high}` | Effort for `auto` by level (minimal … max; others refused at load) |
| `routing.request_class_levels` | `{auxiliary: 1, compaction: 3}` | Caps for Claude Code's side requests |
| `routing.priority`, `priority_premium_pct` | `cost`; 2, 20, 100 | Speed premium per priority; per team `priority` |
| `routing.speed_check_every` | 10 | Every Nth new session measures an unmeasured route (0: never) |
| `routing.upgrade_versions` | true | Older model names get the current version |
| `routing.max_attempts` | 3 | Tries per request |
| `routing.stream_commit_seconds` | 10 | Wait for first content before committing to a stream |
| `routing.stream_keepalive_seconds` | 15 | Keepalive while a stream is silent |
| `routing.breaker_soft_failures` | 10 | 403/404s in a row before skipping a backend |
| `routing.level_map` | `{}` | Levels moved by the outcome report |
| `routing.backend_order` | none | Which backends go first for a model, whatever they cost; per team too. A warm session stays |
| `backends.<name>.discount_pct`, `purchase_fee_pct` | 0 (OpenRouter's fee: 5.5) | Applied to every price on that backend |

### Team policy

`allowed_models` and `allowed_backends` (data residency: allow only backends in the right regions) apply **before**
scoring, so no override can escape them.

### When a model's GPUs are stopped

`auto` traffic, mid-task sessions included, moves to the next eligible model and rebuilds its cache there; a draining
stop lets warm sessions finish on the GPUs. A request naming a model whose only routes are stopped gets a 503 that says
why per route ("stopped by dana: cost review") and suggests `auto`; with `substitute_unavailable: true` on the team it
goes to a model at least as good, with `x-meritorder-substituted-for`. Give open models an API route to keep them
available; the GPUs page warns which have none.

## Related

- [How it decides](../reference/how-it-decides.md): every rule as a diagram, every threshold in one table
- [Caching and sessions](caching-and-sessions.md): why sessions stick, and what moving costs
- [GPUs](gpus.md): when self-hosted capacity starts and stops
- [Decisions](../decisions/README.md): the reasoning behind each rule, by number
