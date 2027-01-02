# How it decides

Every decision Merit Order makes, in the order it makes them, as diagrams with the exact rules and defaults. The
guides explain why: [routing](../guides/routing.md), [caching and sessions](../guides/caching-and-sessions.md),
[GPUs](../guides/gpus.md). The code (`proxy.py`, `router.py`, `classifier.py`, `success.py`, `controller.py`) is the
source of truth.

## A request, start to finish

Admission checks run first; the first that fails ends the request:

```mermaid
flowchart TD
    A["Request arrives"] --> K{"Valid key, person enabled,<br/>nothing stopped by an admin?"}
    K -- "no" --> E401["401, or 403 with the reason"]
    K -- "yes" --> B{"Org, personal and team<br/>budgets left?"}
    B -- "no" --> E429a["429: which budget"]
    B -- "yes" --> RL{"Within requests and<br/>tokens per minute?"}
    RL -- "no" --> E429b["429 + Retry-After"]
    RL -- "yes" --> SC{"Session under<br/>its spend cap?"}
    SC -- "no" --> E429c["429: start a new session"]
    SC -- "yes" --> NEXT["Dispatch (below)"]
```

Then the request is routed and sent:

```mermaid
flowchart TD
    M["Pick the model"] --> BK["List and rank routes"]
    BK -- "nothing can serve it" --> E503["503, the reason per route"]
    BK --> PIN{"X-MeritOrder-Backend<br/>from a non-admin?"}
    PIN -- "yes" --> E403["403"]
    PIN -- "no" --> MR{"Worst case under<br/>max_request_usd?"}
    MR -- "no candidate fits" --> E400["400: what it could cost"]
    MR -- "yes" --> RC{"Response cache hit?"}
    RC -- "hit" --> HIT["Cached answer, $0"]
    RC -- "miss or off" --> CP["Compress tool results, if on"]
    CP --> TRY["Try candidates in order"]
    TRY --> LED["Stream back, record cost,<br/>update session and spend"]
```

## Which model

```mermaid
flowchart TD
    R{"What did the client ask for?"} -- "a model name" --> NAMED["That model, never swapped"]
    R -- "auto or a tier" --> SESS{"Same session and task,<br/>and it still fits?"}
    SESS -- "yes" --> KEEP["Keep the session's model"]
    SESS -- "new session, new prompt,<br/>or compacted history" --> CL["Classify: the quality floor"]
    SESS -- "outgrew the window" --> SAME["Keep the session's floor"]
    CL --> CANDS["Allowed chat models<br/>at or above the floor"]
    SAME --> CANDS
    CANDS -- "none meets the floor" --> BEST["The best models available"]
    CANDS --> FIT{"Prompt + reply within<br/>95% of the window?"}
    BEST --> FIT
    FIT -- "some fit" --> ROOM["Only those"]
    FIT -- "none" --> LARGEST["The largest window,<br/>the provider decides"]
```

*Length only filters by window.* With `cost_per_success` or `expected_cost`, models below the floor with a chance there
of at least `min_success_chance` are in reach too. Level rules: [the quality floor](../guides/routing.md#the-quality-floor).

When a model has nowhere to run:

```mermaid
flowchart TD
    KEEP["auto session's model"] -- "nowhere to run" --> CL["Classify again, another model"]
    NAMED["Named model"] -- "nowhere to run" --> SUB{"Team has<br/>substitute_unavailable?"}
    SUB -- "no" --> E503["503: why, per route,<br/>suggests auto"]
    SUB -- "yes" --> EQ["A model at least as good,<br/>x-meritorder-substituted-for"]
```

**What the client can force**

| Client sends | Effect |
|---|---|
| A model name | That model; only the backend varies |
| `X-Route-Floor`, `X-Route-Hint` | The floor for `auto` when it classifies (mid-task, the session's floor stands) |
| `reasoning_effort` / `output_config.effort` | Passed through, translated across formats; `auto` picks one only if none is set |
| `X-MeritOrder-Priority: cost` / `balanced` / `speed` | How much more a faster route may cost; anything else is a 400 |
| `X-MeritOrder-Backend` | Pins the backend (admins and eval runs; else 403) |
| `X-MeritOrder-Cache: on` / `off` | Uses or skips the response cache |
| `X-Session-Id`, `X-MeritOrder-Session`, `x-claude-code-session-id`, Codex `session-id` | Names the session |
| `x-claude-code-agent-id`, Codex `thread-id` + `x-codex-parent-thread-id` | A subagent's own thread (own model, level, cache) |

Team policy (allowed models and backends) applies before all of this.

### The learned router

```mermaid
flowchart TD
    A["New task, the rules give a level"] --> X{"X-Route-Floor?"}
    X -- "yes" --> CL["The client's level"]
    X -- "no" --> MODE{"routing.learned.mode"}
    MODE -- "off" --> RULES["The rules' level"]
    MODE -- "shadow or route" --> M{"Trained, loaded,<br/>not stale?"}
    M -- "no" --> RULES
    M -- "yes" --> AG{"Same level<br/>as the rules?"}
    AG -- "yes" --> RULES
    AG -- "no" --> SURE{"At least<br/>min_confidence?"}
    SURE -- "no" --> RULES
    SURE -- "yes, shadow" --> SH["The rules' level,<br/>learned one recorded"]
    SURE -- "yes, route" --> USE["The learned level"]
```

*The rules decide whenever the learned router can't. Claude Code's class caps apply to whichever level is used.*

### Threshold or cost per success

| `routing.model_choice` | Picks |
|---|---|
| `threshold` | The cheapest route of a model whose score is at least the level |
| `cost_per_success` | The lowest expected cost per solved task, among models whose chance at the level is at least `min_success_chance` (0.6) |
| `expected_cost` (default) | The lowest expected total cost to finish the task, among the same models ([below](#expected-total-cost)) |

**A model's chance at each level** comes from its score (`apply_chances`). A model exactly at a level solves that
level's work as often as a 5 solves the reference (the anchor: 69.9% coding, 76.9% general). Others sit by their
distance on Epoch's logistic scale:

```text
chance at level L = sigmoid( logit(chance of its score) − logit(chance of a score of L) + logit(chance of a 5) )
```

Example: Claude Haiku 5.5 scores 3.0 for coding, so at level 3 its chance is the anchor's, 70%; at level 4 it's 57%.

| Model | Coding score | Level 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| Claude Fable 5.2 | 5.0 | 97% | 93% | 88% | 81% | 70% |
| Claude Sonnet 5.6 | 4.6 | 96% | 92% | 85% | 77% | 64% |
| Gemini 4 Carbon | 4.4 | 96% | 91% | 84% | 75% | 62% |
| GPT-6.1 Terra | 4.2 | 95% | 90% | 82% | 72% | 59% |
| Claude Haiku 5.5 | 3.0 | 91% | 81% | 70% | 57% | 42% |
| DeepSeek V4.1 Flash | 2.4 | 88% | 75% | 62% | 48% | 34% |
| GPT-6 Luna | 2.3 | 87% | 74% | 60% | 46% | 32% |
| gpt-oss-20b | 1.0 | 70% | 49% | 34% | 23% | 14% |

Sonnet's score was read on December 30, 2026; the shipped price file has 3.9 until the first refresh.

Chances exist for `quality.source: epoch` (and overrides) and `config` (from `quality.measured_best_rate`), not for
`artificial_analysis`. A model without a chance is judged by the threshold; a client-set level (`X-Route-Floor`, a
substitution), no chances for the task type, or nothing in reach that can run also hand the choice to the threshold.

| Request (November 12, 2026 prices) | Threshold | Cost per success |
|---|---|---|
| coding:3, 30,000 tokens | Claude Haiku 5.5: $0.0064 a try, 70%, $0.0091 per success | DeepSeek V4.1 Flash: $0.0019, 62%, $0.0054 |
| coding:4, 40,000 tokens | GPT-6.1 Terra: $0.064, 72%, $0.089 | the same |
| coding:5, 90,000 tokens | Claude Fable 5.2: $1.22, 70%, $1.74 | Gemini 4 Carbon: $0.26, 62%, $0.93 |
| general:2, 2,000 tokens | Claude Haiku 5.5: $0.0016, 78%, $0.0021 | DeepSeek V4.1 Flash: $0.0009, 67%, $0.0016 |
| general:3, 3,000 tokens | GPT-6.1 Terra: $0.016, 84%, $0.019 | Claude Haiku 5.5: $0.0018, 65%, $0.0086 |

### Expected total cost

The formula and its parts: [routing](../guides/routing.md#expected-total-cost-to-finish-the-task).

```mermaid
flowchart TD
    A["auto, new task, expected_cost"] --> F{"Level set by the client<br/>or a substitution?"}
    F -- "yes" --> T["The threshold decides"]
    F -- "no" --> R{"Chances known, and a model<br/>in reach that can run?"}
    R -- "no" --> T
    R -- "yes" --> P["P(m): benchmark prior,<br/>learned spread, fitted layer"]
    P --> E["E(m) = try + (1 − P) ×<br/>(H × stakes + next attempt)"]
    E --> RANK["Lowest E first, then priority,<br/>stickiness, speed checks on the money"]
```

**Inside a task**, with `routing.cascade.max_escalations` 1 or 2 (off by default):

| When | What's compared |
|---|---|
| Mid-task, after `failures_now` (3) failures in a row | Continuing at the model's chance now vs the rest of the task on a stronger model from a cold cache. Escalates when cheaper by more than `switch_margin_usd` |
| A human message that carries the task on: a correction, or code left failing and a prompt no harder than the task | The same. A correction puts the level-5 share of H at stake |
| Any other human message | A new task, chosen afresh: the only way down |

Never for a named model, past the team's models, once a budget is 90% spent, more than `max_escalations` per task, or
into a refusal by `max_request_usd`.

| Request (benchmark prior only) | Threshold | H = $0.25 | H = $1 (default) | H = $5 |
|---|---|---|---|---|
| general:1, 20 tokens | GLM-5.3 Flash | GLM-5.3 Flash | GLM-5.3 Flash | GLM-5.3 Flash |
| coding:2, 20,000 tokens | DeepSeek V4.1 Flash | DeepSeek V4.1 Flash | DeepSeek V4.1 Flash | Claude Haiku 5.5 |
| coding:3, 30,000 tokens | Claude Haiku 5.5 | DeepSeek V4.1 Flash | Claude Haiku 5.5 | GPT-6.1 Terra |
| coding:4, 40,000 tokens | GPT-6.1 Terra | GPT-6.1 Terra | GPT-6.1 Terra | GPT-6.1 Terra |
| coding:5, 90,000 tokens | Claude Fable 5.2 | Gemini 4 Carbon | Gemini 4 Carbon | Gemini 4 Carbon |
| general:2, 2,000 tokens | Claude Haiku 5.5 | DeepSeek V4.1 Flash | Claude Haiku 5.5 | Claude Haiku 5.5 |
| general:3, 3,000 tokens | GPT-6.1 Terra | Claude Haiku 5.5 | Claude Haiku 5.5 | GPT-6.1 Terra |

### Exploration and the level map

```mermaid
flowchart TD
    L["The level, after Claude Code's caps"] --> M{"In routing.level_map?"}
    M -- "yes" --> MV["The mapped level"]
    M -- "no" --> K["As it is"]
    MV & K --> X{"Team explores, new task,<br/>no warm cache, eligible?"}
    X -- "no" --> USE["Route at that level"]
    X -- "yes" --> CAN{"A canary at the level?"}
    CAN -- "drawn, 20%" --> CA["Only the canary"]
    CAN -- "not drawn" --> DR{"Draw"}
    DR -- "2%, level over 1" --> DOWN["One level down"]
    DR -- "2%, level under 5,<br/>budgets under 90%" --> UP["One level up"]
    DR -- "otherwise" --> USE
```

*Eligible: not a named model, `X-Route-Floor`, capped side request, batch, eval run or pinned backend. A drawn level
with no allowed model routes at the original level.*

| Arm | Its chance (share 4%, canary 20%) | Recorded |
|---|---|---|
| served | 96% (with a canary: 76.8%) | `arm`, `propensity` |
| down, up | 2% each (with a canary: 1.6%); at level 1 or 5 all 4% one way | plus `arm_from`, tags `explore`, `explore_from` |
| canary | 20% of the level, until 30 task starts or 14 days | `arm` canary |

## Which backend: GPU or API

A candidate model's routes are dropped when:

| Dropped when | Why |
|---|---|
| The backend isn't enabled, or the team may not use it | Policy, credentials |
| The backend, or this model on it, is being [skipped](#when-a-backend-fails-or-a-model-refuses) | Kept as a last resort if only over capacity |
| A GPU deployment that isn't warm, or draining with no warm cache for the session | Nothing to send to |
| A GPU at 100% ([full](#when-a-gpu-is-full)) | Kept as a last resort; dropped if its queue is full too |
| `auto` and the route has no known price | An unknown price must never look free |
| The window is too small and other models fit | When nothing fits, only the largest window is kept |
| `auto`, a mock backend, and real ones exist | Mocks are for trying things out |
| A batch request, and no batch API (or a full, draining GPU, or `batches.gpu.enabled` off) | Batch work goes where it can wait |

The rest are ranked by [what the session will cost from here](../guides/routing.md#the-cost-function):

```text
cost      = rebuild + turns × per_turn
rebuild   = cached context × (cache-write − cache-read) × share no longer held   (0 when warm)
per_turn  = cached × cache-read + new × cache-write + 600 output × output price
            + pause share × cached × (cache-write − cache-read)   (caches under an hour, after the first turn)
turns     = turns so far, within 3…30
```

A GPU's price is its [shadow price](../guides/routing.md#shadow-price): 2% of the route's `price` up to 60% load,
rising with the square to the full price at 100%, where it's a last resort. So GPUs win whenever they have room, even
for a better model than the task needs (a free upgrade, at low vLLM priority).

**Tie-breakers**

1. **Close on price, then quality and speed.** Routes within the priority's premium of the cheapest compete on speed
   (time to first token plus writing time for 600 tokens, moving averages per route, trusted after 2 replies):

   | Priority | A faster route may cost up to | Within that range |
   |---|---|---|
   | `cost` (default) | 2% more | higher quality (`auto`), then faster |
   | `balanced` | 20% more | faster, then higher quality |
   | `speed` | 100% more | faster, then higher quality |

   With expected total cost, the premium is of the money, not the person's time (decision 67).
2. **Measuring alternatives.** Every 10th new session (`routing.speed_check_every`) may try an unmeasured route.
3. **Stickiness.** A session stays unless the cheapest saves more than 10% + $0.01. Speed never moves a session.
4. **`backend_order`**, if set: the chosen model's backends go in that order, except for a session whose cache is warm.

**Which replica of a GPU deployment**

```mermaid
flowchart TD
    R["Ready, reachable replicas"] --> F{"At 100% load?"}
    F -- "yes" --> SKIP["Skipped while another has room,<br/>all full: shortest queue"]
    F -- "no" --> C["cost = rebuild of what it lost<br/>+ turns × per turn at its load"]
    C --> S{"Session's replica, partly warm,<br/>cheapest saves at most 10% + $0.01?"}
    S -- "yes" --> STAY["Stay"]
    S -- "no" --> MOVE["Cheapest replica,<br/>ties to the less loaded"]
```

*The share still held comes from KV events, else an estimate from KV-cache metrics, else the TTL
([caching](../guides/caching-and-sessions.md#gpu-replicas-which-one-holds-the-cache)). Unreachable replicas are skipped
for 60 s; draining ones take only warm sessions.*

## When a backend fails or a model refuses

```mermaid
flowchart TD
    S["Send to the top candidate"] --> R{"Result"}
    R -- "429, 503, 529, 404,<br/>408, 409, 425, 500" --> NM["Count against this model here,<br/>try the next"]
    R -- "timeout, network,<br/>401, 402, 403, 502, 504" --> NB["Count against the backend,<br/>skip all its candidates"]
    R -- "no first byte in<br/>first_byte_timeout_seconds" --> NB
    R -- "200, then an error<br/>before content" --> NM
    R -- "other 4xx" --> STOP["Return the error"]
    R -- "200" --> DONE["Respond"]
    NM --> LIM{"Candidates left, under<br/>max_attempts (3)?"}
    NB --> LIM
    LIM -- "yes" --> S
    LIM -- "no" --> ERR["Return the last error,<br/>with Retry-After"]
```

*Errors before content go to the next source, so nothing reaches the client twice. An in-stream overload counts as
529, an error without a status as 502.*

Special cases:

```mermaid
flowchart TD
    R{"Result"} -- "prompt too long, 400 or 413" --> BIG{"auto, and a qualifying<br/>bigger window?"}
    BIG -- "yes" --> NB["Try it"]
    BIG -- "no" --> TL["'prompt is too long: …'<br/>Claude Code compacts"]
    R -- "refusal before content" --> REF{"auto, refusal_fallback,<br/>another model left?"}
    REF -- "yes" --> NM["Next model, refusal billed"]
    REF -- "no" --> PASS["Return the refusal"]
    R -- "402 naming what<br/>the account affords" --> AFF["Ask the same route for that<br/>many tokens, up to 3 times"]
    R -- "replica unreachable" --> UR["Skip it 60 s,<br/>use the deployment endpoint"]
```

After `routing.stream_commit_seconds` (10 s) without content, or once content has started, a failure can't be retried:
the client gets an error event and the partial usage is recorded ([request flow](request-flow.md)). A re-decided
request keeps the first decision's team, data policy and filters (`safe_models`, `untrusted_models`, a pinned backend).

**How long a failing backend or model is skipped**

| Failure | Skipped | For |
|---|---|---|
| Over capacity (429, 503, 529) | That model on that backend | `Retry-After`, else 10 s doubling, at most 5 min. Still a last resort |
| Model or deployment not found (a 404 that says so) | That model on that backend | 5 min doubling to 1 h |
| Credentials rejected (401, or a 403 about the key, permissions or billing) | The backend | 1 min doubling to 10 min |
| Any other 403 or 404 (content the provider flagged, an unknown file) | Nothing at first. Then, after 3 from 2+ callers in 5 min, or `routing.breaker_soft_failures` (10) in a row: the backend (403) or model (404) | As above; ten in a row only: 1 min |
| Anything else (5xx, timeouts, network) | The model (408, 409, 425, 500) or the backend (402, 502, 504, network) | After 3 in a row: 5 s doubling to 60 s; a `Retry-After` at once, up to 5 min |

A success there resets the counts. Each gateway counts its own. An alert goes to the console, the log and
`MERITORDER_ALERT_WEBHOOK_URL` when something starts being skipped and when it recovers, at most once per backend and
model every 30 minutes. `meritorder_failovers_total{backend,status}` counts failed attempts; responses served after one
carry `X-MeritOrder-Failed-Over`.

## When GPUs start, scale, and stop

The capacity controller (`meritorder controller`) runs every 60 s and wakes within 2 s on an admin change. It needs
Postgres; one is active at a time (an advisory lock). Detail: [GPUs](../guides/gpus.md).

```mermaid
flowchart TD
    C1["Addressable demand per deployment,<br/>at API prices, free upgrades<br/>and batch excluded"] --> C2["Price of one replica"]
    C2 --> C3["Wanted replicas: enough for 70% load,<br/>no more than demand pays for + 20%,<br/>within min and max_replicas"]
    C3 --> P1{"Stop all GPUs?"}
    P1 -- "yes" --> OFF["Stop every deployment"]
    P1 -- "no" --> P2{"Admin control?"}
    P2 -- "stop" --> OFF1["Stop it"]
    P2 -- "pin N" --> ON["Run exactly N"]
    P2 -- "none" --> G1{"GPU budget used up?"}
    ON --> G1
    G1 -- "yes" --> DR["Drain and stop all"]
    G1 -- "no" --> G2{"Fleet over max $/hour<br/>or max replicas?"}
    G2 -- "yes" --> CAP["Pins first, then best-covered<br/>deployments"]
    G2 -- "no" --> SM["State machine"]
    CAP --> SM
```

*State, endpoints and prices go to Redis; gateways follow within 5 s.*

```mermaid
stateDiagram-v2
    direction LR
    [*] --> api_only
    api_only --> provisioning: start
    provisioning --> warm: ready
    provisioning --> api_only: failed, timed out, or stopped
    warm --> warm: scale
    warm --> draining: demand gone, or stop (drain)
    warm --> api_only: stop now
    warm --> provisioning: lost readiness
    draining --> warm: demand returns
    draining --> api_only: drained, or stop now
```

| Transition | When |
|---|---|
| **start** | Wanted ≥ 1 for 10 min, not cooling down. At once for a pin, `min_replicas > 0`, or a `serve.schedule` window |
| **ready** | The replicas answer `/v1/models` |
| **failed, timed out** | The start fails, or 45 min pass: shut down, 30 min cooldown, reason in the activity log |
| **scale** | More: at once. Fewer: after 10 min at the lower count and 30 min warm (at once for a pin or fleet cap) |
| **demand gone** | Wanted = 0 for 10 min, and warm at least 30 min |
| **stop (drain)** / **stop now** | An admin stop, the GPU budget, or a fleet cap / an admin "stop now", Stop all GPUs |
| **lost readiness** | Replicas stop answering (spot preemption): traffic goes to APIs until they're back |
| **drained** | 15 min after draining started |

| State | Gets traffic? | Billing? |
|---|---|---|
| `api_only` | No: APIs, or other models for `auto` | No |
| `provisioning` | No | Yes, from launch |
| `warm` | Yes, first choice while it has headroom | Yes |
| `draining` | Only sessions whose cache is there | Yes |

## When a GPU is full

A backend is saturated when either signal reaches 100%:

| Signal | Source | Freshness |
|---|---|---|
| vLLM's KV-cache use, pushed to 100% by about 10 waiting requests | The controller reads `/metrics` each cycle | Up to 60 s |
| In flight ÷ (`max_concurrency` × replicas) | Every gateway's counts, shared through Redis | Every 2 s |

Set `max_concurrency`, or a burst can pile up in vLLM for a minute unnoticed. The only queue is vLLM's scheduler.

```mermaid
flowchart TD
    S{"GPU saturated?"} -- "no" --> USE["Candidate at its shadow price"]
    S -- "yes" --> OTHER{"Another route can take it?"}
    OTHER -- "yes" --> SPILL["Goes there, warm sessions too"]
    OTHER -- "no" --> Q{"Waiting under<br/>max_waiting × replicas?"}
    Q -- "yes" --> QUEUE["Waits in vLLM,<br/>x-meritorder-queued: 1"]
    Q -- "no" --> REJ["503 overloaded_error"]
```

*Waiting means in flight beyond `max_concurrency × replicas`. If the controller's count is over 5 minutes old, every
request in flight counts as waiting.*

## What happens when…

| When | What happens |
|---|---|
| **An admin uses a [kill switch](../guides/security.md#kill-switches)** | A person, a team or everything: a 403 with the reason. A model or backend: `auto` goes elsewhere, and naming a stopped model is a 403. On every gateway within about 2 seconds |
| **Demand rises / drops** | After 10 min above / below break-even, GPUs start / drain (after 30 min warm) |
| **A batch arrives while a GPU has room** | Its requests go there near free, at low priority. Batch work never starts or keeps a GPU |
| **A GPU hasn't run a batch's requests in 12 h, or stops** | They go to the provider's batch API; with none, they wait until the 24 h deadline |
| **An admin pins N replicas** | Started at once, kept regardless of demand until unpinned; safeguards still apply |
| **The GPU budget runs out** | All GPUs drain; traffic goes to APIs |
| **A budget runs out** | Org: every request gets 429. Team or person: theirs only |
| **An agent loops** | The session stops at `max_session_usd`; a spend-spike alert at 5× the norm (and $20), at most once a day, not in a person's first week |
| **A provider's account can't cover the reply (402)** | Asked again for what it affords, if it says and no `max_tokens` was set; else the next backend |
| **A request could cost more than `max_request_usd`** | Cheaper candidates, or a shorter allowed reply; else a 400 with what it could cost |
| **A spot replica is preempted** | SkyPilot relaunches by the spot math; Kubernetes replaces the pod; APIs meanwhile |
| **The controller isn't running** | Nothing scales. SkyPilot replicas stop when their lease (15 min) runs out |
| **A provider is over capacity or down** | The next backend for the model, or another model for `auto`; mid-task the session keeps its model while any route answers |
| **A provider never answers a stream** | Abandoned after `first_byte_timeout_seconds` (120 s; off for GPUs) |
| **Redis is down** | Requests get a 503 with `Retry-After`: sessions, budgets and rate limits live there |
| **Postgres is down** | Static keys work, and keys checked in the last 15 min; others get a 503. Ledger rows wait in memory (up to 10,000) and are written when it's back |
| **Someone saves a bad config** | Rejected on save; everything keeps the last good version |
| **The stored config doesn't load at the start** | `/readyz` fails and the worker waits, rather than running on the YAML file ([decision 128](../decisions/128-what-runs-while-a-store-is-away.md)) |

## Every threshold in one table

| What | Default | Setting |
|---|---|---|
| How `auto` chooses | `expected_cost` | `routing.model_choice`; team `model_choice` |
| Lowest chance at the level | 0.6 | `routing.min_success_chance`; team too |
| A failed level-5 attempt's cost to a person | $1 | `routing.human_cost_usd`; team too |
| Success predictor's fitted layer | off | `routing.success.mode` |
| Escalations per task | 0 (up to 2); mid-task after 3 failures | `routing.cascade.max_escalations`, `failures_now` |
| Learned router | off | `routing.learned.mode` |
| Learned router's confidence to route | 0.8 | `routing.learned.min_confidence` |
| Learned model stale after | 30 days (0: never) | `routing.learned.max_age_days` |
| Training | when asked; 30 days, newest 20,000 | `routing.learned.retrain_hours`, `train_days`, `train_requests` |
| One caller's share of a run | 5% a user, 50% a team | `routing.learned.max_user_share`, `max_team_share` |
| Models and rows kept | 20; 90 days | `routing.learned.keep_models`, `keep_days` |
| Training needs | 200 outcomes; beat the rules by 2 standard errors | fixed |
| Judged labels | off; 1% sampled, cap required | team `judged_labels` |
| What a score of 5 stands for | 0.6994 coding, 0.7685 general | `quality.scale`, `quality.anchor` |
| Exploration | off; 4%, a canary 20% | team `exploration` |
| Exploring up stops at | 90% of a budget | fixed |
| A canary is done after | 30 task starts or 14 days | `routing.benchmark.canary_outcomes`, `canary_days` |
| A level recommendation needs | 200 each side, 95% "as well" | `routing.benchmark.min_outcomes`, `as_well` |
| Recommendations applied | by an admin | `routing.benchmark.auto_apply`; `routing.level_map` |
| Pause share prior | 0.10, weighted as 100 turns; halves every 7 days | fixed (`pauses.py`) |
| Measured 5, for `source: config` | unset | `quality.measured_best_rate` |
| Budget step-down | off; level 1 at 80% of a budget | team `budget_step_down` |
| Request screening | off | team `screening.mode` |
| Backend order | none | `routing.backend_order`; per team too |
| Stickiness margin | 10% + $0.01 | `routing.switch_margin_pct`, `switch_margin_usd` |
| Expected turns | 3–30 | `routing.min_expected_turns`, `max_expected_turns` |
| Tokens per turn | 2,000 new (a known session: its growth, at least 200); 600 out | `routing.est_new_tokens_per_turn`, `est_output_tokens` |
| Faster route premium | cost 2%, balanced 20%, speed 100% | `routing.priority`, `priority_premium_pct`; team `priority` |
| Speed checks | every 10th new session; stale after 10 min | `routing.speed_check_every` |
| GPU shadow price below the knee | 2% of API price | `routing.shadow_floor` |
| Knee | 60% load | `routing.shadow_knee` |
| Batch work on a GPU | up to the knee; none without `max_concurrency` | `routing.shadow_knee`; `batches.gpu.enabled` |
| Batch vLLM priority | 20 (free upgrades 10, live 0) | `batches.gpu.priority` |
| Batch handoff to a provider | 12 h, or at once on stop or drain | `batches.gpu.handoff_hours` |
| Old batch key read after rotation | 9 days | `batches.key_grace_days` |
| Tries per request | 3 | `routing.max_attempts` |
| Room a model needs | prompt + `max_tokens` ≤ 95% of the window; over 85% noted | `models.*.context_window` |
| Token estimate calibration | full sample 20,000; none under 500; ±25% after 3 | fixed |
| Level rules | coding 3, simple 2, hard +1 (up to 2), hardest 5, correction +1; general 2, short 1, analysis 3 | `routing.levels` |
| Claude Code side requests, compaction | at most 1, 3 | `routing.request_class_levels` |
| Effort for `auto` | 1–2 low, 3 medium, 4–5 high | `routing.effort_by_floor` |
| Output without `max_tokens` | the model's maximum, less what won't fit | `models.*.max_output_tokens`; `default_max_tokens` (16,000) |
| Streaming upstream for a non-streaming request | output limit over 21,333 tokens or unset | fixed |
| Cache warmth | the last marker's lifetime; else `cache_ttl_seconds` (300 s); on GPUs, KV events or metrics | `backends.*.cache_ttl_seconds` |
| Replica affinity | on where replicas are addressable | `serve.replica_affinity`, `serve.static_urls` |
| KV events | off | `serve.kv_events`, `kv_events_port`, `kv_events_private_network` |
| Warm on a replica | half its prefix cached | fixed |
| Unreachable replica skipped | 60 s | fixed |
| 403/404s in a row before skipping | 10 (0: only several callers) | `routing.breaker_soft_failures` |
| Waiting for a stream to start | 120 s for APIs; none for self-hosted | `backends.*.first_byte_timeout_seconds` |
| Waiting for first content | 10 s | `routing.stream_commit_seconds` |
| Keepalive while silent | 15 s | `routing.stream_keepalive_seconds` |
| Demand before starting, or before draining | 10 min | `serve.scale_up_after_minutes` |
| Minimum time warm | 30 min | `serve.hold_minutes` |
| Draining | 15 min | `serve.drain_minutes` |
| Provisioning timeout | 45 min, then 30 min cooldown | `serve.provision_timeout_minutes` |
| Break-even margin | 20% | `serve.margin` |
| Cold start to pay back | last 10 starts' average; 12 min before one | `serve.cold_start_minutes` |
| Target load per replica | 70% | `serve.target_utilization` |
| Replicas | 0–4 | `serve.min_replicas`, `max_replicas` |
| Scheduled warm windows | none | `serve.schedule`, `holidays`, `schedule_outside` |
| Spot preemptions per hour, before measured | AWS 0.00095, Azure 0.05, GCP 1/24, others 0.05 | `serve.spot_interruption_per_hour` |
| Transcription replica capacity | 60 audio s/s, 32 streams | `backends.*.capacity_audio_seconds_per_second`, `capacity_streams` |
| Requests per replica at once | unset (shipped GPU backends: 64; `gpu-small` 32) | `backends.*.max_concurrency` |
| Waiting per replica when GPU is the only route | 32 | `backends.*.max_waiting` |
| In-flight counts shared | every 2 s | fixed |
| Controller cycle | 60 s | `meritorder controller --interval` |
| Gateways pick up GPU state and config | ≤ 5 s | fixed |
| Budget alerts | 80%, 100% | `safeguards.alert_at` |
| Spend spike alert | 5× the hourly average, at least $20; not in the first 7 days | `safeguards.spend_spikes`; team too |
| Known keys work without Postgres | 15 min | `auth.outage_grace_minutes` |
| Source link (AGPL) | `https://github.com/therick/meritorder` | `console.source_url` |
