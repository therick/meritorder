# Merit Order

**A self-hosted LLM gateway that sends each request to the cheapest model that is good enough, and shows you what
it saved.** Your tools keep their own API (OpenAI or Anthropic). Nobody changes how they work.

![Your tools send requests to the Merit Order gateway, which levels the work, keeps the models that qualify, and picks the cheapest route among your GPUs and provider APIs](docs/img/overview-merit-order.svg)

Power grids dispatch generators in **merit order**: cheapest first, with expensive "peaker" plants switched on only
for peaks. Merit Order does the same with tokens. Your own GPUs are the baseload when steady traffic pays for them,
and provider APIs are the peakers that are always there.

## Why Merit Order

- **Cheapest model that's good enough.** Send `model: "auto"`. Each request gets a level from its wording and tools,
  every model a score from published benchmarks, and the cheapest qualifying route wins. A model you name is always
  that model; Merit Order only picks where it runs.
- **Prompt caches stay warm.** Routes are priced for the rest of the session, counting what a move would cost to
  rebuild the cache. Merit Order adds cache markers, keeps sessions sticky, and can shorten long tool output without
  breaking the cache: by rules, or with a cheap model picking which lines to keep.
- **Your GPUs only when they pay.** Open-weight models on vLLM through SkyPilot, Kubernetes or your own servers start
  when traffic would cost more at API prices, and stop when it wouldn't.
- **Every dollar accounted for.** Each request is recorded with its cost, what it would have cost without Merit Order,
  and savings by cause. The ledger is checked against your providers' bills.
- **Budgets that stop spend.** Organization, team, person, session and per-request limits refuse a request before
  it is sent, with a message that says which limit.

## Quickstart

You need Docker. No provider keys: requests go to built-in mock backends.

```bash
git clone https://github.com/therick/meritorder && cd meritorder
export MERITORDER_DEV_KEY=$(openssl rand -hex 24)
sed "s/^MERITORDER_DEV_KEY=.*/MERITORDER_DEV_KEY=$MERITORDER_DEV_KEY/" .env.example > .env
docker compose up -d          # gateway, worker, Postgres, Redis on 127.0.0.1:8080
```

```bash
curl localhost:8080/v1/chat/completions \
  -H "authorization: Bearer $MERITORDER_DEV_KEY" -H "content-type: application/json" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "hello"}]}'
```

The reply says `[mock-small] You said: hello`. Open the console at http://localhost:8080/ui/ and choose
"Sign in with an API key instead" with the same key.

Next: [the 5-minute quickstart](docs/quickstart.md) adds a real provider key and points Claude Code at the gateway.

## Connect your tools

```bash
uv tool install .                                      # the meritorder CLI, on your laptop
meritorder login --gateway https://llm.example.com     # SSO or email and password; or: meritorder use-key <key>
meritorder setup claude-code                           # or: setup codex, setup pi
```

Any OpenAI-compatible client works with the base URL `<gateway>/v1` and a key. Claude Code, Codex CLI, pi and the
SDKs are in [Connect your tools](docs/guides/connect-your-tools.md).

## Documentation

| Start here | |
|---|---|
| [Quickstart](docs/quickstart.md) | From clone to a routed request in 5 minutes |
| [Set up on one server](docs/guides/setup-one-server.md), [on Azure](docs/guides/setup-azure.md) | Step by step, with a check after each. Azure: not yet tried on a real cluster |
| [The help page](docs/guides/help-page.md) | What to send the people who will use it |
| [Concepts](docs/concepts.md) | Levels, scores, the cheapest qualifying route, GPUs, with real numbers |
| [Feature sheet](docs/feature-sheet.md) | Each way it saves money, with a worked example, and how it compares |
| [All docs](docs/README.md) | Guides, reference and design decisions |

## What's in the box

| Area | Built |
|---|---|
| APIs | OpenAI Chat Completions and Responses (HTTP and WebSocket), Anthropic Messages, embeddings, batches, speech, images, rerank, OCR |
| Providers | Anthropic, Bedrock, Foundry, Vertex AI, Gemini API, Azure OpenAI, OpenAI, xAI, OpenRouter, DeepSeek, Mistral, Moonshot, Z.ai, MiniMax, any OpenAI-compatible server |
| Routing | Levels from the work, benchmark scores, cheapest route for the session, expected total cost, failover, learned router (opt-in) |
| GPUs | Break-even controller; vLLM on SkyPilot, Kubernetes (KServe or llm-d) or static servers; replica affinity |
| Savings | Prompt caching, sticky sessions, cache-safe compression, batch prices, reasoning effort by level, response cache |
| Identity | Local accounts or SSO (Entra, Google, OIDC), SCIM, one-hour sign-ins for laptops, virtual keys, roles |
| Spend | Budgets, rate limits, per-session and per-request caps, GPU caps, all on the console's Controls page |
| Running it for a company | Kill switches, an audit trail, settings for every team, cost centers, an [eight-step rollout guide](docs/guides/enterprise-rollout.md) |
| Reporting | Ledger with savings by cause, bill checks, CSV/Parquet export, Prometheus, OpenTelemetry, ClickHouse |
| Security | Secret scanning, input normalization, risky tool calls held back, moderation, audit, MCP gateway: opt-in, shadow first |
| Deployment | Docker Compose, Helm chart, signed multi-arch images |

## Status

> [!WARNING]
> **Pre-production: version 0.1.0.** Everything above is built and tested in CI, but most of it only against mocks
> of each provider's API. Checked live so far: OpenRouter, Anthropic, OpenAI, Mistral, Foundry, Azure OpenAI, Gemini on Vertex AI and Claude on Bedrock, Entra sign-in,
> Claude Code sessions, the Compose stack, GPUs on a local kind cluster, and one SkyPilot replica on Lambda. Set an organization budget before you send
> real traffic. It's ready for a pilot with a few people, not for a whole company. This page describes `main`; what the 0.1.0 images
> don't have yet is under [Unreleased](CHANGELOG.md#unreleased). Details: [what's verified](docs/reference/status.md). Version 0.2.0 comes once the live checks pass
> ([ROADMAP.md](ROADMAP.md)).

## Development

```bash
uv sync && uv run pytest                     # gateway tests (in-memory state and storage)
uv run meritorder serve                      # the gateway without Docker, on :8080; storage in memory
cd ui && npm ci && npm run build             # the console, served at /ui/
uv run python scripts/fake_vllm.py           # a stand-in vLLM server for the GPU path
scripts/kind/setup.sh && uv run python scripts/kind/check.py   # GPUs on Kubernetes, on a kind cluster without GPUs
uv run python scripts/smoke_providers.py --gateway http://localhost:8080 --key $MERITORDER_DEV_KEY   # real requests, at your cost
cd ui && npm run build:demo && npm run preview:demo   # the console demo with sample data (https://dev.meritorder.dev)
```

Tests against real Redis and Postgres and the console's browser tests are in [CONTRIBUTING.md](CONTRIBUTING.md).
Report security problems as [SECURITY.md](SECURITY.md) describes, not in public issues.

## License

[AGPL-3.0](LICENSE). You may use, change and share Merit Order. If you run a changed version for other people over
a network, offer them its source under the same license. The console's footer and `GET /about` link to the source,
set by `console.source_url` (`MERITORDER_SOURCE_URL`): point it at yours.
