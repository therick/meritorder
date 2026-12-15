# Quickstart

Five minutes from a clone to a routed request, first on mock backends with no keys, then on a real provider with
Claude Code pointed at it. You need Docker, and [uv](https://docs.astral.sh/uv/) for the last step.

## 1. Start the gateway

```bash
git clone https://github.com/therick/meritorder && cd meritorder
export MERITORDER_DEV_KEY=$(openssl rand -hex 24)
sed "s/^MERITORDER_DEV_KEY=.*/MERITORDER_DEV_KEY=$MERITORDER_DEV_KEY/" .env.example > .env
docker compose up -d
```

This builds the images (a few minutes the first time) and starts the gateway, the worker, Postgres and Redis. The
gateway listens on `127.0.0.1:8080`. `MERITORDER_DEV_KEY` is an admin key for setting up: keep it on your laptop.

With no provider keys in `.env`, `auto` requests go to the built-in mock backends (`mock-openai`, `mock-anthropic`).
They speak both APIs, stream, and simulate prompt caching, so everything works at no cost.

## 2. Send a request

```bash
curl -i localhost:8080/v1/chat/completions \
  -H "authorization: Bearer $MERITORDER_DEV_KEY" -H "content-type: application/json" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "hello"}]}'
```

The reply says `[mock-small] You said: hello`. Its headers say what happened:

```http
x-meritorder-model: mock-small
x-meritorder-backend: mock-openai
x-meritorder-floor: general:1
x-meritorder-cost-usd: ...
x-meritorder-savings-usd: ...
```

The same request from the OpenAI SDK (`pip install openai`):

```python
import os
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key=os.environ["MERITORDER_DEV_KEY"])
raw = client.chat.completions.with_raw_response.create(
    model="auto",
    messages=[{"role": "user", "content": "Why does this function return None?\n```python\ndef f(x): x + 1\n```"}],
)
print(raw.headers["x-meritorder-floor"], raw.headers["x-meritorder-model"])
print(raw.parse().choices[0].message.content)
```

The code block makes it coding work, so it gets `coding:3`. The Anthropic SDK works the same way with
`base_url="http://localhost:8080"`.

## 3. See it in the console

Open http://localhost:8080/ui/, choose **Sign in with an API key instead**, and paste your `MERITORDER_DEV_KEY`.
**Reports → Requests** lists both requests with their level, model, backend, cost and the reason for each choice.

Then give yourself a real account, so you sign in as a person:

```bash
docker compose exec gateway meritorder accounts create you@example.com --role admin   # asks for a password
```

Sign out and back in with your email address and password. Invite the rest of your team from the **People** page.

## 4. Add a real provider

Put one key in `.env`. OpenRouter reaches the most models with one key; `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`
work too. Set a budget while you're there:

```bash
OPENROUTER_API_KEY=...
MERITORDER_ORG_BUDGET_USD=20     # all LLM spend per month; requests are refused past it
```

```bash
docker compose up -d --force-recreate gateway worker
docker compose exec gateway meritorder check      # which backends and models are live
```

Send the curl from step 2 again: the reply now comes from a real model, and `x-meritorder-model` names it. From
here on requests cost money. The budget can also be changed on the console's **Controls** page.

## 5. Point Claude Code at it

Install the CLI on your laptop, sign in, and let it write Claude Code's settings into a separate profile:

```bash
uv tool install .
meritorder login --gateway http://localhost:8080              # your email address and password from step 3
meritorder setup claude-code --config-dir ~/.claude-meritorder
CLAUDE_CONFIG_DIR=~/.claude-meritorder claude
```

New sessions start on `auto`. Each task gets its level from its wording, and the console shows every turn. Codex CLI
and pi take one command each: [Connect your tools](guides/connect-your-tools.md).

<details>
<summary>Without Docker</summary>

Needs Python 3.12 or newer and uv:

```bash
uv sync
cp .env.example .env              # set MERITORDER_DEV_KEY
uv run meritorder check           # which backends and models are live
uv run meritorder serve           # http://localhost:8080
```

Without `MERITORDER_DATABASE_URL`, storage is in memory and lost on restart. The console needs a build first:
`cd ui && npm ci && npm run build`.

Cloud credentials on your machine count as keys here, unlike in Docker: an AWS profile turns on Bedrock, and gcloud's
application-default login turns on Vertex AI, at your cost. `MERITORDER_BEDROCK=false` and `MERITORDER_VERTEX=false`
in `.env` keep them off. Run `uv run meritorder check` first to see what's live.

</details>

## Next

- [Concepts](concepts.md): how levels, scores and prices pick the route.
- [Connect your tools](guides/connect-your-tools.md): Claude Code, Codex CLI, pi and the SDKs.
- [Deployment](guides/deployment.md): Compose profiles (GPUs, HTTPS, ClickHouse), Kubernetes, secrets.
- [Access and budgets](guides/access-and-budgets.md): SSO, teams, keys and spending limits.
