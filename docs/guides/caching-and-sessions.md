# Caching and sessions

Providers bill a prompt prefix they've seen recently at a fraction of the input price, but each backend, region and
GPU replica keeps its own cache. Merit Order keeps each session where its cache is warm and every turn's prefix
byte-for-byte the same, so cache hits stay likely.

![A session is warm on one backend, where each turn reads its 120k-token prefix for about $0.012; every other region, provider or GPU replica is cold, and moving there rewrites the prefix for up to about $0.46](../img/caching-per-backend.svg)

## Who owns what

| Who | Owns | Sends on |
|---|---|---|
| The harness (Claude Code, Codex, pi, your app) | The conversation: history, compaction | The full history every turn |
| The gateway | Session metadata: backend, hashes, timestamps. No content | The same backend, a byte-stable prefix |
| The backend | The prompt or KV cache, per provider, region and replica | Cached and uncached token counts |

The gateway holds conversation content only in two opt-in features: [stored mode](#stateful-apis) and the
[response cache](#response-caching).

## Caches are per backend

Each provider, region, account and replica has its own cache. That's why sessions are sticky and why the router prices
every move ([the cost function](routing.md#the-cost-function)).

| Backend | How it caches | What the gateway does |
|---|---|---|
| Anthropic, Bedrock, Vertex, Foundry (Claude) | Explicit `cache_control` breakpoints, 5 min or 1 h | Turns on automatic caching (top-level `cache_control`) if the client set no breakpoints; an hour only in long sessions where it's cheaper ([below](#how-long-claude-keeps-a-cache)) |
| Claude through OpenRouter | Only when asked, with `cache_control` | Keeps a client's own breakpoints when translating; adds automatic caching only when there are none. Counted as a saving only if the client hadn't asked |
| OpenAI, Azure | Automatic above about 1k tokens | Sets `prompt_cache_key` to the conversation's thread on backends with `supports_prompt_cache_key` |
| Gemini (API, Vertex, OpenRouter) | Implicit, plus explicit context caches | Keeps the prefix stable; reads `cachedContentTokenCount` on the native API |
| vLLM, SGLang | Automatic prefix caching per replica | Keeps the session on its deployment and [replica](#gpu-replicas-which-one-holds-the-cache); sends `X-Session-ID`. Sharing caches between replicas isn't built |

## How long Claude keeps a cache

Claude caches for 5 minutes, or an hour when a marker says `"ttl": "1h"`; each read restarts the clock. The hour costs
2× input to write instead of 1.25×, and matters when a person steps away or a tool runs long.

- **Gateway markers.** On a backend with `cache_ttl_seconds` 3600 or more (the shipped Claude backends), a session's
  first turn gets 5 minutes, and later turns an hour where the router expects that to be cheaper: long sessions in teams
  that pause ([decision 120](../decisions/120-an-hours-marker-rewrites-the-cache.md)). Set 300 to stay at 5 minutes.
- **Switching costs a rewrite.** A marker for an hour can't read a cache written for 5 minutes: the whole prompt is
  written again at 2× input. The other way round reads as usual. If your client sets its own markers, keep to one
  lifetime for the conversation.
- **Client markers** go as they are (Claude Code: an hour on its system prompt, 5 minutes on the conversation).
- **Pricing.** 1-hour writes cost `cache_write_1h` (LiteLLM's `cache_creation_input_token_cost_above_1hr`, else 2×
  input). A session is warm on a backend for as long as its last marker asked.

**Does the hour pay?** For a 100,000-token conversation adding 2,000 tokens a turn, the hour costs about 1,500 tokens'
worth more per turn and saves about 120,000 per 5–60 minute pause: worth it, once the cache is an hour's, if more than
one turn in 80 follows such a pause. Getting there from a warm 5-minute cache costs about 195,000. The router makes this comparison for each session, with the pauses it has seen in your team.

## Keeping the prefix byte-stable

Any change early in the prompt invalidates everything after it. The gateway:

- adds nothing to the system prompt or messages (markers, keys, limits and effort are top-level fields), except a forced
  tool choice on a Claude model that refuses one: the same line at the end of the system prompt every turn;
- serializes tool definitions deterministically, and never injects timestamps, request IDs or per-request text;
- passes Anthropic thinking blocks and their signatures through untouched between Anthropic-format client and backend,
  also across Anthropic's API, Bedrock and Vertex on failover. Translating to another format drops them, and OpenAI
  reasoning items aren't carried, except when OpenAI continues its own stored response.

## The session table

Kept in Redis. Metadata only, no conversation content:

| Field | Used for |
|---|---|
| `id` | From `X-Session-Id`, `X-MeritOrder-Session`, `x-claude-code-session-id` or Codex's `session-id`; else Claude Code's metadata; else a hash of user, system prompt and first user message |
| `thread` | Which conversation in the session; empty for the main one |
| `model`, `backend` | Stickiness |
| `floor`, `floor_reason` | The level a mid-task turn keeps, and why |
| `floor_explicit` | The level was set (tier, `X-Route-Floor`, a budget's cap), so it stays a minimum on a forced move |
| `effort` | The reasoning effort chosen, kept so the cache stays valid |
| `msg_count`, `prefix_hash`, `prefix_tokens` | Detect compaction (hash mismatch: cache dead, free re-route); estimate new tokens per turn |
| `warm_until{backend}` | Which backends still hold a warm cache: the last marker's lifetime, or `cache_ttl_seconds` |
| `placement{backend}` | GPU only: the replica of the last turn, when, the prefix size and the replica's KV counters then |
| `turns`, `last_seen` | Estimate remaining turns |
| `learn_row` | Learned router only: the request that started the task, so what follows counts against it |

Entries are keyed by user (another caller can't read or change them) and expire 6 hours after the last turn.

**Several conversations in one session.** Claude Code's subagent turns (`x-claude-code-agent-id`) and side requests
(`auxiliary`) share the session id but have their own history and cache, so routing state is kept per **thread**: the
session id plus `/agent:<id>` or `/aux`. Spend limits, the ledger's `session_id` and reports use the whole session.

## GPU replicas: which one holds the cache

Each replica has its own prefix cache, and vLLM keeps a prefix until it needs the space. So for every session the
gateway tracks **which replica** served its last turn and **how much of its prefix that replica probably still holds**
(0 to 1). The router sends the next turn back there unless another replica is cheaper at its load
([replicas](routing.md#which-replica-of-a-gpu-deployment)), and prices rebuilding the share that's gone.

| Source, best first | When | How |
|---|---|---|
| **KV events** | `serve.kv_events: true`, vLLM 0.30+, the controller reaches each replica's events (`kv-events` extra) | vLLM's own record of what it stored and evicted |
| **Estimate from KV-cache metrics** | The replica's `/metrics` report cache size and token counters | Labeled *estimate* everywhere |
| **Cache TTL** | Neither | Warm for `cache_ttl_seconds`, as for an API |

**KV events.** vLLM publishes block stores and removals over ZeroMQ (`--kv-events-config`), tagged with the
`X-Session-ID` the gateway sends (a hash, so the server never sees who the user is). The controller keeps each
session's chain of blocks per replica and publishes a note (`kv:<id>` in Redis) the gateway reads with the session.
Lost events fall back to the estimate.

> [!WARNING]
> KV events carry token ids (the prompts' content) with each session's id, and vLLM's ZeroMQ socket has no
> authentication. Keep them private:

| Where | How the controller reads them | Who else can |
|---|---|---|
| SkyPilot | A Unix socket in the container; the replica's gate relays it on `GET /meritorder/kv-events` with the deployment's key. No port opened | Nobody without the key |
| Kubernetes | `kv_events_port` on each pod | Anything that can reach the pod. Refused until `kv_events_private_network: true` says a NetworkPolicy limits it ([GPUs](gpus.md)) |
| A static server | You add `--kv-events-config`; the controller connects to `kv_events_port` | Whatever your network lets reach it: firewall it |

**Estimate from KV-cache metrics.** vLLM evicts the least recently freed blocks first, so everything free when the
turn ended goes before the session's blocks. The controller samples each replica's cache size and tokens written
(`vllm:cache_config_info`, `vllm:prompt_tokens`, `vllm:prefix_cache_hits`, `vllm:generation_tokens`) every cycle:

```text
share still cached = clamp((free space at the turn + prefix − tokens written since) / prefix, 0, 1)
```

Example: 2M tokens free at the turn, a 100k-token prefix, 2.05M written since: (2,000k + 100k − 2,050k) / 100k = 50%
left. A counter that went backwards, or a new process start time, means a restart: cold.

**Behind a load balancer** the warm share is divided by the number of replicas. Behind **llm-d** (`api: llm-d`), whose
scheduler reads the same KV events, `replica_affinity` is off unless you set it.

**Checking it.** With `--enable-prompt-tokens-details` (the provisioners set it), each GPU turn is counted in
`meritorder_gpu_cache_turns_total{backend, expected, result}`, a hit when half the prompt came from cache.

## Compressing tool results

The harness resends the original tool output every turn, so compression must turn it into the same bytes every time,
on every gateway, or the cache misses. All three methods touch **tool results only** and are off by default: an agent that
goes back for what was cut can cost more than the cut saved. Turn them on per team, and [check that they help](#does-it-help).

| | Rules | Line picking | Model-based (LLMLingua-2) |
|---|---|---|---|
| What it does | Strips terminal codes and trailing spaces, collapses blank and repeated lines, keeps head and tail of huge outputs | A cheap model picks which lines of a command's long output to keep | Drops the least useful words from prose (web pages, docs) |
| Same bytes every turn because | It's deterministic | Each result is decided once and the decision stored | Each result is decided once and the decision stored |
| Stores | Nothing | Line numbers left out, never text | Character ranges cut, never text |
| Needs | Nothing | A cheap chat model, such as Claude Haiku | The `meritorder compressor` service ([deployment](deployment.md)) |
| Turn on | `compression: {enabled: true}` | `compression: {lines: {enabled: true, model: claude-haiku}}` | `compression: {model: {enabled: true}}`, and `compressor.url` |

Turn on the rules with either of the others, not all three. The rules run before LLMLingua-2. Output that line picking cut
skips the rules; what it left whole goes through them.

### The rules

A tool result of `min_chars` (4,000) characters or more is rewritten:

1. Terminal escape codes are removed.
2. Trailing spaces and tabs are removed.
3. Three or more line breaks become two.
4. Three or more identical lines become one and `[previous line repeated N more times]`.
5. A result that `max_chars` (24,000) makes at least a quarter shorter, so one of 32,000 characters or more, is cut to it:
   the first 60% (`head_fraction`) and last 40% are kept, with
   `[... N lines, M characters omitted by Merit Order ...]` between. If the middle reports failures (failed tests,
   compiler and linter errors, exceptions, `ERROR` log lines), the first of them are kept too, with the 2 lines before
   and 6 after each. They get up to a quarter of `max_chars`, taken from the head and tail.

Results of the tools in `compression.model.skip_tools` are left exactly as they came, by both methods: by default
`read`, `read_file`, `readfile`, `view`, `view_file`, `open_file`, `notebookread` and `str_replace_based_edit_tool`
(any case, globs allowed), since an agent's exact-match edits come from them. A file read with `cat` through a shell
goes through the rules: add the shell tool if your agents edit from it. Changing settings mid-session costs one cache
miss.

### Rules for commands

`compression: {enabled: true, commands: true}` adds two rules for the output of test runners, compilers and linters. The
gateway reads the command in the agent's tool call, so it works for Claude Code, Codex and pi with nothing to install.

- **Runs of passing tests and build steps** become one line: `[93 lines of passing or skipped tests omitted by Merit
  Order; ...]`. Failures and everything else stay.
- **The same error in several places** becomes one line listing every place:
  `error TS2304: Cannot find name 'foo'. [6 places: src/a.ts:1:5, 2:5, 3:5; src/b.ts:1:5, 2:5, 3:5]`.

Both need three lines or more, and apply from 1,000 characters rather than `min_chars`. Measured on real output, with
one failure in 120 tests or two errors in 72 places each:

| Output | Characters | Less |
|---|---|---|
| `go test -v` | 6,078 → 282 | 95% |
| `tsc` | 9,810 → 1,128 | 89% |
| `node --test` | 9,406 → 1,101 | 88% |
| `cargo test` | 3,952 → 901 | 77% |

These were made to have a lot to remove. Quiet output (`pytest -q`) hardly changes, and tool output is only part of a
prompt, most of it read from the cache, so expect a much smaller share off the bill.

**Which commands.** pytest, unittest, jest, vitest, mocha, `node --test`, `go test|build|vet`, `cargo
test|build|check|clippy`, `npm|pnpm|yarn|bun test|build|lint`, make, Maven, Gradle, dotnet, ctest, tsc, mypy, pyright, ruff,
flake8, pylint, eslint, biome, golangci-lint, gcc, clang, javac and a few more, also through `uv run`, `npx`, `timeout` and
the like. Every part of the command must be one of these or print next to nothing (`cd`, `echo`). A pipe to `tail`, `head`,
`tee` or `cat` is fine. With any other (`grep`), or a quoted script, the general rules apply alone.

**Getting the full output.** An agent puts `MERITORDER_RAW=1` before the command and runs it again; the first note in each
result says so. No rule touches that result, whatever its length. The gateway keeps no copy to fetch.

### Line picking

The rules can't know which lines of a log matter to the task. A cheap model can: it gets the task, what the agent just
said, the command and the numbered output, and answers with the lines to keep. It never writes a line itself, so nothing
the agent reads is reworded ([decision 122](../decisions/122-a-cheap-model-picks-the-lines.md)).

```yaml
teams:
  platform:
    compression:
      lines:
        enabled: true
        model: claude-haiku     # required: a configured chat model the team may use
        min_chars: 4000         # shorter output, or under 20 lines, isn't sent to it
        deadline_ms: 5000       # not back by then: the output goes whole, for good
        max_usd_month: 20       # optional: past it, output goes whole
```

For a 300-line log, the picker might answer `1-3, 95, 149-153`. The agent then reads this, on this turn and every later one:

```text
[291 of 300 lines of this output were left out by Merit Order as routine. To see some, print just those lines of it with sed -n 'A,Bp'; MERITORDER_RAW=1 before a command keeps all of its output.]
(lines 1 to 3, as printed)
[lines 4-94 left out as not needed for the task]
(line 95)
[lines 96-148 left out as not needed for the task]
(lines 149 to 153)
[lines 154-300 left out as not needed for the task]
```

**When to turn it on.** For teams whose agents print long output in full: logs, test runs, build output. An agent resends the
whole conversation every turn, so each line cut is saved again on every later turn. Where agents already shorten their own
output with `head`, `tail` or `grep`, there is little left to cut.

- **What is cut.** Only what a shell command printed. Source files, documents and diffs (`cat app.py`, `git diff`) stay
  whole, and so do web pages, MCP results and file readers' results. Log and other output files (`.log`, `.txt`, `.out`,
  `.csv`, `.jsonl`) can be cut.
- **Getting lines back.** A note says which lines are missing. The agent prints them, or runs the command again with
  `MERITORDER_RAW=1` before it. If the same output comes back after a cut, it stays whole.
- **Only where it can pay.** The model doing the work must cost at least 5 times the picker per input token, and the cut
  must take out a quarter of the output. On GPUs, where tokens cost nothing extra, it's skipped.
- **The same every turn.** The choice is stored in Redis by tool call for `compressor.ttl_seconds` (6 hours), renewed on
  use. Output that already went out whole stays whole. After a failure the picker isn't asked for 30 seconds.
- **Where the output goes.** To the picker's model, as a request of the team: its allowed models and backends, its budgets
  and the caller's data policy apply. Secrets that [screening](security.md) redacts are redacted first. Not used under HIPAA,
  in evals or in load tests.
- **What it costs** is in the ledger as the user `line-picker:<team>`, under the session's id, and comes off
  `savings_compression_model`. A cut request is tagged `compression: lines`. Metrics:
  `meritorder_line_picks_total{result}`, `meritorder_line_pick_seconds`.

**What it saved in tests**, with Claude Sonnet 5.6 doing the work, Claude Haiku 5.5 picking and its cost counted. The sessions were
short and made up, and every task was done right on both sides. Yours may save less: [check](#does-it-help).

| | Agent prints everything | Agent shortens its own output |
|---|---|---|
| Live, as built (9 sessions) | 31% to 43% less | No clear difference: 17% more and 2% less |
| Prototype (16 pairs) | 40% less | 11% less |

### Model-based (LLMLingua-2)

[LLMLingua-2](https://arxiv.org/abs/2403.12968) is a token classifier that labels each word keep or drop. It isn't
deterministic across versions or hardware, so the gateway never runs it twice on the same result:

- **Decided once.** The first gateway to see a new result asks the service by the team's `deadline_ms` (1,000). The
  answer is stored in Redis under a hash of text, team, model, rate and guard version, for `compressor.ttl_seconds`
  (6 hours), renewed on use. Later turns apply it to the original the harness resends.
- **Late means never.** A late or failed answer is stored as "left alone". A failing service isn't called for 30 s.
- **First writer wins** (`SET NX`), so two gateways send the same cuts.
- **No content in Redis**: only character ranges. Redis down: results go as they are.

**The guard** sends only prose. It keeps JSON, code, errors and stack frames, file listings, `grep -n` and pytest ids,
diffs, tables, logs, `key: value` lines and short runs whole, and inside prose anything with a digit, path, hyphen,
brackets, camelCase, CAPITALS, flags, quotes, names, negations and quantity words. Line breaks and sentence ends stay.
Meaning can still shift ("a small team" becomes "team"): leave it off for teams whose agents quote prose exactly.

```yaml
compressor:
  url: http://compressor:8090      # ${MERITORDER_COMPRESSOR_URL:-} in the shipped config
  model: microsoft/llmlingua-2-xlm-roberta-large-meetingbank
  ttl_seconds: 21600
  api_key_env: MERITORDER_COMPRESSOR_KEY   # optional shared secret
teams:
  docs-team:
    compression:
      enabled: true                # the rules
      model:
        enabled: true
        rate: 0.5                  # keep about half of the prose's tokens
        min_chars: 4000            # shorter results aren't sent to the model
        deadline_ms: 1000          # not done by then: sent as it is, for good
        skip_tools: [read, read_file, view]   # left exactly as they came, by the rules too
```

**The service** (`meritorder compressor`, the `compressor` extra, its own image) answers `POST /v1/compress` (texts
in, character ranges to drop out, offsets in code points) and `GET /healthz`; any server with that API can stand in.
It batches up to `--batch-size` (50) 512-token chunks and uses the container's CPU limit for threads (`--threads`,
`MERITORDER_COMPRESSOR_THREADS`). A request for another model gets 409.

**Savings**: removed tokens new this turn at the input price, older ones at the cache-read price, in the ledger's
`savings_compression` (rules) and `savings_compression_model`, with the tag `compression: rules|lines|model`. Metrics:
`meritorder_compression_model_results_total{result}`, `meritorder_compressor_duration_seconds`.

### Does it help?

The savings above are what the removed tokens would have cost. They don't show an agent running a command again because
something it needed was cut. To find out, send some sessions uncompressed and compare
([decision 116](../decisions/116-compression-measured-by-a-holdout.md)):

```yaml
teams:
  platform:
    compression: {enabled: true, holdout: 0.2}   # one session in five goes uncompressed; 0 (default) to 0.5
```

A session is drawn at random when it starts and keeps its side to the end, on every gateway, so its prompt cache holds.
Its subagents share it. Every request is tagged `compression_arm` (`compressed` or `held_out`) and
`compression_holdout` (the share). Only sessions the client names take part: Claude Code, Codex and pi do, and so does
anything that sends `X-Session-Id`. Evals, load tests and the gateway's own requests don't.

**Reports → Compression** (admins; leads for their team), `GET /v1/reports/compression?days=30` or
`meritorder usage --compression` compares whole sessions, by team and for admins all together:

- **Cost, turns and tokens per session**, everything included: extra turns, cache reads and writes, failed tries.
- **Tasks that succeeded**, from the [outcome signals](routing.md#the-learned-router): tests or builds failing at the end, a
  correction, sent again, a raised level, stopped. It needs `routing.learned.mode` at `shadow` or `route`. The signals
  are read from the request as the client sent it, so compression can't change them.
- **A verdict**, with 99% intervals: *helps* (cheaper, and success at most 2 points lower), *hurts* (dearer, or tasks
  succeed less often), *cheaper, success unknown*, *no clear answer yet*, or *not enough data yet* (under 100 sessions on
  either side).

In a test with a scripted agent, compressed sessions did as well as uncompressed ones, but small cuts cost more than they
saved, and an agent that shortened its own output left almost nothing to remove
([decision 121](../decisions/121-only-cut-what-saves-a-quarter.md)). Expect the most from agents that print long test runs in full.

What to know when reading it:

- **It takes many sessions.** Expect roughly 700 a side to see a 20% difference in cost and 2,800 for 10%, and about as
  many again to say tasks succeed as often. These are estimates; it depends on how much your sessions vary.
- A session counts from 6 hours after it began. One that began before the period isn't counted, nor one that changed
  sides because the share changed. The page says how many.
- Differences count each session up to the 99th percentile, so a few huge ones don't decide. The averages shown are
  uncapped.
- Held-out sessions save nothing meanwhile. Set it back to 0 once you have the answer; a session it moves misses its
  prompt cache once.
- What line picking costs is in the cost. The compressor service's own hardware isn't.

### Measured on the published models

With `scripts/bench_compressor.py` on an Apple M4 Max laptop (November 13, 2026; no NVIDIA GPU measured, and no check
yet on real traffic that agents still succeed on compressed results: [measure it on yours](#does-it-help)). At the default rate it removes 0% of code, logs, diffs and JSON,
about 6% of a web page or search results, and 13% of long prose.

| Service, p50 / p95 | 4k characters | 16k | 48k |
|---|---|---|---|
| XLM-RoBERTa large, CPU, 12 threads | 0.8 / 1.6 s | 2.5 / 6.7 s | 6.6 / 10.9 s |
| XLM-RoBERTa large, Apple GPU | 0.2 / 0.5 s | 0.7 / 1.7 s | 2.2 / 4.0 s |
| Multilingual BERT, CPU, 12 threads | 0.3 / 0.6 s | 0.8 / 1.9 s | 2.2 / 4.0 s |
| Multilingual BERT, Apple GPU | 0.1 / 0.2 s | 0.2 / 0.6 s | 0.7 / 1.4 s |

> [!TIP]
> Don't run the default model (XLM-RoBERTa large) on a CPU: few results beat the 1-second deadline. On a CPU use
> multilingual BERT (`MERITORDER_COMPRESSOR_MODEL` and `compressor.model`, the same on both sides); for large results,
> use a GPU. Peak memory: 4.7 GiB and 3.7 GiB on the CPU.

## Stateful APIs

OpenAI's Responses API can keep a conversation on the server: a client sends `previous_response_id` (or a
`conversation`) and only its new input. **This is where Merit Order holds conversation content, and only for teams that
turn it on** (decision 51). Without it, `store: false` and full-history requests work as always, and
`previous_response_id`, `conversation`, `background` and `item_reference` get a 400 saying stored mode is off. One
exception holds nothing past a connection: the [WebSocket transport](#the-websocket-transport).

### Stored mode (opt-in per team)

```yaml
teams:
  research:
    stored_responses:
      enabled: true
      retention_days: 30          # required: there is no default
      readers: []                 # roles that may also read and continue others' responses (team_lead, admin, ...)
response_store:
  key_env: MERITORDER_RESPONSES_KEY        # or key_file: a mounted secret, re-read when it changes
  old_keys_env: MERITORDER_RESPONSES_OLD_KEYS   # while rotating: old keys still read, comma-separated
```

A `/v1/responses` request in such a team is stored unless it says `store: false`. Config → Teams shows what each team
holds (counts and sizes, never content).

- **The gateway holds the conversation, not the provider.** A chained turn is rebuilt from what was stored, so
  everything downstream sees a full-history request: `auto` may route turn 2 elsewhere, and each turn is one ledger row.
- **OpenAI continuing its own response.** On a backend with `api: responses` and `responses_store: true`, stored turns
  are also stored at OpenAI. A next turn on the same backend and model is sent as OpenAI's own `previous_response_id`
  plus the new input, keeping its reasoning items and cache. Anything else gets the whole conversation. The provider
  then holds content too (OpenAI: at least 30 days); deleting at the gateway deletes its copy. Off by default.
- **Sealed** with AES-256-GCM, bound to its row and owner. Without a key, a gateway on Postgres refuses to store (503).
- **Rotating the key.** New key in `MERITORDER_RESPONSES_KEY`, old in `MERITORDER_RESPONSES_OLD_KEYS`; the worker
  reseals 500 values a minute and Config → Teams says when the old key can go.
- **Retention.** A chain is kept `retention_days` after its last turn, a conversation after it last changed; then the
  worker deletes it within a minute. Turning stored mode off deletes everything the team kept, providers' copies too. A
  background response with `store: false` is kept 10 minutes after it ends
  (`response_store.background_unstored_seconds`).
- **Who can read it.** The person and team whose key made it. Nobody else, admins included (404), unless the team lists
  their role in `readers`. Only the owner changes or deletes. Disabling someone, or deactivating them through SCIM,
  deletes everything they stored.

### The API

As OpenAI's reference defines it; the official SDK works unchanged:

| Endpoint | What it does here |
|---|---|
| `POST /v1/responses` | `store`, `previous_response_id`, `conversation`, `background`, `item_reference` items |
| `GET`, `DELETE /v1/responses/{id}`; `POST …/cancel` | Read it (no `starting_after` streaming), delete it and the provider's copy, cancel a background one |
| `wss://…/v1/responses` | [The WebSocket transport](#the-websocket-transport) |
| `POST /v1/responses/compact` | [Compaction](#compaction), any team |
| `POST /v1/responses/input_tokens` | The input's size in the model's tokens (the calibrated estimate), any team |
| `GET /v1/responses/{id}/input_items` | What it was made from; `after`, `limit` (1–100, default 20), `order` (default `desc`) |
| `POST /v1/conversations` | A conversation, with `items` and `metadata` (16 pairs) |
| `GET`, `POST`, `DELETE /v1/conversations/{id}` and `…/items[/{item_id}]` | Read, change, delete the conversation and its items |

**Background responses** (`background: true`) run in the gateway that took them; clients poll `GET`. The gateway
touches the row every minute while it works; once nothing has for `response_store.background_timeout_seconds` (an
hour), the worker marks it failed. `meritorder_stored_responses_total{event}` counts stored-mode turns.

### The WebSocket transport

As OpenAI's WebSocket mode defines it, and as Codex CLI uses it. A client opens `wss://<gateway>/v1/responses` with its
key in `Authorization` (bad key: 401 at the handshake) and sends `{"type": "response.create", ...}`, the body of
`POST /v1/responses`. Each turn runs the full pipeline: key, budgets, routing, session, compression, translation, one
ledger row.

- **Chaining without stored mode** (decision 54). The gateway keeps each stream's latest response's conversation in
  memory until the connection closes. A turn sending `previous_response_id` with only new input is rebuilt from it. This
  is what Codex counts on (`store: false`, then only new items). Chaining from anything else gets
  `previous_response_not_found`, and Codex resends everything.
- **Upstream is HTTP**, to whatever backend each turn is routed to.
- **Protocol.** `generate: false` warms up without a model call or ledger row. Up to 32 named streams, each running in
  order; 64 queued messages per stream (`MAX_QUEUED`), then a 429 `websocket_queue_full` event. `background` is refused.
  `response.interrupt` stops a response (499); `response.steer` isn't supported. No connection time limit. A message
  can be as large as `MERITORDER_MAX_BODY_MB` (32 MB), advertised in `x-codex-websocket-max-message-bytes`. Proxies in
  front must pass WebSocket upgrades. `meritorder_responses_websocket_total{event}` counts them.

`meritorder setup codex` points Codex at the gateway with this transport. Codex's tools are translated for any backend (tested with Codex-shaped requests, no real session [yet](../reference/status.md)):
`apply_patch` and other custom tools become one-string function tools, namespaced tools keep their namespace
([request flow](../reference/request-flow.md), decision 57). Codex's default web search (OpenAI's cached index) is
dropped on other models (`x-meritorder-dropped-tools: web_search`); with `web_search = "live"`, Claude searches with
its own tool at $10 per 1,000 searches.

Codex logs `Model metadata for auto not found. Defaulting to fallback metadata`: expected, since the gateway answers its
catalog request with an empty catalog. To silence it, point `model_catalog_json` at a copy of one bundled entry renamed
`auto`.

### Compaction

`POST /v1/responses/compact` returns the conversation's user messages and one `compaction` item, as OpenAI does, but
the gateway writes the summary itself so any backend can read it (OpenAI's is encrypted for OpenAI alone). It's routed
like Claude Code's compaction (capped at `routing.request_class_levels.compaction`, 3) and tagged
`compaction: responses`; `encrypted_content` is the summary encoded, not encrypted. OpenAI's own compaction items and
`compaction_trigger` are refused (400).

### Batches

Batches are the one place requests outlive the call: content stays where it has to, for as long as the operator says.
An OpenAI-style upload is held encrypted (AES-GCM, `MERITORDER_BATCH_KEY`) only until it's handed on; results stay with
the providers (or the operator's bucket for Bedrock and Vertex) until `batches.retention_days` after the batch ends.
GPU batch work is held by the gateway, sealed the same way, in Postgres or `batches.storage.bucket`
([request flow](../reference/request-flow.md)).

## Response caching

Exact-match caching helps chatbots, RAG, evals and repeated pipeline calls; agent turns rarely repeat.

```yaml
teams:
  support-bot:
    response_cache: {enabled: true, ttl_seconds: 3600}   # scope: user keeps answers per person
```

- **Opt-in** per team, or per request with `X-MeritOrder-Cache: on`. `off` always bypasses it.
- **Scoped** to the team (or the user, with `scope: user`), hashed as separate values, so answers never cross.
- **The key** is the API, the scope, the body (without `stream`, `stream_options`, `metadata`, `user`) and the headers
  that change routing: `X-Route-Floor`, `X-Route-Hint`, `X-MeritOrder-Priority`, `X-MeritOrder-Backend`,
  `X-MeritOrder-Zero-Retention`, `X-MeritOrder-Allowed-Providers`.
- **Only whole answers** are kept: the model finished (`stop`, `tool_calls`, `end_turn`, `stop_sequence`, `tool_use`).
  Not cut off, filtered, refused, or with a tool call the gateway blocked.
- **It stores content**: the response in Redis until the TTL ([decision 13](../decisions/013-opt-in-response-cache.md)). Never under a
  HIPAA data policy, whatever the team or caller asks.
- Hits cost $0 and record the original cost as `savings_response_cache`. Only non-streaming responses are written;
  streaming requests can be served (replayed as a stream). `/v1/responses` doesn't use it.
