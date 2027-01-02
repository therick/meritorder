# Request flow

What happens to one request, from the harness to the ledger, and how the gateway handles streams, API formats,
stored Responses, WebSockets and batches.

## One request, start to finish

One turn of a pi session with `model="auto"` (`meritorder setup pi` points pi at the Chat Completions API):

```mermaid
sequenceDiagram
    autonumber
    participant H as Harness (pi)
    participant G as Gateway
    participant R as Redis
    participant B as Chosen backend
    participant P as Postgres

    H->>G: POST /v1/chat/completions (key, X-Session-Id, model=auto, full history)
    G->>G: Authenticate (in-process cache 60 s), estimate tokens
    G->>R: One round trip: budgets, rate limits, session cap, GPU load, session state
    alt New task, compacted history, or outgrew its model
        G->>G: Classify, set the quality floor, pick candidates that fit
    else Mid-task and it still fits
        G->>G: Keep the session's model
    end
    G->>G: Score backends: rebuild + turns x per-turn cost, cost limit
    opt Response cache on
        G->>R: Seen before? A hit is answered here
    end
    G->>G: Compress tool results, translate, add cache markers, effort, output limit
    G->>B: Forward (on failure, the next backend or model)
    B-->>G: First content
    G->>R: Save the session's routing state
    B-->>G: Stream tokens and usage
    G-->>H: Stream tokens in the harness's format
    G-)P: Ledger row: cost, baseline, savings by cause
    G-)R: Spend counters, live feed
```

**Failover.** On 5xx, 408, 429, a timeout, or 401/402/403/404, the request goes to the next backend. With `auto`, a
refusal or "prompt too long" goes to the next model (with a bigger window). The full decision, rule by rule, is in
[how it decides](how-it-decides.md).

## While a stream hasn't started

The gateway holds a stream back until its first content (text, reasoning or a tool call). A failure before then (an
error after the `200`, a stream that ends empty) goes to the next backend, and the client never sees it. A reasoning
model can send nothing for over a minute, and many proxies close a connection after 60 idle seconds, so the wait is
limited:

| Setting | Default | What it does |
|---|---|---|
| `routing.stream_commit_seconds` | 10 | After this long with no content, the gateway commits: the client gets the headers, what came so far and a keepalive. Later failures can't fail over; they're reported in the stream in the client's format and recorded. `null` waits for content |
| `routing.stream_keepalive_seconds` | 15 | Whenever the client has had nothing for this long, it gets a keepalive: an SSE comment (`: keepalive`), or `ping` on `/v1/messages` once the message started. Counted from the last bytes the client got. `null` sends none |
| `first_byte_timeout_seconds` (per backend) | 120; off for self-hosted | A backend that answers `200` and then sends nothing is given up on |

A refusal after the commit is passed on, not retried. Time to first token counts to the first content, not the commit
([decision 91](../decisions/091-stream-committed-after-short-wait.md)).

**A stream that stops without its end event** (`finish_reason`, `[DONE]`, `message_stop`, `response.completed`,
Gemini's `finishReason`) was cut off. Before content, it fails over like any failure. After content, the client gets
what came and then an error in its API's format, never a made-up stop reason. The ledger records 502 with the cost
estimated ([estimated rows](../guides/reporting.md#estimated-rows)); a stored response is kept as `failed`. A failed
attempt the provider will bill gets its own ledger row, tagged `usage: estimated`.

## Hot-path budget

The gateway adds **single-digit milliseconds** before the first byte goes upstream (measured numbers:
[deployment](../guides/deployment.md#performance-and-scaling)). Everything is in memory or one Redis round trip:

| Step | Reads from |
|---|---|
| Key validation | In-process cache (60 s), Postgres on miss |
| Rate limit, budget, session | One Redis pipeline (a missing spend counter is seeded from the ledger) |
| GPU state and headroom | Published to Redis by the controller; each gateway reloads deployment state every 5 s |
| Token estimate | One in-memory pass (sampled above 256K characters, about 5 ms for 4 MB), corrected per model |
| Classifier | Rules, only on new sessions and task boundaries |
| Learned router (opt-in) | In memory, about 0.4 ms at the p99 on a long agent prompt |
| Judged labels (opt-in) | At the team's sample rate (1%), replayed and judged after the response, in the background |
| Compression | Rules in memory; model-based waits at most the team's `deadline_ms` (1,000) for a new result, line picking at most its own (5,000) |

Writes to Postgres (ledger, usage) are **async** and never block the response.

## What the harness sees

The same API it already speaks. Response headers say what happened:

```http
x-meritorder-model: qwen3-coder-next          # the model that answered
x-meritorder-backend: gpu-qwen-coder          # where it ran
x-meritorder-floor: coding:3                  # the classifier's floor (auto)
x-meritorder-session: 3f9c…                   # the session it was counted under
x-meritorder-request-id: 6b1e…                # find it in the ledger
x-meritorder-cost-usd: 0.000400               # non-streaming responses: cost,
x-meritorder-baseline-usd: 0.031000           #   cost without Merit Order,
x-meritorder-savings-usd: 0.030600            #   and the difference
x-meritorder-max-tokens: 128000               # the reply's output allowance
x-meritorder-max-tokens-source: model         #   and where it came from
x-meritorder-failed-over: openai/gpt-6.1-terra 429   # only when a source failed first
x-meritorder-refused-by: claude-opus          # only when a model refused and another answered
x-meritorder-substituted-for: qwen3-coder     # only when a named model couldn't run (opt-in)
x-meritorder-upgraded-from: claude-sonnet-4-5 # only when the current version of that model answered
x-meritorder-queued: 1                        # only when it waited in a full GPU deployment's queue
x-meritorder-dropped-tools: web_search        # hosted or server tools this backend went without
```

`failed-over` and `refused-by` list every source or model tried first, comma separated. A request refused for a budget
or the session cap (429) carries `x-meritorder-limit: budget`; a rate limit carries `retry-after` instead.

## A chained Responses API turn (stored mode)

With a team's stored mode on ([stateful APIs](../guides/caching-and-sessions.md#stateful-apis), decision 51), a
Responses client sends only its new input with `previous_response_id`. **This is where the gateway holds conversation
content**: sealed in Postgres for the team's retention. The turn is rebuilt into a stateless request first, so the
pipeline above runs unchanged.

```mermaid
sequenceDiagram
    autonumber
    participant C as Client (OpenAI SDK)
    participant G as Gateway
    participant P as Postgres
    participant B as Chosen backend

    C->>G: POST /v1/responses, previous_response_id=resp_2, new input
    G->>P: Load the chain (owner, team and retention checked)
    G->>G: Open each (AES-GCM), rebuild the whole conversation
    G->>G: The usual turn: budgets, session, level, route, compression
    alt Same OpenAI backend and model that stored resp_2
        G->>B: OpenAI's own previous_response_id + the new input
    else Another provider, model, or a failover
        G->>B: The whole rebuilt conversation
    end
    B-->>G: Reply
    G->>P: resp_3 sealed, before the client sees the end
    G-->>C: resp_3 (streamed or not)
```

The client's input is stored before compression, so every turn rebuilds the same history. A stream is kept just before
`response.completed` goes out. If keeping fails, the client still gets the answer and
`meritorder_stored_responses_total{event="failed"}` counts it. `conversation` works the same way. `background: true`
answers at once with `queued`; the client polls `GET /v1/responses/{id}`.

| What | Where | Until |
|---|---|---|
| Each stored response and its input | Postgres (`stored_responses`), sealed with `MERITORDER_RESPONSES_KEY` | `retention_days` after the chain's last turn, or deletion |
| Conversations and their items | Postgres (`stored_conversations`, `conversation_items`), sealed | `retention_days` after the last change, or deletion |
| Owner, chain, status, provider ids, sizes | The same rows, in the clear | With them |
| A provider's copy (`responses_store` backends) | The provider (OpenAI: at least 30 days) | Deleted there when the gateway deletes its own |

## A Responses API turn over WebSocket

Codex CLI keeps one WebSocket open to `/v1/responses`
([transport](../guides/caching-and-sessions.md#the-websocket-transport), decision 54) and from its second turn sends only
new items. Without stored mode, the gateway holds the conversation in memory for that connection only.

```mermaid
sequenceDiagram
    autonumber
    participant C as Client (Codex CLI)
    participant G as Gateway
    participant B as Chosen backend

    C->>G: GET /v1/responses, Upgrade: websocket, Authorization (401 if bad)
    C->>G: response.create, generate: false, whole history (warm-up)
    G-->>C: response.created, response.completed (no backend, no ledger row)
    C->>G: response.create, previous_response_id=resp_1, new items
    G->>G: Key checked again, conversation rebuilt, the usual turn
    G->>B: The whole conversation over HTTP, in the backend's format
    B-->>G: Stream
    G-->>C: Responses API events
    G-)G: Ledger row
```

A `previous_response_id` that isn't this connection's latest gets `previous_response_not_found`, and Codex resends
everything. Closing the connection drops what it held and stops a running turn (ledger status 499).

## A live transcription session

An app streams audio to `/v1/realtime?intent=transcription` and gets each turn's text back while it speaks. The gateway
detects turns, routes the session like any media request (a GPU with room first), writes a ledger row every minute, and
keeps the client's socket when the backend changes: if a spot GPU is taken back, it replays every untranscribed turn to
the next backend. No text is kept. The full guide: [speech and HIPAA](../guides/speech-and-hipaa.md).

## Responses API tools on any backend

A Responses turn becomes Chat Completions inside the gateway, so it can go to any backend. Function tools carry over as
they are. The other kinds Codex CLI sends are translated both ways (decision 57):

| Responses tool | Sent to a Chat Completions or Claude backend as | Comes back as |
|---|---|---|
| `custom` (e.g. `apply_patch` with its grammar) | A function with one string argument, `input` | `custom_tool_call`, streamed as `response.custom_tool_call_input.delta` |
| `namespace` (MCP servers, `collaboration`) | One function per tool, named `namespace__name` | `function_call` with its `namespace` |
| `tool_search` (`execution: "client"`) | A function with the same parameters; found tools join the request | `tool_search_call` |
| `local_shell` | A function taking the exec action | `local_shell_call` |
| `additional_tools` input items | Merged into the tools | As above |
| Hosted (`web_search`, `file_search`, …) | Claude (not on Bedrock): its own web search tool. `api: responses` backends: the ones the route prices (`price.hosted_tool_per_1k`), with `max_tool_calls: 50`. Else left out and named in `x-meritorder-dropped-tools` | Text (Claude), or their own items |

History converts the same way, byte-identical every turn so the prompt cache reads the prefix. A tool output's images
follow the turn's tool results as a user message. A backend with `api: responses` gets the tools and items as sent.
Over WebSocket there are no headers: the log says which tool was left out.

## Translating between API formats

When client and backend speak the same API, the request passes through untouched. When they don't, the gateway converts
the request and the reply (`formats/`). Tests check every direction against the official `openai` and `anthropic`
Python SDKs (`tests/test_api_fidelity.py`). Nothing is dropped silently: content crosses in the other API's form, or the
request gets a 400 that says why.

**Shapes are checked at the door.** Before routing, each field is checked for its type (`messages` entries are objects,
`max_tokens` is a whole number, …). The first wrong one gets a 400 naming it (`'messages[1].content[0]' must be an
object (a content part), not null`), in the client's error format.

| Content | Anthropic client → OpenAI-format backend | OpenAI client → Claude backend |
|---|---|---|
| PDF | `document` → `file` part (base64 as a data URL, a URL as is) | `file` → `document`; `filename` becomes `title` |
| File the other side can't open | Files API `source.type: file`: 400 | `file_id`, or not PDF or text: 400 |
| File to Gemini (`api: gemini`) | URL → `fileData`, base64 → `inlineData` | Same; `file_id`: 400 |
| `input_image` by `file_id` | | Only `api: responses` backends; elsewhere 400 |
| `search_result` blocks | Text in place (title, source, passage) | |
| Unknown block types | 400 naming the type (`tool_reference` becomes text) | |
| Structured output | `output_config.format` → `response_format: json_schema`, `strict` only for schemas strict mode takes | `json_schema` → `output_config.format` when Claude takes the schema, else an instruction in the system prompt |
| `n` above 1 | | 400 on Claude, `api: gemini` and `api: responses`; `auto` routes it elsewhere |
| Tool history without `tools` | | Calls and results go as text |
| Responses `input_file` | | A `file` part, so a document to Claude |
| Images in a tool result | Follow the tool messages as a user message | Image blocks in the `tool_result` |
| System prompt in blocks | Joined with a blank line (kept apart on Claude via OpenRouter) | Text blocks |
| `cache_control` on a block | Kept on Claude via OpenRouter, else left out | Kept on text parts |
| Server tools (web search, bash…) | Left out, named in `x-meritorder-dropped-tools` | |
| Forced tool choice | `any` → `"required"`, a named tool → that function | `"required"` → `{"type": "any"}`; becomes `auto` plus an instruction on models that refuse forced choice |
| Thinking | Dropped: Chat Completions can't carry a signed block | |

<details><summary>Structured output and forced tool choice in detail</summary>

- **To OpenAI-format backends**, `strict: true` is set only when the schema is one OpenAI's strict mode is documented
  to take: an object root, only its listed keywords and formats, every object closed with `additionalProperties:
  false` and every property required, within its limits. Any other schema goes without `strict`, rather than a 400. On
  `api: gemini` it becomes `responseJsonSchema`; on `api: responses`, `text.format`. An Anthropic client's
  `output_format` to a Claude backend is sent as `output_config.format`.
- **To Claude**, an object with no `additionalProperties` is closed (Claude requires `false`), and `$schema`, `$id`
  and `$comment` are dropped. A schema Claude refuses (its "JSON Schema limitations": `oneOf`, `not`, numeric and
  length limits, `maxItems`, open objects, recursion, external `$ref`, more than 24 optional or 16 union-typed
  parameters) is asked for in words at the end of the system prompt instead. So is `json_object` or a schema-less
  `json_schema`: an instruction, not a guarantee. A Responses `text.format` is carried the same way. Which models give
  structured output: [routing](../guides/routing.md#requests-for-structured-output).
- **Forced tool choice.** Claude Opus and Sonnet 5.5 and 5.6, Fable 5.1 and 5.2 and Mythos 5.1 and 5.2 refuse a forced choice,
  as does any model with manual (`enabled`) thinking. There the choice becomes `auto` plus a line in the system prompt
  saying which tool to call, as Anthropic suggests. Opus 5 and Haiku 5.5 take it. `parallel_tool_calls: false` and
  `disable_parallel_tool_use` map to each other.

</details>

A `/v1/responses` client gets no `reasoning` items from a Claude or Chat Completions backend;
`usage.output_tokens_details.reasoning_tokens` says how much the model thought. Reasoning items a client sends are left
out for those backends.

| Reply | Claude backend, OpenAI client | OpenAI-format backend, Anthropic client | Chat backend, Responses client |
|---|---|---|---|
| Stop reason | `refusal` → `content_filter`, `tool_use` → `tool_calls`, `schema_enforcement_failed` → `length` | `tool_use` whenever tools were called; `refusal` → text with `stop_reason: refusal` | `content_filter`, `length` → `incomplete` |
| Refusal | | | A `refusal` content part |
| Usage | `thinking_tokens` → `reasoning_tokens` | | `cached_tokens`, `cache_write_tokens`, `reasoning_tokens` |
| Error in the stream | Error chunk, then `[DONE]` | `error` event ends the stream | `error`, then `response.failed` |

- **Long non-streaming requests** are read from the provider as a stream and assembled, with `logprobs`,
  `annotations`, `audio` and provider fields kept.
- **Parallel tool calls on one index.** A chunk with a new `id` on an index that already has a call starts another call.
- **The gateway's own body keys** (`_meritorder_…`) are removed from every body a client sends: HTTP, WebSocket and
  batch lines.
- **Claude across platforms.** Failover can move a session between Anthropic's API, Bedrock and Vertex AI. Thinking
  blocks go back as they came; a block the new account can't read is dropped by the API without error. Blocks from
  Sonnet 5.5, Haiku 5.5, Fable 5.2 and Mythos 5.2 work only in the account that made them. Bedrock's
  `bedrock-mantle` accepts the top-level `cache_control` marker; on `bedrock-runtime`, which doesn't, the gateway puts it
  on the last block instead.
- **`/v1/messages/count_tokens`** refuses an unconfigured model (404); `auto` counts for the team's models, and the
  prompt goes only to a backend the [data policy](../guides/security.md) allows, else the gateway estimates.

OCR, speech, images and rerank are routed like embeddings and priced in their own units
([media endpoints](../guides/routing.md#media-endpoints)).

## Batches: work that can wait

Every provider charges about half for requests that can wait up to 24 hours, and a running GPU does them for almost
nothing while it has room. Clients send batches the way they would to the provider. Merit Order routes each request on
its own, splits the batch across providers and GPUs, and joins the results.

| Client | Endpoints |
|---|---|
| OpenAI SDK (Batch API) | `POST/GET /v1/files`, `GET /v1/files/{id}`, `GET /v1/files/{id}/content`, `DELETE /v1/files/{id}`; `POST/GET /v1/batches`, `GET /v1/batches/{id}`, `POST /v1/batches/{id}/cancel`. Lines call `/v1/chat/completions`, `/v1/responses` or `/v1/embeddings` |
| Anthropic SDK (Message Batches) | `POST/GET /v1/messages/batches`, `GET .../{id}`, `POST .../{id}/cancel`, `GET .../{id}/results`, `DELETE .../{id}` |
| CLI | `meritorder batch submit FILE [--endpoint URL] [--watch]`, `watch ID`, `list`, `results ID [--out FILE] [--errors-only]`, `cancel ID`, `job ID --adopt BATCH_ID` or `--fail`, `storage` (admins) |

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key="mo-...")
upload = client.files.create(file=open("requests.jsonl", "rb"), purpose="batch")
batch = client.batches.create(input_file_id=upload.id, endpoint="/v1/chat/completions", completion_window="24h")
print(batch.meritorder)  # estimated cost, reserved, per-provider counts
```

A batch takes at most 50,000 requests through the OpenAI endpoints and 100,000 through Anthropic's
(`batches.max_requests`), from a file of at most 200 MB (`batches.max_file_mb`); more gets a 400 before routing. Planning
runs in a thread and yields often, so a large batch never stalls the gateway. Batch objects carry a `meritorder` field
(estimated cost, reservation, actual cost and savings, requests per provider or GPU); the create response also has
`x-meritorder-estimated-cost-usd`. `X-Route-Floor`, `X-Route-Hint`, `X-MeritOrder-Tags` and the data policy headers on
the create call apply to every line.

```mermaid
sequenceDiagram
    autonumber
    participant C as Client (SDK)
    participant G as Gateway
    participant P as Postgres or bucket
    participant A as Provider batch APIs
    participant W as Worker
    participant V as Running GPU

    C->>G: POST /v1/files (JSONL), held sealed
    C->>G: POST /v1/batches
    G->>G: Route each request, group into jobs
    G->>G: Reserve the estimate against budgets
    G->>A: Submit each provider job
    G->>P: GPU work, sealed, with each request's fallback
    G-->>C: Batch object (in_progress)
    loop Until every job ends (1 minute, doubling to 30)
        W->>A: Poll the job
    end
    loop While the GPU has room below the knee
        W->>V: Requests at vLLM priority 20
    end
    W->>A: GPU work not run in 12 hours goes to its fallback
    W->>P: One ledger row per request (service_tier batch)
    C->>G: GET the results
    G-->>C: JSONL in the client's format
```

### Routing a batch

Each request is routed like a live one, except that only routes with a batch API (or a running GPU with room) qualify,
provider routes are priced at batch prices, GPU routes at their shadow price, there's no session to keep warm and speed
doesn't count. Team policies, the per-request cost limit and cost per success apply; rate limits and the session cap
don't. No cache markers are added. The learned router levels batch requests but learns nothing from them
([routing](../guides/routing.md#batches)).

A request nothing allows is refused on its own, in the error file; a batch where none can go is refused outright.
Requests group into jobs per backend, and per model where the provider takes one model a job. A group below a
provider's minimum (Bedrock's 100 records), or a job a provider refuses, moves to its requests' next routes once.

| Backend | One job holds | Embeddings | Discount | Needs |
|---|---|---|---|---|
| `api.anthropic.com` | 100,000 requests or 256 MB, any models | no | half | nothing more |
| `api.openai.com` | one model, 50,000 requests, 200 MB | yes | half | nothing more |
| `*.openai.azure.com` (v1 API) | one deployment, 100,000 requests, 200 MB | no | half | a Global- or Data-Zone-Batch deployment in `batch_model` |
| `api.mistral.ai` | one model, 1,000,000 requests, 512 MB | yes | half | nothing more |
| `api.moonshot.ai` | one model, 100 MB, `1d` window | no | 40% | nothing more (sampling options are left out) |
| `api.x.ai` | any models | no | 20% for listed Grok models | `price.batch` for others |
| `openrouter.ai` | one model, 200 MB | yes | about half | a model with a batch variant |
| The Gemini API (`api: gemini`) | one model, 2 GB | yes | half | nothing more |
| Bedrock | one model, 100 to 100,000 records, 1 GB | no | half | `batch.bucket: s3://...`, `batch.role_arn`, SigV4, maybe `batch_model` |
| Vertex AI (Claude, or Gemini with `api: gemini`) | one model, 200,000 requests, 1 GB | no | half | `batch.bucket: gs://...`; Claude: `batch.region` |
| Self-hosted GPU (vLLM) | any number | no | its shadow price | running, `max_concurrency`, `MERITORDER_BATCH_KEY` |
| Mock backends | anything | yes | half | nothing |

`batch.max_requests`, `max_bytes` and `min_requests` override a backend's limits; `batch.discount` sets the discount
when the price list has no batch price. DeepSeek, Z.ai, MiniMax and Foundry's Claude have no batch API and are skipped.

### Batch work on your GPUs

A running GPU is paid by the hour, so a request that can wait costs it almost nothing while it has room
([how it decides](how-it-decides.md#which-backend-gpu-or-api)). Batch requests are priced at a deployment's shadow
price: 2% of the route's price below the knee (`routing.shadow_knee`, 60%), rising as it fills, so a GPU with room beats
the providers' half price. Each request keeps its next provider batch route as a fallback (never Bedrock, which needs
100 requests a job). The gateway holds the requests sealed, and the worker runs them:

- **Only in the headroom**, up to the knee of `max_concurrency` × replicas, counting live traffic. A deployment without
  `max_concurrency` takes none. Live routing doesn't count batch work as load.
- **Live traffic first**: vLLM `priority: 20` (`batches.gpu.priority`), after free upgrades (10) and live requests (0).
- **Handed on before the deadline.** After `batches.gpu.handoff_hours` (12), or when the deployment stops, drains or
  leaves the config, or the GPU refuses a request or fails it twice, the request goes to its fallback, once, under the
  worker's lease. A handed-on job is canceled at the batch's deadline (OpenRouter has no cancel, so it's never a
  fallback). With no fallback, a request waits until the deadline, then expires (504).
- **No GPU starts for it.** The controller sizes GPUs on live demand only (decision 49).

```mermaid
flowchart TD
    held["Held, sealed, with its fallback"] --> past{"24-hour deadline passed?"}
    past -- "yes" --> exp["Expired (504), no cost"]
    past -- "no" --> late{"Deployment gone or<br/>12 hours passed?"}
    late -- "yes, with a fallback" --> hand["Handed to the fallback's<br/>batch API"]
    late -- "no" --> room{"Room below the knee?"}
    room -- "no, ask again in 15 s" --> past
    room -- "yes" --> run["vLLM at priority 20"]
    run -- "answer" --> settle["Result sealed, ledger row"]
    run -- "5xx, 408, 429 or timeout, first time" --> past
    run -- "other error, or failed twice" --> fb{"Has a fallback?"}
    fb -- "yes" --> hand
    fb -- "no" --> err["Errored"]
```

A GPU request settles as soon as it runs, priced by the GPU time its tokens took. Budgets reserve the fallback's
estimate, in case it ends up there.

### Prices and spend

A route's batch price is the live list's (LiteLLM's `*_batches` prices), else the standard price less the provider's
discount (`batch.discount`), or a `price.batch` on the route.

- **Reserved when submitted.** The estimate must fit every budget (organization, team, person), counting other running
  batches, or the batch gets a 429 naming the budget. The estimate joins the month's spend counters.
- **Settled from the results.** One ledger row per request (`service_tier: batch`, `batch_id`) at the submitted batch
  price. Failed, canceled (499) and expired (504) requests get a row with no cost. The rest of the reservation is
  released when the batch ends.
- **Savings.** The batch discount is its own cause (`savings_batch`); on a GPU, what it took off the batch price is
  `savings_self_hosting`.

### What the gateway holds, and for how long

| What | Where | Until |
|---|---|---|
| An OpenAI-style upload | Postgres (`batch_file_chunks`) or `batches.storage.bucket`; AES-GCM in 4 MB pieces, `MERITORDER_BATCH_KEY` | Handed on, or `batches.retention_days` (7) if unused |
| Anthropic-style requests | Nowhere: straight to the providers | |
| Requests for a GPU, with fallbacks | Postgres (`batch_blobs`) or the bucket (`held/`), sealed | Run or handed on |
| Results of GPU requests | The same place, sealed | `retention_days` after the batch ends |
| Each request's routing (no content) | Postgres (`batch_lines`) | As long as the batch's record |
| Results from providers | At the providers, or the backend's bucket | `retention_days` after the batch ends, then deleted (Azure: 14 days at least; xAI has no delete) |

Without `MERITORDER_BATCH_KEY`, a gateway on Postgres refuses uploads (503) and sends no work to GPUs. Deleting a batch's
output (or `DELETE /v1/messages/batches/{id}`) deletes its results at the providers at once. A batch belongs to its
maker: others get 404; admins can see and cancel it, not read it. `batches.storage.bucket` (S3, Cloud Storage or Azure
Blob) is signed with the credentials of `batches.storage.backend`, else the first backend that signs in to that cloud.

**Rotating the key.** Put the new key in `MERITORDER_BATCH_KEY` and the old in `MERITORDER_BATCH_KEY_PREVIOUS` on every
gateway and worker. The old key is read for `batches.key_grace_days` (retention plus two days). Reports → Batches and
`meritorder batch storage` show what still needs it.

### The worker

- **Leases.** Jobs are claimed with `FOR UPDATE SKIP LOCKED` and a 15-minute lease renewed every 5 minutes, so workers
  share them and a dead worker's jobs move on.
- **Polling.** First check after `batches.poll_seconds` (60), doubling to `max_poll_seconds` (1,800). Errors back off
  the same way and alert after five in a row. A provider has 20 minutes to accept a job.
- **Settling.** Results are read in chunks of 500, each in one transaction with its ledger rows, so a restart resumes.
  Results that can't be read 24 hours after the job ended fail at no cost, with an alert that the provider's bill for
  that job isn't in the ledger.
- **Metrics.** `meritorder_batch_requests_total`, `_tokens_total`, `_cost_usd_total`, `_savings_usd_total`,
  `_handoffs_total` and more on `MERITORDER_WORKER_METRICS_PORT` (9464). Each request is counted once, only there.

**Jobs the gateway never heard back about** (decision 108). Each job is written as "submitting" before the provider is
asked, and its id tags the provider's job. After an unclear answer (a timeout, a dropped connection, 408, 502, 504,
Cloudflare's 520 to 524), the gateway looks the job up by tag. Until it's found, its requests aren't sent elsewhere, so
nothing runs twice. One not found an hour after submission fails at no cost, with an alert. Anthropic's and
OpenRouter's batches take no tag, so their `custom_id`s carry the job id (`bj_…-r0`). When a match is ambiguous, an
alert names the candidates, and you decide:

```bash
meritorder batch job bj_… --adopt msgbatch_…   # follow this batch as the job's (its results are still checked)
meritorder batch job bj_… --fail               # give up: the job's requests fail at the worker's next pass
```

> [!WARNING]
> **Upgrading to schema migration 31.** A unique index on backend and provider id stops two jobs following one provider
> job. If your database already has such a pair, migration 31 stops with "could not create unique index", naming the
> backend and provider id. Decide which job owns it (its results' `custom_id`s, or creation times), clear the other with
> `UPDATE batch_jobs SET provider_id = NULL, status = 'submitting' WHERE id = '<the other job>'`, and run
> `meritorder migrate` again. The worker then looks that job up like any unconfirmed one.

Batch statuses follow OpenAI's: `in_progress`, `cancelling`, `finalizing`, then `completed`, `cancelled`, `expired` or
`failed`. What ran before a cancel or expiry is kept and billed. Anthropic's `processing_status` is `in_progress`,
`canceling` or `ended`. OpenRouter has no cancel: a canceled batch there runs to its end.

### Configuration

```yaml
batches:
  retention_days: 7               # then results at providers, in buckets and held for GPUs are deleted
  max_file_mb: 200                # max_requests: 50,000 (OpenAI endpoints) or 100,000 (Anthropic's) by default
  key_env: MERITORDER_BATCH_KEY   # or key_file
  previous_key_env: MERITORDER_BATCH_KEY_PREVIOUS
  key_grace_days: 9               # default: retention_days + 2
  poll_seconds: 60
  max_poll_seconds: 1800
  storage:                        # leave out to hold uploads and GPU work in Postgres
    bucket: s3://my-bucket/meritorder   # or gs://..., or https://<account>.blob.core.windows.net/<container>/<prefix>
    backend: bedrock              # whose credentials sign its requests
  gpu: {enabled: true, handoff_hours: 12, priority: 20}
backends:
  bedrock:
    batch: {bucket: s3://my-bucket/meritorder, role_arn: arn:aws:iam::123456789012:role/bedrock-batch}
  vertex:
    batch: {bucket: gs://my-bucket/meritorder, region: us-east5}
```

`batch: {enabled: false}` takes a backend out of batches; `batch.api` names its batch API where the address doesn't.
Reports → Batches lists every batch; Reports → Bills matches the providers' batch-tier lines.

<details><summary>What still needs a real account to confirm</summary>

Every provider call is tested against fakes shaped like the providers' references (read November 13, 2026). Unconfirmed:
Anthropic's results content type; OpenAI's `batch_cancelled` lines and list order; Azure's v1 `endpoint` spelling,
`expires_after.*` fields, Responses lines and timestamps; Moonshot's `24h` window, file limits, deletion and `metadata`;
Mistral's failed lines, job deletion and `created_after`; xAI's discounted models and expiry; OpenRouter's batch variant
names, expired errors and list fields; the Gemini API's output `key`, error lines, file lifetime, embeddings' token
field and `displayName` in lists; Bedrock's output layout, `recordId` rules and `bedrock-mantle` ids; Vertex AI's Claude
output lines and echoed `labels`; vLLM preempting `priority: 20` (`--scheduling-policy priority`); Azure's `x-ms-date`
with Entra and S3 regions other than the backend's (`batches.storage.region`).

Not built: Bedrock's OpenAI-compatible batch API (gpt-oss only), Vertex AI open-model batches, Azure embeddings batches,
Z.ai, DeepSeek and MiniMax (no batch API), embeddings batch work on GPUs, re-sealing held content with a new key, Gemini
batch embeddings on Vertex AI.

</details>
