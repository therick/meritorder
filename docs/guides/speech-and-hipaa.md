# Speech and HIPAA

Transcribe medical and dental patient visits live, with every word going only to services a Business Associate
Agreement (BAA) covers: your own GPU running a speech model during business hours, and a more expensive HIPAA-covered
API for the overflow, nights and failover. Spot GPUs are used only when they pay.

![A clinic app streams visit audio to Merit Order at /v1/realtime?intent=transcription. The gateway sends each turn to your own GPU running Whisper on vLLM during business hours while it has room, and to a BAA-covered API for overflow, outside hours and failover. Text comes back turn by turn.](../img/speech-hipaa-flow.svg)

What you get:

- **One endpoint** that speaks OpenAI's Realtime API in transcription mode, so OpenAI's SDKs and examples work.
- **Text per turn** while the visit goes on, with stable turn ids whichever backend transcribed them.
- **No lost audio** when a spot GPU is taken back mid-visit: the session moves, untranscribed turns are replayed.
- **No copy kept**: the gateway stores seconds and cost, never audio or text.
- **GPUs by the clock**: warm at 07:00, gone at 19:00, on spot when the math says so.

## Step 1: mark the covered backends

A backend is HIPAA-eligible only when you say so. Merit Order never infers it from the provider: coverage depends on
your account and on which services the BAA names.

```yaml
backends:
  azure-openai-baa:                         # Azure OpenAI, under your Microsoft BAA
    format: openai
    hipaa: true
    base_url: ${AZURE_OPENAI_ENDPOINT}/openai/v1
    auth: {type: api_key, header: api-key, value_env: AZURE_OPENAI_API_KEY}
  bedrock-us:                               # an existing backend
    hipaa: true                             # your AWS BAA covers this account
    batch: {hipaa: true}                    # and its batch API, in a covered bucket
```

| Setting | Meaning |
|---|---|
| `hipaa` | `true`: a BAA you signed covers this backend's account **and** the service is on the provider's HIPAA-eligible list. `false`: not covered. Unset: unknown, which is not eligible |
| `batch.hipaa` | `true`: the BAA covers the provider's batch API too (for Bedrock and Vertex AI, the batch bucket is in the covered account). Anthropic's BAA leaves its Batch API out |

Your own GPUs are no exception: they keep nothing, but the machines, disks and network under them must be covered, so
a self-hosted backend needs `hipaa: true` and the rules in [HIPAA on self-hosted GPUs](#hipaa-on-self-hosted-gpus).
Which provider pages to read: [access and budgets](access-and-budgets.md).

## Step 2: require HIPAA for the team

Put the clinic app's key on a team whose data policy requires HIPAA, so a missing header can't reach an uncovered
backend:

```yaml
teams:
  clinic-transcription:
    data_policy:
      hipaa: required                       # default: optional
      # allowed_providers: [azure_openai, bedrock]   # optional: narrow further
      # zero_retention: required
```

A request can also send `X-MeritOrder-HIPAA: required`. Headers combine with the team's policy and only tighten it: a
header saying `optional` changes nothing.

Under HIPAA:

- **Routing.** Every endpoint sends the request only to `hipaa: true` backends, and every live session's first backend
  and each failover follow the same rule. With none, the answer is `403` with a message starting `data_policy:`; when
  a covered backend is only down, a `503`.
- **No content kept by the gateway.** No response cache, no stored responses or conversations, no judged-label or
  work-label samples, no model compression or line picking. A team with `hipaa: required` that turns on the cache, stored responses or
  judged labels fails to load.
- **Tools the provider runs** (web search, code execution, hosted MCP) are refused.
- **Provider error text**, which can quote the request, is withheld from the ledger, logs and alerts.
- **Hashes are keyed.** The session fingerprint and prefix hash are keyed BLAKE2b with `MERITORDER_FEATURE_KEY`, so a
  guessed text can't be checked against them. Set that variable; otherwise the gateway makes a key and keeps it in
  Postgres. Sending your own `X-MeritOrder-Session` avoids the fingerprint altogether.
- **Batches** made under HIPAA, and everything they left at the gateway, in buckets and at providers, are deleted
  `batches.hipaa_retention_days` (1) after they end.

What the gateway never keeps, HIPAA or not: request or response text. The ledger has counts, costs, model and backend
names, tags (don't put PHI in `X-MeritOrder-Tags`) and the routing reason. Full rules: [access and budgets](access-and-budgets.md).

## Step 3: transcribe

### Live: a visit as it's spoken

Connect to `wss://<gateway>/v1/realtime?intent=transcription` with the team's key. The protocol is OpenAI's Realtime
API in transcription mode: send 24 kHz mono PCM16, get each turn's text back.

```python
# pip install websockets
import asyncio, base64, json, os, wave
import websockets

GATEWAY = os.environ["GATEWAY_URL"].replace("https://", "wss://").replace("http://", "ws://")
KEY = os.environ["API_KEY"]                                # the clinic team's key

async def transcribe(path: str, visit_id: str):
    url = f"{GATEWAY}/v1/realtime?intent=transcription"
    headers = {"Authorization": f"Bearer {KEY}", "X-MeritOrder-Session": visit_id}
    async with websockets.connect(url, additional_headers=headers) as ws:
        await ws.send(json.dumps({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
            "format": {"type": "audio/pcm", "rate": 24000},
            "transcription": {"model": "transcription", "language": "en", "domain": "medical"},
            "turn_detection": {"type": "server_vad", "silence_duration_ms": 500}}}}}))

        async def send_audio():
            with wave.open(path) as w:                       # 24 kHz, mono, 16-bit
                while frames := w.readframes(2400):          # 100 ms at a time
                    await ws.send(json.dumps({"type": "input_audio_buffer.append",
                                              "audio": base64.b64encode(frames).decode()}))
                    await asyncio.sleep(0.1)                 # as if live

        sender = asyncio.create_task(send_audio())
        async for raw in ws:
            event = json.loads(raw)
            match event["type"]:
                case "conversation.item.input_audio_transcription.completed":
                    print(event["item_id"], event["transcript"])
                case "meritorder.transcription.backend":
                    print("backend:", event["backend"], event["reason"])
                case "meritorder.transcription.gap":
                    print("may be missing:", event["audio_start_ms"], "to", event["audio_end_ms"], "ms")
                case "error":
                    print("error:", event["error"])

asyncio.run(transcribe("visit.wav", "visit-2026-12-15-0001"))
```

- **The session.** `X-MeritOrder-Session` names it (the ledger's `session_id`); reconnecting with the same one keeps
  its rows and `max_session_usd` together. A bad key, a spent budget or a missing `intent` is refused at the handshake
  (401, 429, 400). The beta `transcription_session.update` shape works too.
- **Settings.** `transcription` takes `model` (or `transcription`, the default: every model that takes live sessions),
  `language`, `prompt`, `keywords`, `diarization`, `domain: "medical"` and `provider_options`. Anything no route of
  the model offers is refused by name in an `error` event.
- **Turns.** With `server_vad` (the default) the gateway finds the turns itself (`threshold` 0.5, `prefix_padding_ms`
  300, `silence_duration_ms` 500). With `turn_detection: null` your app commits each turn
  (`input_audio_buffer.commit`).
- **Text** comes as `conversation.item.input_audio_transcription.delta` events, then `.completed` with the turn's
  `transcript`. With `diarization`, `.segment` events give each speaker.

<details>
<summary>Protocol reference: every event and option</summary>

- **Connect** with `Authorization: Bearer <key>`, or OpenAI's browser form, the subprotocol
  `openai-insecure-api-key.<key>`. Speech-to-speech sessions aren't served. Turn ids (`item_...`) are the gateway's,
  the same whichever backend transcribes them.
- **Configure** with `session.update` (`session.type: "transcription"`, `audio.input.format` `audio/pcm` at 24000,
  `audio.input.transcription`, `audio.input.turn_detection`) or the beta `transcription_session.update`
  (`input_audio_format: "pcm16"`, `input_audio_transcription`, `turn_detection`). The answer comes in the same shape
  (`session.updated` or `transcription_session.updated`). `language` also takes one `languages[]`;
  `provider_options` passes the provider's own fields (Transcribe Medical's `specialty`, `type` or `vocabulary-name`,
  OpenAI's `delay`, Deepgram's query parameters). Refused by name: another format than 24 kHz PCM16, noise reduction,
  `semantic_vad`, `include` (logprobs).
- **Audio:** `input_audio_buffer.append` (`audio`: base64 PCM16, mono, 24 kHz, little-endian). With `server_vad` you
  get `input_audio_buffer.speech_started` (`audio_start_ms`, `item_id`), `.speech_stopped` (`audio_end_ms`) and
  `.committed` (`previous_item_id`, `item_id`). A frame counts as speech when its level is above `threshold` times 4%
  of full scale. With `turn_detection: null`, `input_audio_buffer.commit` ends a turn (an empty one gets
  `input_audio_buffer_commit_empty`) and `input_audio_buffer.clear` drops the turn being heard.
- **Text:** `conversation.item.input_audio_transcription.delta` (`item_id`, `content_index`, `delta`), then
  `.completed` (`transcript`, `usage: {"type": "duration", "seconds"}`) or `.failed`. With `diarization`, `.segment`
  events carry `speaker`, `start` and `end` (seconds into the turn). Every event has an `event_id`; errors are
  OpenAI's `error` event.
- **The gateway's own events:** `meritorder.transcription.backend` (which backend now, and why),
  `meritorder.transcription.gap` (a turn's audio that couldn't be replayed, with its time range) and
  `meritorder.transcription.stopping` (the gateway is shutting down; reconnect and resend from the time given).
- **Limits:** a session that reaches `session_cost_limit` or `session_time_limit` gets an `error` event and is closed
  (1008).

</details>

### Scaling and metrics

Each session is one client socket and one provider connection, and holds at most `realtime.buffer_seconds` of audio
(48 kB a second). Voice detection and resampling are pure Python, a few milliseconds per second of audio per session,
so a gateway process takes as many sessions as its event loop keeps up with: add replicas behind the load balancer
for more. On `/metrics`: `meritorder_transcription_sessions_open` (per process),
`meritorder_transcription_audio_seconds_total` (by backend) and `meritorder_transcription_sessions_total` (by event:
opened, closed, failover, renewed, gap).

### Failover and long turns

When a backend drops (a spot GPU taken back, a provider error, or no transcript for `realtime.stall_seconds` after a
turn), **the client's socket stays open**. The gateway connects the next route, tells the client
(`meritorder.transcription.backend`, `reason: failover`), and replays every turn not yet transcribed from its buffer.
Audio it no longer holds is reported as `meritorder.transcription.gap` with the turn's id and its time range on the
session's clock, so your app can mark that stretch of the note.

| Setting | Default | What it does |
|---|---|---|
| `realtime.failover` | `tier` | `tier`: move to any model that takes live sessions. `same_model`: only other routes of the starting model. A team can set `realtime_failover` |
| `realtime.buffer_seconds` | 60 | Untranscribed audio held per session for replay (about 3 MB) |
| `realtime.stall_seconds` | 30 | No transcript this long after a turn ended: the backend has failed |
| `realtime.max_turn_seconds` | 30 | Continuous speech is cut into a turn after this long, at its quietest 20 ms (unset: only at a pause) |
| `realtime.return_after_seconds` | 120 | A session that overflowed to an API goes back to a cheaper GPU with room, at a turn boundary, not sooner than this after its last move |
| `realtime.ledger_seconds` | 60 | A ledger row per backend this often; key and budgets checked again |
| `realtime.max_session_seconds` | unset | Longest session. `safeguards.max_request_usd` caps a session's whole cost |

A session named with its model stays on that model either way. Each backend is billed for the seconds of audio sent to
it, replays included; the quiet between turns isn't sent. A gateway that's shutting down finishes the open turns, sends
`meritorder.transcription.stopping` with the time transcribed to, and closes (1012): reconnect with the same session id
and send the audio from that time.

### Uploaded files

For a recorded visit, `POST /v1/audio/transcriptions` takes OpenAI's request. With `stream=true` the text comes back as
server-sent events while the provider writes it:

```bash
curl -N $GW/v1/audio/transcriptions -H "authorization: Bearer $KEY" \
  -F file=@visit.m4a -F stream=true
# data: {"type": "transcript.text.delta", "delta": "Patient reports ..."}
# data: {"type": "transcript.text.done", "text": "...", "usage": {...}}
```

Streaming takes `response_format` `json`, `text` or `diarized_json`; `srt`, `vtt` and `verbose_json` are refused with
it. Models that can't stream (Mistral's Voxtral API) are refused by name. A file goes to a warm GPU first, and to the
API when the GPU isn't warm, fails, or has `max_concurrency` requests in flight per replica. Uploads may be up to 100 MB.

## Step 4: your own GPU on a schedule

A clinic's hours are known, so keep a GPU warm for them and let the API take nights, weekends and peaks.

![One weekday of demand: between 07:00 and 19:00 a scheduled GPU replica carries traffic up to its capacity at a flat cost, the peaks above it overflow to the API, and outside those hours the API takes everything.](../img/gpus-schedule.svg)

Example: Whisper on an AWS L4 (g6) on spot, 7am to 7pm Eastern on weekdays, overflowing to an API under a BAA.

```yaml
backends:
  gpu-whisper:
    kind: self_hosted
    format: openai
    hipaa: true                             # the data policy's flag: only with everything in "HIPAA on self-hosted GPUs"
    gpu_cost_per_hour: 0.80                 # fallback only: SkyPilot's catalog prices the replica
    capacity_audio_seconds_per_second: 60   # measure it: audio seconds one L4 transcribes per second
    capacity_streams: 32
    max_concurrency: 16                     # beyond this many files in flight per replica, the API takes the next
    serve:
      provisioner: skypilot
      model: whisper-turbo
      accelerators: ["L4:1", "A10G:1", "L40S:1"]   # L4 is AWS's g6, A10G g5, L40S g6e; the spot math picks
      capacity_factors: {A10G: 0.8, L40S: 2.0}     # each type's capacity against the L4's: measure them
      clouds: [aws]                         # required with hipaa: true
      regions: [us-east-1, us-east-2]       # the spot math moves a preempted replica between these
      use_spot: true
      on_demand_fallback: true              # on-demand when spot doesn't pay and on-demand does
      image: vllm/vllm-openai:v0.32.0       # a torchcodec that loads (see below); pin what you've tested
      ssh_tunnel: always                    # audio never crosses the internet in plain HTTP
      disk_size_gb: 100
      cold_start_minutes: 8
      max_replicas: 3
      schedule: {tz: America/New_York, weekdays: mon-fri, hours: "07:00-19:00", min_replicas: 1}
      holidays: [2026-12-25, 2027-01-01]
      schedule_outside: off                 # no GPU at night or on weekends: the API takes it all
  azure-openai-baa:                         # Azure OpenAI, under your Microsoft BAA
    format: openai
    hipaa: true
    base_url: ${AZURE_OPENAI_ENDPOINT}/openai/v1
    auth: {type: api_key, header: api-key, value_env: AZURE_OPENAI_API_KEY}

models:
  whisper-turbo:
    kind: transcription
    hf_id: openai/whisper-large-v3-turbo    # or mistralai/Voxtral-Mini-3B-2507: its flags are added for you
    routes:
      - {backend: gpu-whisper, model: whisper-large-v3-turbo}
      - {backend: azure-openai-baa, model: whisper, price: {per_second: 0.0001}}   # $0.006 a minute: check your agreement
```

What it does:

- **07:00 to 19:00 on weekdays** one replica runs whatever the traffic, started a cold start early so it's warm at
  07:00 New York time, on both sides of a daylight-saving change. Demand can add up to `max_replicas`.
- **Outside those hours and on the holidays** no GPU runs (`schedule_outside: off`); the API takes everything.
- **Sizing is in audio.** The controller reads the ledger's audio seconds, from files and from live streams:

```
audio_per_second  = addressable audio seconds from files / window seconds        (max of 1 h and 4 × 15 min)
streams           = addressable audio seconds from live streams / window seconds  (streams open at once, on average)
demand_per_hour   = (audio_per_second + streams) × 3600 × overflow price per second
load (replicas)   = audio_per_second / capacity_audio_seconds_per_second + streams / capacity_streams
by_load           = ceil(load / target_utilization)
```

The overflow price is the cheapest per-second price among the model's API routes, only HIPAA-eligible ones when the
deployment is. At $0.0001 a second, one replica at an assumed $0.35 an hour on spot ($0.42 with the 20% margin)
breaks even at 1.2 audio seconds a second, a fiftieth of its assumed capacity. Schedule settings:
[GPUs](gpus.md#schedules).

**Which models and image.** vLLM serves these for transcription:

| Model | `hf_id` | What vLLM needs |
|---|---|---|
| Whisper large-v3, large-v3-turbo | `openai/whisper-large-v3`, `openai/whisper-large-v3-turbo` | Nothing |
| Voxtral Mini, Small | `mistralai/Voxtral-Mini-3B-2507`, `mistralai/Voxtral-Small-24B-2507` | `--tokenizer-mode mistral --config-format mistral --load-format mistral` (added for you) and an image with `mistral_common[audio]` |
| Voxtral Mini Realtime | `mistralai/Voxtral-Mini-4B-Realtime-2602` | `--tokenizer-mode mistral`, `mistral-common[audio]` in the image |
| Qwen3-ASR | `Qwen/Qwen3-ASR-1.7B`, `Qwen/Qwen3-ASR-0.6B` | Realtime variant: `--hf-overrides '{"architectures":["Qwen3ASRRealtimeGeneration"]}'` in `vllm_args` |
| Others | Granite Speech, Canary, Cohere Transcribe, GLM-ASR, Nemotron Transcribe | See vLLM's supported-models page |

- **Use `vllm/vllm-openai:v0.32.0`**, the default for a speech model with no `image`. In vLLM's images torchcodec is
  the only audio decoder, and the `-cu129` build's torchcodec can't load (it's built for CUDA 13), so every
  transcription would fail there. The CUDA 13 image wants driver 580 or newer; on an older one the gate uses NVIDIA's
  forward-compatibility libraries, which L4, A10G and L40S support.
- **Voxtral** needs `mistral_common[audio]`, which vLLM's images don't have: a Voxtral deployment is refused until
  `image` names one you built (`FROM vllm/vllm-openai:v0.32.0`, then
  `RUN uv pip install --system 'mistral_common[audio]'`).
- Speech deployments skip the chat-only vLLM flags (prefix caching, priority scheduling, prompt token details). vLLM
  refuses audio over 600 s and uploads over 25 MB by default (`VLLM_MAX_AUDIO_DECODE_DURATION_S`,
  `VLLM_MAX_AUDIO_CLIP_FILESIZE_MB`); a longer file fails on the GPU and the next route takes it.

> [!WARNING]
> No speech model has transcribed audio on a real GPU through Merit Order yet. Run `scripts/skypilot_check.py`
> against your image before relying on it.

## Step 5: spot when it pays

With `use_spot: true`, each start goes on spot, on-demand or nowhere by its expected gain: what it saves over its
expected life, given the chance of preemption, minus what its cold start costs. Inside a schedule window the horizon is
the time the window has left. A replica the schedule requires starts anyway, on whichever is cheaper per hour of
service.

For the example above (L4 at $0.35 spot or $0.80 on-demand, traffic worth $1.80 an hour, 718 minutes left), spot is
expected to save $16.33 and on-demand $9.86, so spot wins. After a preemption, that region is set aside for an hour
and the math runs again at once: spot elsewhere in `regions`, another GPU type in `accelerators`, on-demand, or the
API. Live sessions on the lost replica fail over without dropping, as in [Step 3](#failover-and-long-turns).

The formula, the preemption rates per cloud and a worked example: [spot math](gpus.md#spot-math).

## HIPAA on self-hosted GPUs

`hipaa: true` on a self-hosted backend is a statement about how you run it. Merit Order checks what it can and refuses
the rest:

| Provisioner | Refused when the config loads unless | Checked before each launch |
|---|---|---|
| SkyPilot | `clouds: [aws]`, and `ssh_tunnel: always` or `private_network: true` | SkyPilot's own config sets `aws.disk_encrypted: true`, and `aws.use_internal_ips: true` unless `ssh_tunnel: always`, for every allowed region. A task can't set either, so the launch is refused, with the reason on the deployment |
| Kubernetes | `private_network: true`: gateways run in the cluster | Nothing more: encrypted volumes are your storage class's |
| static | Every URL is `https://`, or `private_network: true` | — |

What it takes besides:

- **A BAA with the cloud.** AWS signs one (AWS Artifact) and lists Amazon EC2 and EBS as HIPAA-eligible; spot instances
  are EC2. Run under the account it covers.
- **AWS only on SkyPilot.** `any_of` would otherwise place a replica wherever is cheapest. Lambda's own documents say
  nothing of a BAA; RunPod signs one from $3,000 a month on its Secure Cloud, which Merit Order can't check a launch
  lands on. With a BAA from another provider, run machines you control there on Kubernetes or `static`. The weights
  cache volume can't be used (SkyPilot has volumes on Kubernetes and RunPod only).
- **Encrypted disks.** Set `aws: {disk_encrypted: true}` in SkyPilot's config where the controller runs, and turn on
  EBS encryption by default in each region you allow (`aws ec2 enable-ebs-encryption-by-default --region ...`).
- **Encrypted in transit.** A replica's gate is plain HTTP behind its key. Use `ssh_tunnel: always`, or put the
  controller and gateways in the replicas' VPC with SkyPilot's `aws.use_internal_ips: true` and
  `private_network: true`.
- **No audio in logs.** vLLM's request logging can't be turned on (`vllm_args` refuses it); the gate keeps only vLLM's
  last output lines; the ledger keeps seconds and cost.
- **Kubernetes and static** are yours to place: nodes under your BAA, encrypted volumes, a private network, no request
  logging.

## WebSockets behind a load balancer

`/v1/realtime` is a long-lived WebSocket. A proxy in front must pass the `Upgrade: websocket` request through and not
cut a quiet connection: a visit can go minutes without a transcript. The gateway pings every WebSocket every 20
seconds, so any idle timeout above that works; set it well above:

| Proxy | Setting | Default |
|---|---|---|
| AWS ALB | `idle_timeout.timeout_seconds` | 60 (up to 4000) |
| AWS NLB | TCP idle timeout | 350 (60 to 6000) |
| ingress-nginx | `nginx.ingress.kubernetes.io/proxy-read-timeout`, `proxy-send-timeout` | The chart sets read to 900; send 60 |
| Caddy | nothing needed | No stream timeout |

Also set the deregistration delay at or above `MERITORDER_SHUTDOWN_SECONDS` so a stopping gateway can finish its
turns, and don't limit messages below the audio (a second is about 64 kB of base64; the gateway takes up to
`MERITORDER_MAX_BODY_MB`, 32). Scale gateways on `meritorder_transcription_sessions_open`. More: [deployment](deployment.md).

## Providers

| Provider | Live sessions | Files | Turn on |
|---|---|---|---|
| OpenAI, Azure OpenAI | Realtime API, 24 kHz, a commit per turn | Yes, `stream=true` | Your key; `hipaa: true` under your BAA |
| Self-hosted vLLM | `/v1/realtime`, 16 kHz, one transcription per turn | Yes | A `self_hosted` backend ([Step 4](#step-4-your-own-gpu-on-a-schedule)) |
| Amazon Transcribe Medical | Its WebSocket on port 8443, SigV4-presigned, 16 kHz | No | `MERITORDER_TRANSCRIBE_MEDICAL=true`, then `hipaa: true` on `aws-transcribe-medical` if your AWS BAA covers the account |
| Deepgram (`nova-3-medical`) | `/v1/listen`, 16 kHz | No | `DEEPGRAM_API_KEY`; a BAA needs its Enterprise plan |

Shipped backends never say `hipaa:`: you set it once your agreement covers the account. Price Deepgram's route from
your plan. These adapters are tested against each provider's published protocol; which have run against the live
services is in [status](../reference/status.md).

## Your responsibilities

Merit Order enforces the routing and keeps no copy of the content. It is not a compliance certification, and it can't
check your agreements. You:

- **Sign the BAAs** with every provider you mark `hipaa: true`, and with your cloud for your GPUs, and confirm each
  service you use is on the provider's HIPAA-eligible list.
- **Configure the providers** as their BAA requires: zero data retention where OpenAI requires it, no Speech-to-Text
  data logging on Google Cloud.
- **Cover the gateway's own storage** under a BAA: Postgres and any batch bucket, which hold encrypted batch files
  (`MERITORDER_BATCH_KEY`) for up to `batches.hipaa_retention_days`.
- **Keep PHI out of tags, team names and session ids**: those are kept on the ledger.
- **Run the gateway** on infrastructure you secure: TLS in front, access to the console, `MERITORDER_FEATURE_KEY` set.

## Related

- [GPUs](gpus.md): the controller, SkyPilot, schedules and spot math
- [Access and budgets](access-and-budgets.md): data policy, every provider's BAA steps
- [Routing](routing.md): every transcription request field and event
- [Deployment](deployment.md): load balancers and shutdown
