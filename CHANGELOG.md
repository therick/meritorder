# Changelog

## 0.1.1 (2027-01-02)

**Upgrading from 0.1.0** runs migrations 32 to 37 (`meritorder migrate`; Compose and the chart do it for you).

- **A help page for the people who use it,** at `/help` on your gateway: how to start with Claude Code, Codex or pi, what is
  recorded, what each message means and who to ask. It needs no sign-in and saves as a PDF. Add your company's name and
  contact under Config → Help page ([guide](docs/guides/help-page.md),
  [decision 129](docs/decisions/129-a-help-page-on-the-gateway.md)).
- **Setup guides** for [one server](docs/guides/setup-one-server.md) and [Azure](docs/guides/setup-azure.md), with a check after
  every step. The Azure one hasn't been tried on a real cluster.
- **Security fixes from the last audit.** `GET /auth/config` gives out a client secret only for Google, where it's public by design:
  **if you put Entra's secret in `MERITORDER_OIDC_CLIENT_SECRET`, move it to `MERITORDER_OIDC_BROWSER_CLIENT_SECRET` and make a
  new one.** Cost exports follow `MERITORDER_UPSTREAM_HOSTS`, password checks with a key are limited, and a laptop's renewal
  token used twice ends that sign-in.
- **Fixed: a private key in a tool result** lost only its first line with `mcp.secrets: block`; now all of it goes. Secret redaction also
  finds database URLs, tokens and basic-auth passwords that are base64-encoded.
- **Kill switches take an email address** and refuse names nobody has, as does `meritorder revoke`. A stop also holds for the
  gateway's own requests, and survives a gateway lost while Redis is away.
- **Laptops sign in through the browser.** Where the gateway has SSO, `meritorder login` opens the gateway's own sign-in, and
  the laptop holds a one-hour token that renews itself for 30 days. `meritorder-signin` is the same in one file with nothing to
  install, for IT to push to everyone, and `meritorder setup claude-code --managed` prints the Claude Code settings to go with
  it ([guide](docs/guides/connect-your-tools.md#the-sign-in-helper-for-company-laptops),
  [decision 123](docs/decisions/123-laptops-sign-in-with-short-tokens.md)).
- **`meritorder login` now gives a user's rights, even to an admin**, since coding agents can read the credential. For admin
  commands use `meritorder login --admin`. Keys from earlier logins keep their role until they expire or you revoke them.
- **Settings for every team at once:** `team_defaults` (each team may change them) and `team_rules` (none can).
  `backend_order` says which provider comes first at the same price, `discount_pct` counts a negotiated discount, and
  `teams.<name>.tags` with the department and cost center from SCIM label every request for charge-back
  ([guide](docs/guides/access-and-budgets.md#settings-for-every-team),
  [decision 127](docs/decisions/127-one-place-for-what-every-team-gets.md)).
- `meritorder config export`, `diff` and `apply`; `MERITORDER_CONFIG_SOURCE=file` makes the file the only configuration;
  `MERITORDER_UPSTREAM_HOSTS` limits where requests may go. Reports → Requests finds one request by its id.
- **Who may sign in:** `auth.oidc.required_groups` and `auth.oidc.require_provisioned`. Limits on new keys: `auth.keys`. Emergency
  accounts beside SSO: `auth.local.only` and `auth.local.require_two_factor`. Keys can be replaced with an overlap
  ([guide](docs/guides/access-and-budgets.md#limits-on-keys),
  [decision 126](docs/decisions/126-who-may-sign-in-and-what-keys-may-do.md)).
- `MERITORDER_PUBLIC_URL` fixes the addresses sign-in uses, and `MERITORDER_SCIM_TOKEN_PREVIOUS` lets you change the SCIM secret.
- **Changed:** disabling someone on the People page ends their keys for good, and SCIM no longer enables someone an admin
  disabled. Nor anyone disabled before this version: enable those on the
  People page.
- **Kill switches** for a person, a team, a model, a provider, a tool server or everything, on the Controls page or with
  `meritorder stop`. They reach every gateway within seconds and cut answers under way. `meritorder revoke` ends every key and
  sign-in of a person, a team or everyone ([guide](docs/guides/security.md#kill-switches),
  [decision 125](docs/decisions/125-kill-switches-reach-every-gateway.md)).
- A key revoked or a person disabled at one gateway now stops at the others within seconds, not a minute.
- **An audit trail**: every sign-in, and every change to people, keys, settings and GPUs, with who, from where and what changed,
  the refused attempts too. In Reports → Audit trail, as an export, and in the log for your own log system. The ones that matter most, such
  as a new admin key, raise an alert ([guide](docs/guides/security.md#audit-trail), [decision 124](docs/decisions/124-every-change-leaves-a-trail.md)).
- **Reports → Refused** answers "why did I get a 429?": the latest requests stopped before reaching a model, by the id every
  answer now carries (`x-meritorder-request-id`). `MERITORDER_LOG_FORMAT=json` writes the gateway's log as JSON lines.
- **Helm, upgrade note:** an ingress that serves `/metrics` now needs a token. If you use `ingress.enabled`, put
  `MERITORDER_METRICS_TOKEN` in the Secret and set `metrics.tokenKey: MERITORDER_METRICS_TOKEN`, or the chart won't render.
  `metrics.allowOpen: true` keeps it open. The gateway's and worker's pods also no longer get the cluster's API token
  (`serviceAccount.automountToken`).
- The Helm chart can split hosts, so that only SCIM is on the internet or the admin API stays internal (`ingress.serve`,
  `ingress.extra`), and has Gateway API routes (`httpRoute`), an egress network policy, alert rules for operators
  (`metrics.prometheusRule`), your own certificate authority (`caBundle`), private registries, pinned image digests, gateways
  spread over zones, placement per component, extra volumes, and a liveness probe for the worker.
- New: an [operations guide](docs/guides/operations.md) (alerts, backup and restore, upgrades and rollback, what to do when
  something fails) and an [Azure section](docs/guides/deployment.md#azure-aks) with a values file. Neither has been tried on
  a real AKS cluster.
- **Keys keep working through a Postgres outage** for 15 minutes after they were last checked (`auth.outage_grace_minutes`),
  and `/readyz` no longer fails for Postgres alone: it says `degraded`. Without Redis, requests get a 503 with `Retry-After`
  instead of a 500 ([decision 128](docs/decisions/128-what-runs-while-a-store-is-away.md)).
- **A stored configuration that doesn't load now fails `/readyz`** and stops the worker and controller, instead of the gateway
  quietly running on the YAML file. `MERITORDER_ALLOW_FILE_CONFIG=1` accepts the file.
- A configuration or price change keeps the connections, running streams and breaker state of every backend it doesn't
  change. Streams on a replaced backend used to be cut after 5 minutes.
- **Spend-spike alerts are quieter and adjustable** (`safeguards.spend_spikes`, or a team's own): from $20 an hour where it was
  $5, once a day per person, as a warning, and not in someone's first week. A team can have its alerts sent to its own
  webhook (`alert_webhook_env`).
- `MERITORDER_DB_STATEMENT_CACHE=0` makes PgBouncer's transaction mode work; before, nearly every query failed behind it.
- New metrics: the worker's last cycle and failed steps, and ledger rows waiting for Postgres.
- **Line picking** (`compression.lines`, per team, off by default): a cheap model such as Claude Haiku picks which lines of a
  command's long output to keep. It never rewrites a line, and leaves source files, documents and diffs alone. In live
  tests with Claude Sonnet doing the work, sessions cost 31% to 43% less when the agent printed everything in full, its own cost
  counted, and showed no clear difference when the agent shortened its own output ([decision 122](docs/decisions/122-a-cheap-model-picks-the-lines.md)).
- **OpenRouter's fee for buying credits now counts as part of its prices** (`purchase_fee_pct` on a backend; 5.5% as
  shipped, its Standard plan). At the same list price, a direct provider is now the cheaper route, where before the
  faster one won. Recorded OpenRouter costs and budget use go up by the fee. On its Business plan set
  `MERITORDER_OPENROUTER_FEE_PCT=8`; with your own provider keys there, 0
  ([decision 118](docs/decisions/118-count-the-fee-for-buying-credits.md)).
- **Claude's 1-hour cache is used only where it's expected to be cheaper** than the 5-minute one: long sessions in teams
  that pause. Every session on a direct backend used to move to it on its second turn, which made Claude write the whole
  prompt again at twice the input price instead of reading it. Clients that set their own cache markers, such as Claude
  Code, weren't affected ([decision 120](docs/decisions/120-an-hours-marker-rewrites-the-cache.md)).
- **Compression no longer makes small cuts.** A long tool result is shortened to `max_chars` only when that takes out at
  least a quarter of it: from 32,000 characters at the default, where it was 24,000. In a test, agents spent an extra turn
  reading what a smaller cut had removed, and sessions cost 21% more
  ([decision 121](docs/decisions/121-only-cut-what-saves-a-quarter.md)).
- Fixed: OpenRouter's higher prices for long prompts weren't read (Claude Haiku 5.5 costs five times as much from 100,000
  tokens, GPT-6 up to twice from 272,000). A long prompt looked cheaper there than on a direct provider, so a session could
  leave its warm cache and pay more. Prices correct themselves at the worker's next refresh.
- The routing scorecard is rerun with Claude's real cache costs and OpenRouter's fee and long-prompt prices. Always-Claude costs
  about 9% more model spend than published; the default still comes out cheapest in total, at $3.08 per finished task.
- Claude Opus 5.5 on Bedrock goes through the global endpoint, at list price; the in-region one costs 10% more and is the
  second choice. **To keep Claude in one region, remove the `global.` routes.**
- Fixed: after an upgrade that moved a model to a new version, its routes had no price, and so weren't used, until the
  worker next refreshed prices.
- The shipped Claude Sonnet routes now serve Sonnet 5.6, on every provider, at Sonnet 5.5's prices. Epoch's data puts it
  at 4.6 for coding and 4.2 for general work (5.5: 3.9 and 3.5), above Opus 5.5 at half the price, so `auto` may pick it
  more. What changes for you:
  - A request for `claude-sonnet-5-5` gets 5.6, and the response says so. To keep 5.5, name it in the model's routes.
  - It always thinks, and its default effort is `medium` where 5.5's was `high`. Turning thinking off gives low effort.
  - **Microsoft Foundry needs a `claude-sonnet-5-6` deployment, and Bedrock the model's agreement accepted** in the AWS
    account. Until then those routes are skipped.
- Claude through Amazon Bedrock's `bedrock-runtime` endpoint (`flavor: bedrock-runtime`, the shipped `bedrock-runtime`
  backend): Sonnet, Haiku and Fable, which `bedrock-mantle` doesn't serve, and Opus 5.6 once you route to
  them ([deployment guide](docs/guides/deployment.md#claude-on-bedrock)). Checked live with
  Sonnet 5.5, Sonnet 5.6 and Haiku 5.5. A model AWS hasn't opened to the account, whose agreement isn't accepted, or that needs its data retention turned on (Fable
  5.2, Opus 5.6), is skipped alone, on both Bedrock backends. `MERITORDER_BEDROCK=false` turns off both Bedrock backends.
- Ready for Claude Opus 5.6 and Sonnet 5.6: thinking turned off becomes low effort on both, and their
  `schema_enforcement_failed` stop reaches OpenAI clients as `length`, never as a finished tool call. Opus's
  shipped routes still name 5.5.
- Fixed: Claude Opus on `bedrock-mantle` was priced 10% too low. AWS charges a tenth more for in-region Claude than for
  its global profiles.
- Load tests (admin only), on the console's new Load test page. The worker sends traffic through the deployment's
  real path (load balancer, every gateway replica, auth, Postgres, Redis, routing, compression, the ledger) to a built-in
  fake provider, so nothing is charged and no provider is called. "Find capacity" raises the load step by step until
  the time the gateway adds or the error rate passes a limit; "Hold a load" keeps one steady. Results: requests a
  second, time added, errors by kind (rate limits apart), the spread across replicas, and how many gateway replicas
  your busiest minute of the last week needs. A switch applies the team's rate limits, to see them under load. Test
  requests cost $0 and teach the router nothing; their ledger rows show as backend `load-test`
  ([deployment guide](docs/guides/deployment.md#load-test), [decision 114](docs/decisions/114-load-tests-use-a-fake-provider.md)).
  Migration 32 adds the `load_tests` table; `MERITORDER_LOAD_TESTS=off` turns the worker's runner off.
- Faster with many open streams. Connections to each provider are split into pools of 32 (httpx's single pool checks
  every connection each time a request starts or ends): with 864 requests open at once, one gateway process went from 81
  to 270 requests a second, and from a 9 s typical wait to 7 ms added. The default cap on open connections to one
  provider rises from 500 to 2,000 per process (`MERITORDER_UPSTREAM_MAX_CONNECTIONS`; kept alive: 200), since agents'
  streams last long. The gateway now runs on uvloop and httptools. `MERITORDER_WORKERS=auto` starts one process per CPU
  the container may use. The load test's generator uses small pools too, and starts each step's clients spread out:
  before, its own pool was the limit and it reported about half the real capacity
  ([performance](docs/guides/deployment.md#performance-and-scaling)).
- Terraform for production on AWS, in `deploy/aws/production`: EKS in Auto Mode, RDS for PostgreSQL (Multi-AZ),
  ElastiCache for Valkey, provider keys in Secrets Manager synced by External Secrets (never in Terraform's state),
  EKS Pod Identity for Claude on Bedrock, an ALB with TLS from ACM and timeouts set for long streams, DNS by
  ExternalDNS, and the chart. About $410–540 a month at idle ([README](deploy/aws/production/README.md)). A draft:
  `terraform plan` succeeds on a real account, but it hasn't been applied yet. CI checks its formatting and validates it.
- Work-type rules are about 3 to 5 times cheaper on a prompt that matches none (0.45–0.7 ms down to 0.13–0.16 ms per
  task start, on a 2,000-character prompt): a type's regex only runs when the prompt contains one of the words every
  match of it needs. Answers don't change; a prompt with non-ASCII text runs every regex, as before.
- Measure whether compression helps: `compression.holdout` sends a random share of a team's sessions uncompressed, and
  Reports → Compression compares what whole sessions cost and how often their tasks succeed
  (`GET /v1/reports/compression`, `meritorder usage --compression`,
  [decision 116](docs/decisions/116-compression-measured-by-a-holdout.md)). No verdict before 100 sessions on each side.
  Off by default.
- Works alongside [rtk](docs/guides/connect-your-tools.md#shorter-command-output-with-rtk), a separate tool that shortens
  command output on a person's machine: its short test and build results now count in coding outcomes (a failing Vitest
  or Jest run was read as a pass). RSpec and Minitest failure counts are read too.
- Compression can shorten what test runners, compilers and linters print (`compression.commands`, per team, off by
  default): runs of passing tests become a count, and one error in many places becomes one line that lists every place.
  Failures stay. On output made of these, 77–95% is removed. The gateway reads the command from the tool call, so Claude
  Code, Codex and pi need nothing installed, and an agent gets the full text with `MERITORDER_RAW=1` before a command
  ([rules for commands](docs/guides/caching-and-sessions.md#rules-for-commands),
  [decision 117](docs/decisions/117-rules-for-known-commands.md)).
- Compression's rules no longer cut the failures out of long tool results. Past `max_chars` they kept only the start and
  end, so a failed test in the middle of a long run was lost. The first failures in between (failed tests, compiler and
  linter errors, exceptions, `ERROR` log lines) now stay, with the lines around them, in up to a quarter of `max_chars`
  ([the rules](docs/guides/caching-and-sessions.md#the-rules)). Output without failures is cut as before. A session open
  during the upgrade may miss its prompt cache once.
- How often sessions pause for 5 to 60 minutes, which routing uses to credit 1-hour caches, is now shown by team:
  Reports → Learned router, `meritorder router report`, and the `meritorder_session_pause_share` metric.
- GPUs: `serve.vast_direct` reaches Vast replicas on a public port instead of the SSH tunnel. Off by default: it's plain
  HTTP, so prompts and the replica's key travel unencrypted. It hasn't run on a real Vast machine yet
  ([GPU guide](docs/guides/gpus.md#vast-without-the-tunnel)). Replicas whose port is blocked now stay on their tunnel
  instead of dropping out every few cycles.
- ClickHouse on a replicated cluster of your own: `reporting.clickhouse.cluster` creates the ledger copy's tables on
  every server, with writes that wait for a majority of the replicas. Off by default, for one shard only; an existing
  copy moves over by a backfill into a new database ([reporting guide](docs/guides/reporting.md#a-replicated-cluster),
  [decision 115](docs/decisions/115-clickhouse-replicated-cluster.md)). Tested on three replicas on one machine, not
  across machines.
- Security updates: vite 6.4.6 (used only to build the console) and transformers 5.26.0 (used only by the compressor).
- Docs rewritten to be shorter and easier to follow, about a third shorter overall: a 5-minute [quickstart](docs/quickstart.md), a
  [concepts](docs/concepts.md) page, task guides in `docs/guides/` (new: [connect your tools](docs/guides/connect-your-tools.md),
  [speech and HIPAA](docs/guides/speech-and-hipaa.md), [security](docs/guides/security.md)), `docs/reference/` (with
  [status](docs/reference/status.md): what's verified live), and one file per decision in `docs/decisions/`, each with
  its status. Diagrams are SVGs that follow light and dark themes. Old paths: `docs/00-…11-*.md` moved (the website
  redirects its old pages); the generated `docs/html/` pages are gone, since the website renders the docs.
  `scripts/check_docs_links.py` (and a test) checks every link and anchor between the docs.

## 0.1.0 (2026-12-13)

Features are frozen from here until the live checks in [ROADMAP.md](ROADMAP.md) pass (0.2.0). Still pre-production:
most of it is tested only against mocks of each provider's API. Upgrading from 0.0.1 runs
migrations 21 to 31 (`meritorder migrate`); read the upgrade notes below first, migration 31's in particular.

- Medical and dental visit transcription: HIPAA-only routing, live speech to text, and GPUs for speech on a schedule
  (#79–#81):
  - **HIPAA** (decision 111).
    - Backends say `hipaa: true` (and `batch.hipaa`) only under a BAA you signed; never inferred.
    - `teams.<name>.data_policy` applies `hipaa`, `zero_retention` and `allowed_providers` to every request of a team.
      `X-MeritOrder-HIPAA: required` adds it to one request, and a header can only tighten a team's policy.
    - Under HIPAA nothing is kept: no response cache, no stored responses or conversations, no samples, no provider
      error text in logs or alerts. Provider-run tools are refused. Content hashes are keyed. Batches are deleted
      after 1 day.
  - **Live speech to text** (decision 113).
    - `stream=true` on `/v1/audio/transcriptions`.
    - `/v1/realtime?intent=transcription` speaks OpenAI's Realtime transcription protocol. Backends: OpenAI, Azure
      OpenAI, self-hosted vLLM, Amazon Transcribe Medical (off unless `MERITORDER_TRANSCRIBE_MEDICAL=true`) and
      Deepgram.
    - A failing backend is replaced without closing the client's socket: untranscribed turns are replayed, and lost
      audio is reported as a gap event. A session returns to the GPU when it has room.
    - Each backend is billed for its own seconds.
  - **GPUs for speech** (decision 112).
    - Transcription models on self-hosted GPUs, sized by audio seconds and streams.
    - `serve.schedule` keeps replicas warm in business hours.
    - Spot replicas start only when expected savings, after the chance of preemption, beat the start. A preemption
      reruns the math on other regions and GPU types, then on-demand, then the API.
    - A HIPAA GPU deployment must be on AWS over a private path with encrypted disks.
- Console: Dispatch's main column (merit order, live dispatch) and its sidebar (needs attention, GPU fleet, backends)
  stack on their own, so a long alert list no longer leaves a gap above "Live dispatch". Repeated alerts of one kind
  show as one line with a count ("Prices changed (9)"), five at a time with "Show all"; switched-off backends are one
  line. Side-by-side panels on Reports, Security and Work match heights.
- Alerts and the GPU activity log name people by display name or email, not their user id: GPU stop, pin, resume and
  back-to-automatic alerts, personal budget and spend-spike alerts, the "All GPUs are stopped" notice, and the reason a
  stopped GPU backend gives. GPU controls keep the id (`paused_by`, `by`) and add the name (`paused_by_name`,
  `by_name`); `GET /v1/admin/gpu/events` adds `actor_name`.

- A review of #66–#71, with each finding proved by a failing test (#73–#75):
  - **Upgrade notes.**
    - Migration 31 adds a unique index on a batch job's provider id. It stops if two jobs already follow one provider
      batch; docs/02 says how to clear the wrong one.
    - Anthropic and OpenRouter batch requests carry the job's id in their `custom_id`. Results that name another job
      are not settled, and the batch is given back with an alert.
    - A batch job whose provider batch can't be told apart from another's is held with an alert, never failed at no
      cost. `meritorder batch job <id> --adopt <provider id> | --fail` decides it.
    - With structured output asked on OpenRouter, the gateway adds no reasoning effort of its own
      (`require_parameters` would rule out providers that don't take it).
  - **Batches.**
    - Two jobs can't adopt one provider batch.
    - A lookup that runs out of pages can't tell, rather than saying there's no job.
    - A switched-off backend's jobs wait for it.
    - 408 and 520–524 on a create call are unclear, not refusals.
  - **Code interpreter.**
    - Each container a reply ran in is charged at its own size.
    - A stream cut off after hosted calls charges them.
    - Only ids shaped like OpenAI's are looked up.
    - Replies aren't held for the size lookup.
  - **Routing.**
    - A capability filter (structured output, images, tools) decides over models that can run.
    - A failed price list never lowers what a model can do.
    - `strict` only for schemas OpenAI's strict mode takes.
    - Schemas sent to Claude are closed, or asked for in words when Claude can't take them.
    - The refusal says which models are known to give the option and which may.
  - **SCIM.** `excludedAttributes` takes the URN form, and `attributes=` is honored.
- The gaps left after the third audit, and live checks on a real GPU and a real Entra tenant (#66–#71):
  - **Upgrade notes.**
    - A batch job whose create call got no clear answer (a timeout, a 502/504) is no longer sent to the next route.
      The gateway looks it up at the provider by its tag and adopts it, or fails it at no cost after an hour
      (decision 108).
    - A request for structured output (`response_format`, Responses `text.format`, Anthropic `output_config.format`)
      is routed only to models that give it. A named model known not to give it is a 400 that names the option
      (decision 109).
    - OpenAI's code interpreter is priced and sent: one 20-minute container session per container in a reply, at its
      size ($0.03 for 1 GB to $1.92 for 64 GB, from OpenAI's page of 8 December 2026). A container named by id is
      charged at the size OpenAI reports for it (decision 110).
    - Base images, Compose services and CI service containers are pinned by digest; Renovate keeps them current.
  - **Batches.** A failed submit deletes its upload (OpenAI-style files, the Gemini Files API, the GCS and S3 input).
  - **Kubernetes.**
    - The chart's Role lets the controller list InferenceServices, and Deployments for llm-d. Its cleanup sweep got a
      403 every cycle without it.
    - CI runs the chart on a kind cluster.
  - **GPUs.** KV-cache affinity follows a hybrid model's full-attention group. On Qwen3.5 it followed a Mamba group
      and saw 528 cached tokens where vLLM reused 6,336. Found on a Lambda A10.
  - **SCIM.** Reading one group honors `excludedAttributes=members`. The Entra setup in docs/06 is checked against
    a real tenant.
  - **Codex.** The "Model metadata for `auto` not found" warning stays. docs/04 says why, and gives a Codex-side
    workaround.
- A third audit: six code reviews and three end-to-end tests with the real SDKs, Claude Code and Codex (#59–#64). The
  ones that change behavior:
  - **Upgrade notes.**
    - `meritorder` commands a person runs (`usage`, `setup`, `batch`, `export`, ...) no longer read a `.env` from the
      folder they're run in, so a cloned repository can't point them, or Claude Code, at another host (decision 105).
    - The compressor and embedder refuse to start without their key unless bound to localhost, and in Compose they
      get only their own key and `HF_TOKEN`, not the whole `.env`.
    - A saved configuration can't use `${...}` inside a `*_env` or `*_file` secret reference.
    - SCIM: map Entra's `objectId` to `externalId` (docs/06 lists the steps). A SCIM group gives its team and role by
      its `externalId` only, never by its name.
    - Anthropic's `inference_geo` and `speed`, and OpenAI's hosted tools, are refused or left out unless the route
      prices them (`price.option_multipliers`, `price.hosted_tool_per_1k`; decision 104). The shipped OpenAI routes
      price web search ($10 per 1,000 calls) and file search ($2.50), from OpenAI's page of 8 December 2026
      (decision 107).
    - A malformed request (a string where an object or a list goes, `max_tokens: "ten"`) is a 400 naming the field.
      `n` above 1 is refused on backends that write one reply; `auto` leaves them out.
  - **Money.**
    - Thinking that a provider counts outside `completion_tokens` (Gemini on Vertex) is billed as output (decision
      106).
    - A reply with no usage is estimated, not free.
    - A reply cut off and sent again elsewhere keeps a row for the first attempt.
    - A GPU batch hand-off reaches a provider once.
    - The per-request limit counts the prompt at the cache-write price.
    - OpenAI's hosted-tool calls are counted and priced.
  - **Security.**
    - A secret file named by a saved configuration is checked again when it's read.
    - SCIM deactivation reaches the record sign-in made.
    - Two-factor can't be turned on with an API key.
    - Redaction reads text documents and tool-call inputs.
    - Signing keys aren't fetched for every forged token.
    - `meritorder accounts create` withdraws open links when it changes a role.
    - The MCP gateway calls only tools the server lists.
  - **Routing.**
    - An image mid-task re-routes at the task's level.
    - A data-policy outage is a 503 that names the policy, not a 403.
    - A tier's level holds when a session outgrows its model.
    - Evals skip a backend's 401/403/404 instead of grading them.
    - A quality feed that loses models keeps their scores (decision 102).
    - Alias patterns no longer match sibling models (`-lite`, `-mini`).
  - **Breakers.**
    - A backend that breaks every stream after its first words is skipped.
    - Ten soft failures in a row from one caller close a route for 60 seconds, not doubling.
  - **Operations.**
    - Each worker step runs on its own.
    - Webhook alerts that fail are retried.
    - Eval runs have a lease.
    - Migrations take a lock.
    - The controller's Deployment is recreated, not rolled.
    - The NetworkPolicy lets the release's own pods reach the gateway.
    - `meritorder transcribe` works.
    - Budgets show cents.
  - **Formats.**
    - Non-streaming replies keep logprobs and citations.
    - Stored and unstored WebSocket turns keep their history.
    - Gemini gets file URLs as files.
    - Compression leaves file reads alone.
    - Anthropic `search_result` blocks become text.
    - Codex's model-list request is answered in Codex's format.
- A second audit: the first audit's fixes reviewed again, and the learned router, reports, the console, batches and
  the Responses WebSocket read for the first time (#53–#57). The ones that change behavior:
  - **Upgrade note: KV events on Kubernetes.** `serve.kv_events: true` with `provisioner: kubernetes` no longer loads
    unless `serve.kv_events_private_network: true` says a NetworkPolicy keeps the events port private: the events
    carry every request's token ids. On SkyPilot the events no longer leave the replica except through its keyed gate
    (decision 98).
  - **GPUs.** A Kubernetes resource with another install's label is never adopted or deleted. Idle connections can't
    lock the controller's lease renewal out of a replica gate. The scale-in wait starts again with each run.
  - **MCP gateway.** The request sent upstream is the one that was checked; duplicate keys, and keys like `Method`
    beside `method`, are refused.
  - **Moderation** reads every prompt not yet read, not only at the start of a task.
  - **Breakers.** Media requests count failures under their caller. `routing.breaker_soft_failures` (10) opens a
    breaker after that many 403s or 404s in a row with no success between, so a one-key install isn't left on a dead
    backend. A failure after a stream was committed to, or a cut-off stream, now counts against the backend.
  - **Prices.** Every priced field (cache, per page, per image, long-prompt tiers, batch) is held when it moves more
    than tenfold, and a list that can't be fetched once doesn't start the 24 hours again (decision 99).
    `meritorder prices` applies the same hold.
  - **Ledger.** Every ledger row (embeddings, media, cache hits too) goes through the retry queue. Rows written late
    mark their hour, and the hourly rollup and the ClickHouse copy redo it, so long reports no longer miss them
    (decision 100). After upgrading, run `meritorder worker --backfill` once to recover hours missed before.
  - **Learned router.** One user is at most `routing.learned.max_user_share` (5%) and one team at most
    `max_team_share` (50%) of a training run, never less than twice an equal share (decision 101). A hint sent on every
    turn isn't a raised floor; stateless templated calls aren't "given up on"; a stale success layer falls back to the
    prior; only the newest `keep_models` (20) versions are kept. A `reasoning` or `output_config` that isn't an object
    is a 400.
  - **Streams and shutdown.** Keepalives are timed from the last bytes sent to the client. On SIGTERM a Responses
    WebSocket turn finishes instead of being cut. Compose waits 60 s for open streams (`stop_grace_period` 90s), so a
    one-gateway restart isn't down for minutes; Helm keeps 570/600.
  - **Batches** are capped at `batches.max_requests` (50,000; 100,000 for Anthropic) and `batches.max_file_mb` (200),
    and planning a big file no longer holds the event loop. `GET /v1/files` pages with `after`.
  - **Console.** Team leads see their own team's alerts and shared ones (price changes, held prices, GPU tier
    changes), not the organization's. Held media prices show their unit price on the Models page. The sign-in page
    shows fixed messages for SSO errors. `/docs` and `/redoc` are off unless `MERITORDER_API_DOCS=on`.
    `meritorder export --format csv` guards against spreadsheet formulas.
- Audit follow-ups: a PDF sent to `/v1/ocr` as `image_url` goes to Mistral as a document; judged-label replays and
  their judge keep the request's data policy; `/v1/responses` input items that aren't objects get a 400 naming the
  item, not a 500; the response guard keeps parallel tool calls on one index apart; `/v1/admin` requests are
  authenticated before their body is read; the Models page shows price changes held by the refresh's sanity check;
  Azure Document Intelligence add-ons that cost extra are refused unless the route prices them
  (`price.per_page_addons`, decision 97).
- An audit of the whole gateway (security, routing, the proxy path, scaling, media, the MCP gateway, the console and
  docs), with every finding fixed and covered by a test (#44–#49). The ones that change behavior:
  - **Keys.** A team lead creates keys only for themselves or for people already on their team as users; a lead's key
    stops working if its person moves team. Batches and their files belong to a person on a team. A password link
    asks for the two-factor code when two-factor is on (decision 96).
  - **`provider_options`** only adds a provider's own options: a key naming a standard field, a routing field or
    anything priced (`model`, `n`, `quality`, `input`, `document`, ...) is refused by name.
  - **Nothing is recorded as free that wasn't:** transcriptions and speech with no reported length are estimated, a
    provider error or a cut-off after content is estimated, an embeddings reply without usage is estimated, and
    OpenRouter's unknown price (`-1`) is unpriced, not $0. `n` and `service_tier` count toward the per-request limit
    (`priority` is refused until a tier price exists).
  - **Streams.** A stream that ends without the provider's end marker is a failure (502, the client gets its format's
    error event), not a finished answer. After `routing.stream_commit_seconds` (10) with no content, the gateway sends
    the headers and keepalives, so reasoning models don't trip idle timeouts (decision 91).
  - **Breakers.** A 403 or 404 that may be about one request fails over for that request only; it opens the shared
    breaker after 3 from at least 2 callers in 5 minutes (decision 92).
  - **Re-routing** (prompt too long, cost limit) keeps moderation's `safe_models`, `untrusted_models` and the pinned
    backend. Side calls (count_tokens, moderation, the work classifier, the audit, batch embeddings) follow the
    caller's data policy; moderation that the policy rules out refuses or routes safe, never waves through
    (decision 94). Moderation reads every user turn not yet checked.
  - **Prices.** A model whose list has no cache-read price is ranked and billed at the input price for cached tokens.
    A refreshed price that moves more than tenfold is held for 24 hours and alerted. The `embed` tier stays on the
    model it first resolved to (decision 93).
  - **MCP gateway.** Every `tools/call` is checked (an id-less one is refused); answers are parsed and written again,
    whatever their content type, BOM or line separators; keys are scanned in full, object keys included; a server's
    `instructions` are pinned like a tool (decision 90).
  - **GPUs and shutdown.** A deployment's record is kept in Postgres too, so a Redis restart no longer deletes warm
    replicas or leaves them unbilled (decision 95). SkyPilot scale-in waits and drains. On SIGTERM the gateway waits for
    open streams (`MERITORDER_SHUTDOWN_SECONDS`, Helm `terminationGracePeriodSeconds` 600, Compose 10 minutes) and
    writes their ledger rows; a failed ledger write is retried from a bounded queue.
  - **Spend counters** are corrected under steady traffic.
  - **Smaller:** screening patterns run in linear time; `/oauth/*` bodies are capped at 64 KB; JSON nested too deeply is
    a 400; the eval API takes built-in suites only; cached Anthropic replies with thinking replay correctly; parallel
    tool calls on one index stay separate; the response cache keeps only natural finishes; `meritorder setup` and the
    CLI fail with one line, not a traceback.
- A stored Responses chain or conversation keeps its image turns: the next turn can refine the image, and a chat model
  later in the chain gets the conversation with "[an image]" where one was.
- Images in a chat: a chat request whose model is an image model, or that asks with `modalities: ["image"]`, gets an
  image back in its own format (OpenAI's `message.images`, Anthropic `image` blocks, Responses `image_generation_call`),
  streamed or not. The latest user message is the prompt; its images, or else the assistant's last image, are changed,
  so a thread refines one picture turn by turn. Every image model works, image-only ones included; `image_config` takes
  the images API's options (decision 89).
- `meritorder image PROMPT [--edit FILE ...] -o out.png`: an image from a prompt, or images changed by one, from a shell.
- Every endpoint is provider-neutral (decision 88; docs/reference/architecture.md#provider-neutral-by-design). Each kind's
  standard options are declared per provider and per model (`capabilities.py`, a model's `features`); a request asking
  for one a model can't honor goes to a route that can, or is refused naming the option and the models that can, never
  served without it. `/v1/capabilities` lists every kind's standard options and each model's features (also `/v1/routes`,
  the Models page, the config editor). `provider_options` passes a provider's own options through on every media
  endpoint, tagged on the ledger. The shipped OpenAI transcription models declare what OpenAI's API takes from each.
- A PDF in a chat request routed to Gemini on Vertex AI's OpenAI-compatible endpoint is sent as an `image_url` data
  URL, which that endpoint reads; it refused the `file` part the gateway sent before.
- OCR on any provider: Azure Document Intelligence (`azure-read`, `azure-layout`, on the Foundry key; off until
  `MERITORDER_AZURE_DOCINTEL=true`) and any chat model that reads images and PDFs (`gemini-ocr`, `claude-ocr`, or an OCR
  model on your own vLLM), beside Mistral. One reply for all: `bbox` (0 to 1) beside the pixel coordinates on every
  block, word and image, and `include_words` for every word with its box and confidence. Response headers name the
  provider and what the reply contains. `meritorder ocr --words --provider-option KEY=VALUE`.
- A chat request carrying images, PDFs, audio or video goes, under `auto` and tiers, only to models that read them:
  the others are ruled out as a too-small window is, and with none at the level the best that does is taken. What each
  model reads (`inputs`) comes from OpenRouter's and LiteLLM's lists, or the config; `/v1/models`, `/v1/routes`, the
  Models page and the config editor show it (decision 87). A media model named on a chat endpoint now gets an error
  naming its endpoint, not "an embedding model".
- Rerank: `POST /v1/rerank` (and `/v2/rerank`), Cohere's API, which Jina, vLLM, OpenRouter and LiteLLM share. Cohere Rerank
  5 Pro and Fast, Voyage Rerank 3 and Qwen3 Reranker through OpenRouter (prices from its rerank list, cost as reported),
  and Cohere's, Voyage's and Jina's own APIs once their keys are set. Priced by token or per search. No model means the
  `rerank` tier (decision 86).
- Images: `POST /v1/images/generations` and `/v1/images/edits`, OpenAI's API (JSON or its multipart upload), on OpenAI
  (GPT Image 2.6 Sunburst and Flare), Gemini (Nano Banana 2.1, 3.1 Flash Image, on the Gemini API or Vertex AI) and
  OpenRouter (FLUX 3.1 and Klein, Seedream 5.5, and the rest of its image models). Priced by token, or by the cost
  OpenRouter reports; OpenRouter image prices are read from its image endpoints list. The most a request can cost is
  worked out from `n`, size and quality first. No model means the `image` tier (decision 86).
- Text to speech: `POST /v1/audio/speech`, OpenAI's API, on Mistral (Voxtral TTS, per character) and Gemini (3.8 Flash
  and Flash Lite TTS on the Gemini API or Vertex AI, by token; WAV or PCM), and any OpenAI-shaped speech server. A
  model's `defaults` fill fields a request leaves out (Voxtral's voice). Secret scanning covers the text. No model means
  the `speech` tier (decision 86).
- A kind's tier (`embed`, `ocr`, `transcription`, `speech`, ...) picks the cheapest model with a backend that's on: a
  cheaper model whose backends are all off (no key) no longer wins it and leaves the tier with nowhere to go.
- Speech to text: `POST /v1/audio/transcriptions`, OpenAI's API (so its SDKs and LiteLLM work), on OpenAI (GPT
  Transcribe, GPT-4o Transcribe Diarize) and Mistral (Voxtral Small and Mini Transcribe 3). Every response format
  works on both: the gateway writes subtitles and speaker segments from Voxtral's JSON. Priced by the second of audio, or
  by token where the provider bills tokens; the audio's length is read from the file first, so the per-request limit
  holds. `meritorder transcribe FILE` for agents; screening counts its output as untrusted. No model means the new
  `transcription` tier, the cheapest (decision 86).
- The groundwork for media endpoints (`media.py`): model kinds `transcription`, `speech`, `image` and `rerank`, each
  with a tier; prices per second, character, image and search, and per token of images and audio, read from LiteLLM's
  list; a `units` column on the ledger (migration 29, ClickHouse and Parquet included) shown in Reports by model,
  Requests and the live feed; the Models page and the config editor show and edit them.
- Bedrock routes only for models its Messages API serves: Claude Opus 5.5 stays; Haiku 5.5, Sonnet 5.5 and Fable
  5.2 are gone, since `bedrock-mantle` answered "does not exist" for them in every region checked (2 Dec). They still
  go to Anthropic, Foundry, Vertex AI and OpenRouter.
- Agents sign in to the MCP gateway in the browser (OAuth 2.1): `claude mcp login <server>` or `codex mcp login <server>`
  opens the console, the person approves it, and the agent gets an hour's access token and a refresh token that work
  only on `/mcp/<server>`. No key in the agent's config. A sign-in lasts `auth.agent_sign_in_days` (30); My usage lists
  them, with Sign out; disabling the person or a new password ends them. Loopback redirects only. The Tools page shows
  the new commands (decision 85). Needs migration 28.
- Limits on particular MCP tools, per team (`mcp.tool_limits`): each person's calls of a server/tool glob a minute, an
  hour or a day (`{tools: "github/create_*", calls: 20, per: hour}`). Over a limit, the call gets an error result and
  never reaches the server. Edited under Config → Teams (decision 75).
- Models after untrusted content, per team (`screening.untrusted_models`): once a session has read a web page, a search
  result or a document, `auto` and tiers send it only to the listed models (those that resist prompt injection best),
  mid-task too. Never refuses: what they can't take goes where it would have, tagged. Tag `untrusted_route`; Reports →
  Security shows it (decision 84). Screening now runs before routing.
- Work types per team (`teams[].classification.types`, Config → Teams → Work types): a team's own kinds of work, tried
  before the shared ones; one named like a shared type replaces it for that team. Labels and the embedding classifier
  use the team's list (decision 78).
- The Work report reads ClickHouse when it's set up (`reporting.clickhouse`), like other tag breakdowns: tasks are
  grouped there instead of in Postgres, with the same answers (compared against Postgres in CI). Labels stay in Postgres.
- Compose: Postgres, Redis, ClickHouse and Caddy restart with Docker (`restart: unless-stopped`), so the stack comes back
  whole after Docker or the machine restarts; before, the gateway, worker and controller restarted against a stopped
  Postgres until it was started by hand.
- Screening also decodes percent-encoding and `\x`, `\u` and octal escapes (`printf '\x63\x75...' | bash`), and reads
  Codex's `apply_patch` for the files it writes: a patch to `.codex/config.toml`, `.claude/settings.json`, pi's settings
  or extensions, a git hook or a CI workflow is a `config_write`, held back by `screening.tool_calls` like an Edit to
  one (decisions 80, 81).
- Security audit per team (`audit`, off, with a required cap): a cheap model checks a sample of the untrusted content
  agents read for prompt injection, in the background. Reports → Security (`GET /v1/reports/security`) shows screening's
  findings, redactions, held-back calls, moderation and each team's injection rate (decision 83). Needs migration 27.
- Moderation per team (`moderation.mode`): OpenAI's free moderation endpoint reads each task's first prompt. Shadow runs
  it beside the model call and records the categories; route sends flagged tasks only to `safe_models`; refuse refuses
  them. A failed or late check never stops a request (decision 82).
- Screening reads through base64 and hex: keys and shell commands hidden in them are found (`encoded_secret`,
  `encoded_pipe_to_shell`, ...), and redaction replaces an encoded secret whole. New kinds: `decode_to_shell`
  (`base64 -d | sh`) and `homoglyph` (Latin mixed with Cyrillic or Greek in a word) (decision 81).
- Risky tool calls in models' answers, per team (`screening.tool_calls`: `after_untrusted` or `always`): a call the
  screening rules mark risky (`curl | sh`, uploads, credential reads, config writes, a key in its arguments) is replaced
  with a short notice before the agent gets it, in streams too; the turn then ends so the person sees why. Secrets the
  model writes are counted (`screen_response`). Tagged `screen_blocked` (decision 80).
- Secrets in requests, per team (`screening.secrets`): `redact` replaces each key, token, private key or database
  password with a marker that's the same every turn (so prompt caches keep hitting) before the request is routed;
  `block` refuses a request whose new messages carry one. Prompts, tool results, tool calls, embedding inputs,
  `count_tokens` and batches; tagged `screen_redacted` (decision 79). Request screening's settings are now on the
  console (Configuration → Teams).
- Work types for reports: each task (a prompt and every request an agent sends for it) is labeled once with what it asks
  for (review, tests, bugfix, feature, ...), and its requests carry `task`, `work`, `work_by` and `work_did` (what the
  agent did: edits by kind of file, test and build runs). Each team picks the rules (the default, free), embeddings
  (any embedding model the gateway routes), or off; a cheap model can label a sample, under a monthly cap, to show
  how often each is right and to teach the embeddings. Reports → Work and `GET /v1/reports/work`; the types are
  editable under Configuration → Reporting (decision 78). Needs migration 26 (`meritorder migrate`).
- `meritorder embedder`: Model2Vec's static embedding models on CPU behind OpenAI's embeddings API, free and local
  (`potion-base-32m`, `potion-base-8m`; Compose `--profile embedder`, Helm `embedder.enabled`). The work classifier's
  default model, and an embedding model anything can use through `/v1/embeddings`. The default image now carries the
  `embedder` extra (numpy and tokenizers, no torch).
- OCR: `POST /v1/ocr` reads a document or image into text, speaking Mistral's OCR API (blocks, tables, confidence scores
  and annotations when asked), plus a multipart upload, `text` in the reply, and `Accept: text/markdown`. OCR models are
  priced per page from LiteLLM's list and routed like embeddings; `meritorder ocr FILE` from the CLI. Ships Mistral OCR
  4.1 and 3, and OCR 4.0 in Foundry. The ledger records pages (decision 77). Needs migration 25 (`meritorder migrate`).
- Older model names (`claude-sonnet-4-5`) get the model's current version, as before, now as a setting
  (`routing.upgrade_versions`, on; Configuration → Routing) and said on the response (`x-meritorder-upgraded-from`).
  Off, other versions get a 404 naming the current one.
- Fixed: requests with an old thinking budget (`thinking: {type: enabled}`) or thinking off, sent to a Claude model that
  refuses them (Opus 4.7 and later, Sonnet and Haiku 5 and later, Fable), failed with a 400 and were retried elsewhere.
  They're now sent as adaptive thinking at a matching effort.
- What agents bring, per team (`agent_tools`): the MCP servers, tools and skills Claude Code, Codex and pi offer the
  model, read from their requests. Shadow lists them on the Tools page and tags requests; enforce leaves out what the
  team doesn't allow, the same way every turn so prompt caches keep hitting (decision 76).
- MCP servers and each team's MCP access are set on the console: Configuration → MCP, and the team's settings.
- An MCP gateway: register MCP servers once (`mcp.servers`, with the gateway's credential or each person's own) and
  agents reach them at `/mcp/<server>` with their Merit Order key. Per-team server and tool allow-lists, tool
  definitions pinned with admin approval of changes, keys in tool arguments and results recorded or blocked, a
  per-person call limit, and a log of every call (never its arguments or results) on the console's new Tools page
  (decision 75). Needs migration 24 (`meritorder migrate`).
- Contributions now need a signed CLA (CLA.md); DCO sign-off is no longer required.
- People sign in to the console as themselves: an email address and password kept by Merit Order (invited with a
  one-time link from the People page, or `meritorder accounts create`), with a session in an HttpOnly cookie. API keys
  are for harnesses and services; one typed into the console opens a session tied to it, and the browser no longer
  stores it. Signing out ends the session on the gateway (decision 69). Needs migration 21 (`meritorder migrate`).
- The release workflow verifies each image it publishes (signature from this workflow on a tag, SBOM, provenance), and
  docs/07 says how to verify an image yourself.
- Budget step-down, per team (`budget_step_down`): from a share of any budget spent, new `auto` and tier tasks go to
  cheaper models instead of being refused at 100%, with an optional grace past the team's and people's budgets;
  tagged `budget_step_down` (decision 74).
- Two-factor sign-in for local accounts: authenticator-app codes and ten recovery codes, in the console and
  `meritorder login`; an admin can reset it for someone who lost their device. `MERITORDER_AUTH_KEY` seals the secrets
  (decision 73). Needs migration 23.
- Named tiers (`frontier`, `standard`, `cheap`, `embed`) a caller asks for by name; per-backend `provider`,
  `zero_retention` and `trains_on_data`; a caller's data policy per request (`X-MeritOrder-Allowed-Providers`,
  `X-MeritOrder-Zero-Retention: required`, refused with `403 data_policy`); `GET /v1/routes` lists each tier's candidates
  with providers, prices and data facts (decision 72).
- When a console session ends (expired, signed out elsewhere, disabled), the console goes back to its sign-in page and
  says why, instead of showing errors on every panel; signing in again returns to the same page.
- The console shows people by name or email address everywhere (header, reports, requests, keys, batches, GPUs,
  dispatch), never an identity provider's GUID; `GET /v1/reports/people` gives the names a viewer may see.
- Request screening, per team, in shadow mode (`screening.mode: shadow`): hidden Unicode, keys in prompts and tool
  calls, risky tool calls (download piped to a shell, uploads, DNS exfiltration, credential reads, config writes),
  image links with data, and untrusted web content marking a session; recorded as `screen` tags and
  `meritorder_screening_findings_total`, nothing blocked (decision 71).
- Console sign-in hardened after a security review: passwords only for accounts invited by email; a team lead's link
  can't lead to more than the user role; resets revoke `meritorder login` keys; parallel attempts count against the
  limit; link tokens out of URLs; `__Host-` session cookie over HTTPS. Needs migration 22.
- Claude Code's agent labels are recorded as tags (`cc_agent`, `cc_parent_agent`, `cc_agent_type`, `cc_request_class`),
  so reports show what each subagent and kind of request cost. A request carries up to 32 tags (was 10).
  `GET /v1/capabilities` tells a service built on the gateway (Blackstart) how usage, cost, attribution, cache
  affinity and embeddings work here (decision 70).
- The console signs in with your organization's SSO (Entra, Google, any OIDC provider) through a "Sign in with …"
  button: the authorization-code flow with PKCE. Register `<gateway>/auth/sso/callback` as a redirect URI; Google needs
  a Web application client (`MERITORDER_OIDC_BROWSER_CLIENT_ID`, `MERITORDER_OIDC_BROWSER_CLIENT_SECRET`).
  `meritorder login` asks for your email address and password on gateways without SSO.

## 0.0.1 (2026-11-15)

The first public release. Merit Order is an LLM gateway: your tools send requests to it as they would to OpenAI or
Anthropic, and it sends each one to the cheapest model and provider good enough for the work, keeps a ledger of what
everything cost and saved, and can run open models on your own GPUs when that's cheaper.

**This is pre-production.** Most of it is tested only against mocks: payloads written from each provider's docs, a
fake vLLM, and in-memory or CI-run Postgres and Redis. It has run for real against OpenRouter, Anthropic and OpenAI,
with Claude Code, in Docker Compose, with GPUs on a local kind cluster, and with one SkyPilot replica on a Lambda GPU.
Everything else (other providers, the rest of the GPU cycle on real clouds, Entra and Google sign-in, batch APIs,
bills) still needs a live check; `docs/README.md` lists what's been verified, and `ROADMAP.md` what 0.1.0 needs.
Licensed under the GNU AGPL-3.0-only.

### Using it

- **Speaks the APIs your tools already use:** OpenAI Chat Completions and Responses, Anthropic Messages, and
  embeddings, streamed or not. A request in one format can go to a provider that speaks another; the gateway
  translates both ways. Works unchanged with Claude Code, Codex CLI, pi, and the OpenAI and Anthropic SDKs
  (`meritorder setup claude-code`, `setup codex`, `setup pi`).
- **Ask for a model, or for `auto`.** A named model is never silently swapped (substituting a model that has nowhere
  to run is opt-in, and never to a weaker one). With `auto`, the gateway picks.
- **Backends:** Anthropic, Amazon Bedrock, Microsoft Foundry, Vertex AI, the Gemini API (its native API, which keeps
  thought signatures and cached-token counts), Azure OpenAI, OpenAI (through its Responses API, so GPT tool calls with
  reasoning work), OpenRouter, xAI, DeepSeek, Moonshot, Z.ai, MiniMax, Mistral, and any OpenAI-compatible server. Bedrock,
  Vertex and Azure work keyless with workload identity.
- **Models as of November 2026:** Claude Fable 5.2, Opus 5.5, Sonnet 5.5 and Haiku 5.5; GPT-6 Astra, GPT-6.1 Sol,
  GPT-6.1 Terra and GPT-6 Luna; Gemini 4 Carbon and Argon, 3.8 Flash and 3.5 Flash-Lite; Grok 4.7; DeepSeek V4.1
  Flash; Mistral's models; and open models (Qwen, Kimi and others) on OpenRouter or your own GPUs.
- **The Responses API in full:** stored mode, opt-in per team with a retention you set (`previous_response_id`,
  conversations, background responses; the gateway keeps the conversation sealed with AES-GCM, decision 51); the
  WebSocket transport at `/v1/responses` that Codex CLI chains over; `/v1/responses/compact`, whose summary any
  backend can read; and `/v1/responses/input_tokens` (decision 54).
- **Codex CLI's own tools on every backend:** `apply_patch` and Codex's other custom tools, namespaced tools (subagents,
  MCP servers), tool search and local shell reach Claude and Chat Completions backends as function tools, and come back
  in Codex's own shapes. Claude (not on Bedrock) gets live web search as its own server tool. Hosted tools with no
  equivalent are left out and named in `x-meritorder-dropped-tools` (decision 57).
- **Batches:** OpenAI's `/v1/files` and `/v1/batches` and Anthropic's Message Batches, for work that can wait a day
  at about half price. Each request is routed on its own to a provider's batch API (Anthropic, OpenAI, Azure, Gemini,
  Bedrock, Vertex AI, Mistral, Moonshot, xAI, OpenRouter), or runs in the headroom of GPUs you already pay for, at low
  priority (decision 49). Batch work never starts a GPU.

### How it routes

- **Levels from the work.** Each `auto` request gets a level, 1 to 5, for coding or general work, from its wording,
  its tools and the client's hint headers, never from how long the conversation is. Tools say the work is coding; the
  task's wording says how hard (decision 61). The rules are configurable (`routing.levels`), and every request records
  why it got its level and model.
- **Scores from public benchmarks.** Each model's 1-5 score is its chance of solving a task as hard as FrontierSWE,
  from Epoch AI's data, against a fixed bar: 5 is what the best model solved on 12 November 2026, so a new, stronger
  model doesn't lower everyone else's score (decision 58). The Artificial Analysis index is the alternative. Refreshed
  daily.
- **Cheapest for the rest of the session.** The router prices each route for the rest of the conversation, counting
  what it costs to rebuild a prompt cache before moving a session, and leaves a session where its cache is unless a
  move clearly pays (decision 6). It also counts what a 5-minute cache loses when people pause, from each team's own
  pauses (decision 60). Prices are live, from OpenRouter's catalog and LiteLLM's list, long-prompt tiers included.
- **The lowest expected total cost to finish the task, by default.** A model's expected cost is its try plus its
  chance of failing times what a failure would put at stake: a person's time, $1 for a failed level-5 agent task by
  default, a third as much for each level below, and less for a short request (decisions 62 and 67). Easy work goes to
  the cheapest model that meets its level; hard work pays for a better chance. On the routing simulator it spends 60%
  less per finished task than the plain threshold, and no more than the threshold on any kind of work.
- **Speed and failover.** Routes that cost about the same go to the faster one, measured from real replies
  (`balanced` and `speed` priorities pay more for speed). Failover catches errors before and after the first byte,
  skips a busy model on one backend for the provider's `Retry-After`, and alerts on outages.
- **Opt-in extras:** the plain threshold (the cheapest model at or above the level) or expected cost per solved
  task (decision 43) in place of the default; escalation to a stronger model inside a failing task; a learned router
  that corrects the rules' level from your own traffic's outcomes, run in shadow mode first (decision 44), with judged
  labels from a stronger model and a judge (decision 52); refusal retries and automatic reasoning effort for `auto`.
- **Your own traffic as the benchmark (opt-in).** Exploration sends a few of a team's new tasks one level up or down
  (decision 59). Coding outcome signals come from what the agent's tool results show: tests and builds, fix loops,
  corrections. Reports → Levels then says, per level, whether it's too high or too low for the work, and an admin
  can apply its recommendation.
- **Long conversations** that outgrow a model's window move to one with room, at the same level, even mid-task.

### Caching and sessions

- Prompt caching turned on where the client didn't ask for it, without rewriting history; Claude through OpenRouter
  is cached too. Claude's 1-hour cache from a session's second turn on the backends set to an hour, priced at its own
  write price (decision 53).
- Sessions keep their model within a task. Claude Code's subagents and side requests keep their own routing state,
  and its titles, summaries and compactions are capped at lower levels.
- Compression of tool results: rule-based by default, and opt-in model-based (LLMLingua-2) as its own
  `meritorder compressor` service. Each result is decided once and stored by content hash, so the prompt cache holds.
- An opt-in response cache.

### Your own GPUs

- A capacity controller starts and stops vLLM on cloud GPUs through SkyPilot (one plain cluster per replica, on
  every cloud where SkyPilot can run a Docker image and have the machine delete itself), or on your own Kubernetes
  cluster through KServe or llm-d, when demand makes them cheaper than the APIs; prices come from SkyPilot's catalog
  or the node types you list.
- A cloud replica stops itself when its controller stops renewing a lease, so a GPU can't keep billing after the
  controller is gone (decision 56).
- GPUs are priced by how busy they are, so spare capacity is used first, and a full GPU queues work only as a last
  resort. The gateway sends a session back to the replica that holds its KV cache.
- The console shows each deployment and replica, its cost and sessions, and lets admins stop, drain and pin them.
  Models → GPU break-even shows the traffic a replica needs to pay for itself.

### Spend, savings and reports

- Budgets per organization, GPU fleet, team, person and session; rate limits; a per-request cost limit. Evals and
  judged labels warn before they spend and have a spending cap.
- A ledger row per request, with what it would have cost on the team's baseline model, and the savings split by
  cause: routing, caching, self-hosting, batch discount, compression, response cache.
- Reports in the console and API; CSV, JSONL and Parquet export; alerts and weekly digests to a webhook; Prometheus
  metrics with a Grafana dashboard; OpenTelemetry traces. An optional ClickHouse copy of the ledger for very large
  deployments (decision 47).
- Bills checked against the ledger every 6 hours, by provider, model and day: Anthropic, OpenAI, AWS (Cost Explorer
  or CUR 2.0), GCP's billing export, Azure (Cost Management or its exports), and GPU time by tag.

### Evals

- `meritorder eval` and the console's Models → Evals page measure models on graded suites: `starter`, `frontier`
  (code checked by hidden tests in a sandbox, tool use, long documents, judged open-ended work), and `codebase` (26 real
  changes from this repository's history, graded like SWE-bench). Scores can be applied as a config version.

### Identity and access

- Microsoft Entra ID and Google Workspace sign-in (generic OIDC), exchanged for short-lived keys; groups (Entra's, or
  Google Groups through the Cloud Identity API) map to teams and roles; SCIM provisioning. Roles: user, team lead,
  finance, admin.

### Running it

- Docker Compose and a Helm chart (External Secrets, Reloader, workload identity). Multi-arch images on GHCR with an
  SBOM and provenance, signed with cosign: `ghcr.io/therick/meritorder:0.0.1`, `-gpu` and `-compressor`.
- The configuration lives in Postgres as versions, edited in the console and followed by every process; the YAML file
  is where it starts.
- **Python 3.14.** The images (`python:3.14-slim`, including SkyPilot's environment in `-gpu` and torch and LLMLingua
  in `-compressor`) and CI run on Python 3.14. Python 3.12 and 3.13 still work (`requires-python = ">=3.12"`), and a CI
  job runs the tests on 3.12.

### Changes in the last days before release

**APIs and Codex CLI**

- **The Responses API over WebSocket (decision 54).** Codex CLI talks to `wss://<gateway>/v1/responses`. Each
  turn goes through the same path as `POST /v1/responses`: auth, budgets, routing, the ledger. Without stored mode, a
  connection chains its turns from memory until it closes. Upstream calls stay HTTP.
- **Compaction and token counts.** `POST /v1/responses/compact` writes the summary with a routed model, and any
  backend can read it on the next turn. `POST /v1/responses/input_tokens` returns the gateway's estimate.
- **Codex CLI's sessions.** Its `session-id` header now groups requests into a session, and a subagent's
  `thread-id` gets its own routing state. `meritorder setup codex` writes a WebSocket provider into Codex's
  `config.toml`.
- **Codex CLI's tools (decision 57).** `apply_patch` (with its grammar in the description), Code Mode's `exec`,
  namespaced tools, tool search, local shell and `additional_tools` now reach Claude and Chat Completions backends as
  function tools. Their calls go back to Codex in its own shapes, and the history converts to the same bytes every
  turn, so the prompt cache holds. Claude (not Bedrock) gets live web search. Other hosted tools are left out, named in
  `x-meritorder-dropped-tools`, and logged. Fixed: in a Claude stream, a server tool's arguments were added to the
  first client tool call.

**Routing**

- **A fixed score bar (decision 58).** Scores used to be relative to the best model, so a stronger release
  lowered every other score and moved unchanged work to dearer models. Now `quality.scale: absolute` (the default)
  measures every model against a fixed anchor: what Claude Fable 5.2 solved on 12 November 2026. No score changed on
  the day of the switch. Configs that set `best` or `range` keep them.
- **Exploration (decision 59).** Opt-in per team, off by default, and only while the learned router is on.
  About 4% of a team's new tasks with no warm cache go one level up or down, at random. It never applies to a named model, a client's `X-Route-Floor`, batches,
  evals or pinned backends, never goes outside the team's models, and never goes up past 90% of a budget. A model that
  becomes the cheapest at a level, or newly qualifies for it, is tried first: on exploring teams it gets 20% of that
  level's task starts (a canary) until it has 30 outcomes there or 14 days have passed, and an alert says so.
- **Coding outcome signals.** From Claude Code's, Codex's and pi's tool calls and results: tests and builds
  after the last edit, fix loops, turns and tokens to the end of a task, and a correction in the next prompt. Only
  counts, flags and rule names are kept. They feed the learned router's labels.
- **Is each level right for the work?.** Reports → Levels shows, per task type and level, the success rate of
  each exploration arm, weighted by its chance, and says whether the level looks too high or too low, once each side
  has 200 task starts. *Apply* writes `routing.level_map` as a new config version; with
  `routing.benchmark.auto_apply`, the worker applies it when the learned router agrees. Alerts go to the webhook.
- **A first turn's cache estimate counts pauses (decision 60).** A later turn after a 5 to 60 minute pause
  rebuilds a 5-minute cache but not an hour's. The router counts each team's own pause share (one turn in ten until it
  has data), so a new Claude Haiku session now starts on the direct Claude backends at the default `cost` priority.
- **docs/00's numbers recomputed from the code.**

**Your own GPUs**

- **SkyPilot as plain clusters (decision 56).** One SkyPilot cluster per replica, named for the install and the
  deployment, in place of SkyServe and its always-on controller VM. Each replica is priced at its own catalog price.
- **A keyed gate.** A small gate in front of vLLM is the only thing on the open port. It lets in only the
  deployment's key, on every path, and knows only the key's hash, so the key never passes through SkyPilot.
- **A dead-man lease.** The controller renews each replica's lease every cycle. When it runs out (15 minutes),
  the gate stops vLLM, the task ends, and SkyPilot's autodown deletes the machine 5 minutes later.
- **A sweep.** Every cycle and at startup, this install's clusters that no deployment wants are torn down and
  logged.
- **Every cloud SkyPilot supports.** Audited from SkyPilot 0.14.2's source, cloud by cloud (docs/05, "Which
  clouds"). Replicas run on AWS, GCP, Azure, Lambda, RunPod, Nebius, Kubernetes (CoreWeave included), Vast, Fluidstack,
  Paperspace, DigitalOcean, Mithril, Seeweb and Slurm with Pyxis. Clouds where SkyPilot can't run a Docker image or
  make the machine delete itself are refused when the config loads, with the reason. Vast, Mithril and Slurm replicas
  are reached through an SSH tunnel. The config load warns about long-lived keys SkyPilot copies to replicas, and about
  spot machines that stop instead of being deleted (Azure, Nebius).
- **Fixes.** A failed start is torn down before its cooldown, and a failed scale keeps the previous count.
  Regions pair only with their own cloud, so the launch and the price agree. The Helm chart gives the controller a
  writable home and credential mounts.
- **`scripts/skypilot_check.py`** runs one real cycle on any cloud (`--cloud`, `--yes-spend`) and checks afterwards
  that nothing is left. It has started a real replica on Lambda; the full cycle hasn't passed yet.
- **Real NVIDIA drivers.** When a machine's driver is older than the image's CUDA, the replica's gate starts vLLM with
  NVIDIA's forward-compatibility libraries. vLLM's CUDA 12.9 image bundles a torchcodec built for CUDA 13 that stopped
  vLLM from starting; the gate removes an optional package that can't load before it starts vLLM. Both were found on
  Lambda. A replica's failure reason is kept, and a failed start ends its pin.

**Routing**

- **Coding levels from the task's wording (decision 61).** A coding agent sends dozens of tools with every request, so
  the tool count no longer makes a task level 4. "Write tests" or "fix the typo" is coding 2, ordinary work 3, hard
  wording (race condition, migration, security) one or two higher, and the hardest wording ("design a...",
  architecture) 5. A prompt saying the last answer was wrong raises the next task one level. Claude Code's system
  reminders and Codex's AGENTS.md aren't read as the task's wording. `agent_by_tools: true` brings back the old rule.
- **Expected total cost is the default (decision 62).** `auto` picks the model with the lowest expected cost to
  finish the task, a person's time included (`human_cost_usd`, per team on Controls). The chance comes from the
  benchmarks, and from a fitted layer once it has learned from your outcomes and proven itself on held-out tasks. An
  opt-in cascade moves a failing task to a stronger model when that's cheaper than carrying on; it's off by default.
- **What a failure puts at stake (decision 67).** Charging every failure the full person's cost sent trivial work to
  strong models: a one-line question went to GPT-6.1 Terra. Now the person's cost is what a failed level-5 task puts at
  stake, each level below puts a third as much, and a request under 8,000 tokens less; after a correction it counts
  as level 5. The tie band and the margin for moving a session are counted on money only. Every routing reason shows
  the stake.
- **A routing simulator.** `scripts/routing_sim.py` replays thousands of synthetic tasks through the real router and
  pricing, with no model calls, and writes a scorecard (`docs/routing-eval/`). CI runs 1,000 tasks and fails if any
  task class with 20 or more tasks spends more than 10% above the threshold per finished task.

**Your own GPUs: cold starts and safety**

- **Cold starts timed and paid back (decision 63).** The first real start on Lambda (one A10, gpt-oss-20b) took about
  11 minutes, billed and serving nothing. Each start is now timed phase by phase (machine, image, weights, vLLM) and
  shown on the GPUs page. A replica that isn't running yet must pay back its cold start within the hold time before
  demand starts it. An opt-in weights cache (`serve.weights_cache: volume`, Kubernetes and RunPod) keeps the model on a
  volume between starts; its price counts as GPU spend, and only `meritorder gpu volumes delete` removes it.
- **A GPU with no known price never starts.** A billed replica priced at 0 or unknown is never launched, and a
  Kubernetes deployment without a priced node type is refused when the config loads.
- **Kubernetes deployments are stopped and swept.** A deployment dropped or moved by a config change is stopped, and
  each cycle deletes this install's labeled resources that no deployment owns. A stop waits until the pods are gone.
- **Leases hold through outages.** The controller renews leases before it touches Postgres, renews what it can with
  Redis down, and times out a hung SkyPilot call, so a store or SkyPilot outage doesn't stop healthy replicas.
- **Other fixes.** Ending a pin no longer undoes a Stop all. The burn cap counts actual burn, not only the expected
  price. A vLLM that exits after it was ready is torn down at once and relaunched once, then backs off. The controller
  checks every cycle that it still holds its lock, and stops acting if it can't. Draining deployments don't launch.
  GPU time is counted over the whole gap after an outage, not capped at a day.

**Spend, savings and money**

- **GPUs count at what they cost to run (decision 64).** Spend totals, savings, the org budget, alerts, digests,
  reports, CSV, Prometheus and Grafana now include the GPU time the controller accrues, idle and starting included,
  and savings are counted after it, below zero when GPUs cost more than the API calls they replaced (a live day read
  "$0.0001 spent, −95%"; it is $1.62 spent, saved −$1.62). Spend shows as APIs · GPUs. Teams are charged their requests'
  shares of GPU time; the rest is the organization's, "GPU idle, unallocated".
- **One budget total.** Every budget surface (admission, Controls, attention, alerts, the eval budget check) counts the
  same total: the ledger, running batches' reservations (shown on their own) and, for the organization, GPU time.
- **An unknown price is refused, not served free (decision 66).** A request for a model whose routes have no known
  price gets a 503 that says so, and the worker raises an alert. GPU routes are still used: they're charged by GPU
  time.
- **Savings counted once.** A refused attempt no longer counts the baseline twice. Response-cache hits for evals and
  judged labels claim no savings. Compression savings use the long-prompt price when it applies. A GPU batch is
  compared with the provider's real batch price, and a baseline model with no price makes no savings claim.
- **Spend counters checked against the ledger.** Each worker cycle recomputes this month's spend per organization,
  team and person and corrects a Redis counter that stays off. Redis runs without persistence in Compose.
- **Data fixes.** Turning a team's stored mode off deletes its stored content. Rows sealed with a key that's gone no
  longer stall the reseal. A failed batch insert gives its reservation back. Exports are written to a temporary file
  and moved into place. Two people saving the config at once get a conflict instead of one losing the other's changes.

**API fidelity**

- **A broken-off stream is charged an estimate.** When a client disconnects mid-stream, the prompt and the output
  streamed so far are counted and the row is tagged `usage: estimated`, instead of being recorded as nearly free.
- **Files and images cross formats.** PDFs translate between Anthropic, Chat Completions and Responses; images and
  documents in an Anthropic tool result reach OpenAI-format models. File ids that can't cross are refused with a 400.
- **Forced tool choice reaches Claude** where the model allows it, and becomes `auto` with a system-prompt note where
  it doesn't. Refusals reach Responses and Anthropic clients as refusals. A stream that fails mid-way ends with the
  error instead of finishing normally. `count_tokens` answers 404 for an unknown model. Responses usage carries cache
  writes and reasoning tokens. Anthropic server tools dropped on an OpenAI-format backend are named in
  `x-meritorder-dropped-tools`. Cache markers stay on the parts they were on for Claude through OpenRouter.

**Security and robustness (decision 65)**

- **A person's record lowers a key's role, never raises it.** A key keeps the role it was issued with when its person
  is promoted, static keys follow the People page (disabled means refused), and disabled people can't sign in.
- **Tighter access.** Finance can't read the live request feed. Team leads revoke only their own keys and their team's
  user keys, and can't mint keys that never expire. CSV cells that start like a formula are escaped.
- **A config saved from the console reads only allowed secrets.** Key fields may name only provider key variables or
  `MERITORDER_BACKEND_*`, secret files only under `MERITORDER_SECRETS_DIR`, and `${NAME}` only the shipped config's
  names. `MERITORDER_CONFIG_SECRET_ENVS` and `MERITORDER_CONFIG_ENVS` widen the lists.
- **Inputs bounded.** `vllm_args` are validated and quoted, backend answers are capped at 512 MB, the replica gate
  limits waiting connections, SSH tunnels bind to one address, the Responses WebSocket queue is bounded, and batch
  result URLs no longer trust a client's forwarded headers. Bad routing and budget settings are refused when the config
  loads. CI adds `pip-audit`, and the Helm chart an optional NetworkPolicy.

**Console**

- A new look, and Reports → Requests pages through the whole ledger, filtered and sorted on the gateway, with a detail
  drawer and CSV.
- A console demo: the real console built with sample data and no gateway, hosted at https://dev.meritorder.dev.

**Docs and project files**

- **License and project files:** AGPL-3.0-only with a `NOTICE`; CONTRIBUTING (DCO sign-off), a code of conduct,
  SECURITY, issue and PR templates, and CODEOWNERS, so changes to `main` need a maintainer's review under the branch
  protection rules.
- **Docs checked against the code:** every doc checked and corrected, new diagrams, a README and docs
  index for first-time readers, a ROADMAP, and an example AWS account ID in place of a real one.
- **A feature sheet:** [docs/feature-sheet.md](docs/feature-sheet.md), a 5-minute read on how Merit Order saves
  money, how it judges and routes, and how it compares with nine other gateways and routers.

**Release preparation**

- Version 0.0.1 everywhere it's written; a default Helm install pulls the `0.0.1` images the release publishes.
  The release workflow's `-gpu` and `-compressor` images no longer push a plain `latest` over the main image's.
- AGPL-3.0-only recorded as decision 55.
- A "Source" link in the console's footer and `GET /about`, set by `console.source_url` (`MERITORDER_SOURCE_URL`), so
  anyone running a changed version can point it at their own source. The console's build writes its bundled
  packages' licenses to `/ui/third-party-notices.txt`. NOTICE says the `-compressor` image carries NVIDIA's CUDA
  libraries under NVIDIA's license.
- A new Claude session is priced as the gateway sends it: its first turn's cache writes at the 5-minute price, not
  the hour's. A new Claude Haiku session on the direct Claude backends looked 44% dearer than on OpenRouter; now the
  only difference is the hour's premium on later turns, about 5%.
- Batch work a GPU hands to a provider is canceled at the batch's 24-hour deadline if it's still running, so the
  client's deadline holds; OpenRouter, which can't cancel, is no longer a GPU's fallback.
- A GPU without `max_concurrency` whose controller sample is stale still has its queue bounded.
- The level rules read the last messages a person wrote, skipping user messages made only of tool results (the
  learned router's feature version is now 3: retrain it).
- Clearer messages: the Postgres-only admin actions each say what needs it, and the parquet, compressor and tracing
  extras say how to install them from a clone. `meritorder eval` and the API default to the same suites.

### Known limitations

- Not checked against live accounts: providers other than OpenRouter, Anthropic and OpenAI; real cloud GPUs
  beyond one Lambda replica (no scaling, preemption, lease expiry or bill on a real cloud yet, and the per-cloud
  behavior is read from SkyPilot's source); Entra,
  Google sign-in and SCIM; batch APIs; bill sources; the Responses API's stored mode, its WebSocket transport and
  Codex's tools with a real Codex CLI; Claude's web search. They're tested against payloads written from each
  provider's docs.
- What a failure puts at stake was tuned on the routing simulator, not measured on real failures.
- Cost-per-success chances come from benchmark scores, and the learned router's labels from outcome signals and
  judges; neither has been checked against real outcomes. How often the coding signals occur on real agents, and
  whether exploration's 4% reaches 200 task starts per side soon enough, aren't known yet. ClickHouse is measured at 60M rows, not hundreds of
  millions. Model-based compression is measured on the real models, but not for whether agents still succeed.
- The `codebase` eval suite is public now, so models trained after this release may have seen its answers.
- Not built: resuming background Responses streams, and batch embeddings on GPUs.
