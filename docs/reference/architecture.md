# Architecture

Merit Order is a few processes around Postgres and Redis. Gateways answer requests in milliseconds; everything slow
(prices, reports, GPUs, batches) happens in the worker and the controller.

![The processes: harnesses and the console call stateless gateways; gateways, the worker and the GPU controller share Postgres and Redis; the gateway calls API providers and GPU replicas, the optional compressor and embedder; the worker copies the ledger to optional ClickHouse; the controller starts and stops GPUs](../img/architecture-processes.svg)

## The processes

Every process is the same `meritorder` command on the same image (the compressor, and a controller that uses SkyPilot, have their own). The gateway, worker and
controller follow the configuration stored in Postgres, so a change saved on the console reaches all of them.

| Process | Command | Needs | How many |
|---|---|---|---|
| Gateway | `meritorder serve` (port 8080, `MERITORDER_PORT`) | Nothing for a trial (in memory); Postgres and Redis for anything shared | Any number; `--workers N` or `auto` (`MERITORDER_WORKERS`) for more per machine |
| Migrations | `meritorder migrate` | Postgres | Once per upgrade |
| Worker | `meritorder worker` (every 60 s, `--interval`; `/metrics` on `MERITORDER_WORKER_METRICS_PORT`) | Postgres (required), Redis | One or more: jobs and eval runs are claimed with a lease |
| Capacity controller | `meritorder controller` (every 60 s, `--interval`) | Postgres (required), Redis; SkyPilot or a Kubernetes cluster | One active, the rest wait on a Postgres advisory lock |
| Compressor | `meritorder compressor` (port 8090) | The `compressor` extra (LLMLingua-2, torch) | Optional; gateways call `MERITORDER_COMPRESSOR_URL` |
| Embedder | `meritorder embedder` (port 8091) | Model2Vec models on CPU | Optional; the work classifier's embeddings and the free `local-embedder` backend |

Without Postgres there's no worker: a gateway on in-memory storage checks its own batches every 15 seconds and deletes
stored responses past their retention itself. How to run them: [deployment](../guides/deployment.md).

## Inside the gateway

Every request passes through the same pipeline (`Gateway.handle` in `proxy.py`):

```mermaid
flowchart LR
    a["API surface<br/>Chat, Responses,<br/>Messages, embeddings"] --> b["Auth<br/>key or sign-in"]
    b --> c["Admit<br/>budgets, rate limits,<br/>session (one Redis trip)"]
    c --> d["Level<br/>rules, learned router"]
    d --> e["Router<br/>marginal + switching cost"]
    e --> f["Cost limit, cache,<br/>compression"]
    f --> g["Backend adapter<br/>translate, cache markers,<br/>effort, output limit"]
    g --> h["Send, fail over"]
    h --> i["Meter<br/>ledger, after the reply"]
```

A `/v1/responses` request becomes Chat Completions first (in stored mode, rebuilt from the stored chain), so every later
step sees one shape. [Request flow](request-flow.md) follows one request through these steps.

## What each part owns

| Part | Owns | Doesn't own |
|---|---|---|
| **Harness** | The conversation, history, compaction (except Responses clients in stored mode) | Which backend serves it |
| **Gateway** | Auth, policy, routing, prompt shaping, metering; splitting batches and joining their results; stored Responses chains in a team's opt-in stored mode | Conversation content otherwise. The only exceptions, all sealed: the opt-in response cache, batch uploads and GPU batch work, stored responses |
| **Redis** (6.2+) | Sessions, spend and rate-limit counters, GPU state and controls, in-flight counts, backend results for the console, alerts, the live feed, compression decisions, replica cache notes, Google groups, response cache, a copy of the kill switches | Anything that must survive a flush (counters reseed from the ledger) |
| **Postgres** | People, keys, SCIM groups, config versions, GPU controls, prices and scores, token calibration, the ledger (monthly partitions) and rollups, bills, GPU cost and activity, eval runs, learned-router features (hashed) and models, batches, stored responses (AES-GCM), sign-ins, kill switches, the audit trail, MCP tool pins and calls, work labels, load tests | Hot-path lookups (cached in process or Redis) |
| **ClickHouse** (optional) | A copy of the ledger and its hourly rollup for long-range reports | The record: Postgres has every row first; budgets read Postgres |
| **Worker** | Rollups, partitions, alerts, digests, prices (15 min), quality scores (daily), bills (6 h), eval runs, learned-router training, batch jobs and GPU batch work, load tests, spend-counter checks, MCP call log cleanup, response retention and re-sealing, the ClickHouse copy (30 s) | Requests |
| **Capacity controller** | Which models run on GPUs and how many replicas, admin controls, GPU safeguards, GPU cost | Per-request routing |
| **Compressor** | Running LLMLingua-2 on tool results (`POST /v1/compress`) | Which results to compress; the gateway decides and keeps the cuts in Redis |
| **Embedder** | Model2Vec embeddings behind OpenAI's embeddings API | Which model a request gets |
| **SkyPilot** | One cluster per replica on any cloud, failover across regions, setup, teardown, catalog prices | How many replicas, which gets a request, cost decisions |
| **KServe or llm-d** | Running the vLLM pods asked for; llm-d's picker sends a request to the pod with most of the prompt cached | How many to run, prices |
| **vLLM / SGLang** | Inference, continuous batching, prefix cache | Anything else |
| **API providers** | Inference, their prompt caches, batch jobs | Which of them gets a request |
| **Web console** | Watching and controlling everything, at `/ui/`; the [help page](../guides/help-page.md) for users is at `/help` | Anything the APIs can't do: it's built only on them |

## Why it's split this way

- **The gateway is stateless**, so it scales behind any load balancer and restarts freely.
- **The controller is separate** because its decisions take minutes and the gateway's take milliseconds. The controller
  changes *what exists*; the router chooses *among what exists*.
- **GPUs are optional.** With none configured, Merit Order is a cost-aware API gateway. Add a vLLM server you already run
  (`provisioner: static`), or GPUs on Kubernetes (`provisioner: kubernetes`).

## Provider-neutral by design

Merit Order is a framework, not a gateway to one provider's models. Each thing it serves (chat, embeddings, OCR, speech
to text, live speech to text, text to speech, images, rerank) has one standard contract, and every provider is an
adapter to it ([decision 88](../decisions/088-provider-neutral-endpoint-contracts.md)):

- **One request and one reply per endpoint.** The wire format is the one most clients already send (OpenAI's for chat,
  audio and images, Mistral's for OCR, Cohere's for rerank), so SDKs work unchanged. A provider that shapes options
  differently is translated at the backend, both ways.
- **Each model declares the standard options it honors** (`capabilities.py`). `/v1/capabilities` lists them;
  `/v1/routes` and the Models page show them. A chat model declares its `inputs`, `tools` and `structured_output`.
- **An option is never dropped silently.** A request asking for one a model can't honor skips that model's routes. If
  no route can, it's refused with a 400 naming the option, each route's backend, whose API lacks it, and the models that
  can.
- **A provider's own extras are explicit.** Options outside the standard go in `provider_options`, passed through as
  they are and tagged on the ledger. They only add: one that names a standard field or something the gateway sets (the
  model, the input, what's billed) is refused by name.
- **More than one provider, always.** Every kind ships with at least two, plus a generic route where one exists.

## Backend adapters: pass-through first

Merit Order has its own small adapter layer instead of LiteLLM ([decision 2](../decisions/002-own-backend-adapters-no-litellm.md)), because almost
every backend speaks one of two formats:

| Format | Backends |
|---|---|
| **Anthropic Messages** | Anthropic, Claude on Bedrock (`bedrock-mantle`, and `bedrock-runtime` through InvokeModel), Vertex AI and Foundry |
| **OpenAI-compatible** | OpenAI (Responses API: `api: responses`), Azure OpenAI, Gemini on Vertex AI or the Gemini API (native: `api: gemini`), OpenRouter, xAI, DeepSeek, Mistral, Moonshot, Z.ai, MiniMax, vLLM, SGLang, most others |

- **Same format: pass through.** Only the model id, output limit, effort and cache markers change. Fields the gateway
  doesn't recognize (`cache_control`, thinking signatures, encrypted reasoning) reach the backend as sent, which keeps
  prompt caching working.
- **Different format: translate.** One pair of converters (Chat Completions ⇄ Messages), tested both ways with streams.
  The Responses API and Gemini's native API convert to and from Chat Completions at the edges
  ([request flow](request-flow.md#translating-between-api-formats)).
- **Provider auth uses official libraries:** `botocore` (SigV4), `google-auth`, `azure-identity`.
- **Long tail:** any OpenAI-compatible endpoint is a backend. Run LiteLLM yourself for a niche provider and register it.

### Gemini's native API

Gemini's OpenAI-compatible endpoints drop or flatten what its own API reports. A backend with `format: openai` and
`api: gemini` calls `generateContent` and `streamGenerateContent?alt=sse` instead; the rest of the gateway still sees
Chat Completions.

| Where | Config | Auth |
|---|---|---|
| The Gemini API | `base_url: https://generativelanguage.googleapis.com/v1beta` | `auth: {type: api_key, header: x-goog-api-key, value_env: GEMINI_API_KEY}` |
| Vertex AI | `flavor: vertex`, `project`, `region` (`global` by default) | `auth: {type: google}` |

The shipped config has `gemini` (on once `GEMINI_API_KEY` is set) and `vertex-gemini-native` (off until
`MERITORDER_VERTEX_GEMINI_NATIVE=true`; the OpenAI-compatible `vertex-gemini` stays the default). A route's model is
Gemini's id (`gemini-4-carbon`). Prices come from LiteLLM (`gemini/…`, `vertex_ai/…`).

| Chat Completions | Gemini |
|---|---|
| `system` / `developer` messages | `systemInstruction` |
| `user` / `assistant` messages | `contents` with roles `user` / `model`; consecutive turns of one role merged |
| images, audio, files (`data:` URLs) | `inlineData`; image URLs become `fileData` |
| `tools`, `tool_choice` | `functionDeclarations` (`parametersJsonSchema`), `toolConfig.functionCallingConfig` |
| `tool_calls`, `tool` messages | `functionCall` and `functionResponse` parts, matched by id |
| `max_tokens`, `temperature`, `top_p`, `stop`, `seed`, penalties | `generationConfig` |
| `response_format` | `responseMimeType: application/json` and `responseJsonSchema` |
| `reasoning_effort` | `thinkingConfig.thinkingLevel`, fitted to each model's levels; Gemini 2.5 gets a `thinkingBudget`. Thought summaries are always requested (`includeThoughts`) |

Replies come back as Chat Completions: thought summaries as `reasoning_content`, thinking counted as output and as
`reasoning_tokens`, cached tokens from `cachedContentTokenCount`.

| Gemini says | The gateway sees |
|---|---|
| `STOP`, `MAX_TOKENS` | `stop` (or `tool_calls`), `length` |
| `promptFeedback.blockReason`, `SAFETY`, `RECITATION`, `PROHIBITED_CONTENT`, `BLOCKLIST`, `SPII`, … | `content_filter` with a `refusal`; `auto` retries on another model |
| `MALFORMED_FUNCTION_CALL`, `MALFORMED_RESPONSE` | 502: the next source |
| `MISSING_THOUGHT_SIGNATURE` | 400, returned to the client |
| `PUP_LIMITED_DISABLED` | 403: the next backend |
| 429 (`RESOURCE_EXHAUSTED`), 503 (`UNAVAILABLE`) | Capacity: move on, and skip that model there for a while (after a 429, Google's `retryDelay`) |

**Thought signatures.** Gemini 3 and later return one with each step's first function call and reject a turn without
it. It rides on the tool call as `extra_content.google.thought_signature` (Google's own convention; an OpenRouter
`reasoning_details` signature works too). A call with none is sent with Google's documented bypass value, so the
request still works and the model reasons afresh.

## Building blocks

| Need | What Merit Order uses |
|---|---|
| API prices, context windows, output limits | OpenRouter's catalog and LiteLLM's price list, as data, every 15 minutes; checked against providers' bills |
| GPU prices | SkyPilot's catalog, checked against AWS, Google Cloud and Azure bills by instance tag; a configured price per Kubernetes node type |
| GPU provisioning | SkyPilot, one cluster per replica with a dead-man lease (decision 56); KServe or llm-d over plain HTTP |
| Inference engines | vLLM (prefix caching, priority scheduling); SGLang |
| Replica routing | The gateway (replica affinity), KServe's Service, or llm-d's endpoint picker |
| Task classifier | Rules, plus an opt-in learned router in pure Python (decision 44) with opt-in judged labels (decision 52) |
| Quality scores | Epoch AI by default, or Artificial Analysis, daily; `meritorder eval` checks them on your work ([evals](../guides/evals.md)) |
| Compression | Deterministic rules; LLMLingua-2 (llmlingua 0.2.2) in `meritorder compressor` |
| Web, telemetry, UI | FastAPI, Prometheus, OpenTelemetry; React + Mantine |
