# Security

The gateway sees every prompt, tool call and tool result an agent sends, so it's the place to keep data where it
belongs and catch what agents shouldn't do. Every layer here is opt-in per team, and most start in shadow mode: they
record what they would do before anything acts on real traffic.

![The request-security pipeline: decode and normalize, scan for secrets, screen tool calls and untrusted content, with moderation running in parallel, before the model. Risky tool calls in the answer are held back, and a sampled audit runs afterwards. Each layer is opt-in per team and starts in shadow.](../img/security-pipeline.svg)

A team that wants all of it, starting safe:

```yaml
teams:
  platform:
    screening:
      mode: shadow                    # record findings, change nothing
      secrets: redact                 # replace keys before they reach the provider
      tool_calls: after_untrusted     # hold back risky calls after a web fetch or search
      untrusted_models: ["claude-*"]  # route sessions that read untrusted content to these models
    moderation: {mode: shadow}
    audit: {enabled: true, sample_rate: 0.05, max_usd_month: 10}
```

**Reports → Security** (`GET /v1/reports/security`; admins and finance see every team, team leads theirs) puts it
together: requests by screening finding, sessions that read untrusted content, secrets redacted (and written by
models), tool calls held back, moderation's categories, the audit's injection rate, and each team's settings.

## Kill switches

When a key leaks, an agent runs away or a provider misbehaves, an admin stops it on the **Controls** page or from a terminal
([decision 125](../decisions/125-kill-switches-reach-every-gateway.md)):

```bash
meritorder login --admin                                          # once: a sign-in with your admin role
meritorder stop user pat@example.com --reason "lost laptop"
meritorder stop model kimi-k3 --minutes 60                        # runs again by itself
meritorder stop all --reason "incident 4711"
meritorder stop                                                   # what's stopped
meritorder resume all
meritorder resume user pat@example.com
```

| Stop | New requests | Answers under way |
|---|---|---|
| `all`, `user`, `team` | Refused with a 403 and your reason | Cut. Over a WebSocket, the turn under way finishes |
| `model`, `backend` | Go to another model or provider; refused if none can take them, or (403) if they name the stopped model | Finish |
| `tool-server` | Refused | Finish |

- **How fast:** at once on the gateway you reach, and within about two seconds on the others.
- **Batch work on your GPUs** waits while its person, team or model is stopped, and goes on when you lift it, until the batch's
  deadline.
- **What keeps working:** the console and the admin API, so you can lift it. Provider batch jobs already sent keep running,
  and GPUs have [their own switch](gpus.md).
- **It lasts** through restarts and an emptied Redis, until you lift it or its time is up.

**To end credentials** rather than pause someone, `meritorder revoke --user pat@example.com` (or `--team`, or `--everyone --yes`)
ends their keys, console sessions and laptop sign-ins, but not the key or session you run it with. They can sign in again. To keep someone out, disable them on the People
page, or in your identity provider. Keys written in the config file aren't ended; the command names them.

Each of these is in the [audit trail](#audit-trail) and raises an alert.

| What happened | Do |
|---|---|
| A laptop is lost | `revoke --user` |
| Someone's account is taken over | `stop user`, then disable them in the identity provider, then `revoke --user` |
| A service's key is in a public repository | Revoke that key on the Keys page and make another |
| You don't know how far it goes | `stop all`, look at the audit trail, then `revoke --everyone --yes` |

## Audit trail

Every sign-in, and every change to people, keys, settings and GPUs, is recorded with who, when, from where and what
changed, the refused attempts too (from unknown callers, at most 20 a second per process) ([decision 124](../decisions/124-every-change-leaves-a-trail.md)). Nothing to turn on.

| Where | What for |
|---|---|
| **Reports → Audit trail** (admins) | Looking something up: filter by kind and person. `GET /v1/admin/audit` is the same |
| The gateway's log, logger `meritorder.audit` | Your log system (Splunk, Sentinel, Datadog). Set `MERITORDER_LOG_FORMAT=json` for one JSON object a line |
| `GET /v1/admin/audit/export?after=<last id>` | A collector that pulls on a schedule: JSON lines, oldest first |

Events can only be added: Postgres refuses to change or remove them. Whoever owns the database can still get around
that, so for evidence nobody here can touch, send the log to a system they don't run.

These also raise an alert, on the console and the alert webhook: an admin key made, someone made an admin, a change to
`auth`, `backends`, `mcp` or `safeguards`, two-factor reset for someone, a setup key used on the console where SSO is set up, and
ten failed sign-ins in ten minutes from one address or for one account.

Changes made with `meritorder keys` and `meritorder accounts` on the server are recorded too, as `command line`. Direct
changes to the database aren't. Prompts, keys, passwords and links never appear in an event.

### Why was this request refused?

Every answer carries `x-meritorder-request-id`. For a request stopped before it reached a model (a budget, a limit, a
policy, a bad key), **Reports → Refused** finds any of the latest 2,000 by that id, with the reason: admins see all, team leads
their team's. They're also logged, as `meritorder.requests`. A process records at most 20 a second and counts the rest in
`meritorder_rejected_requests_total`. A request that did reach a model is in Reports → Requests.

## Data policy

Each backend says who receives what's sent to it and what your agreement with that provider says, so a caller can keep
some data away from some providers ([decision 72](../decisions/072-tiers-route-listing-data-policy.md)).

| Backend setting | Meaning |
|---|---|
| `provider` | Who receives the data. Default: from the address (`anthropic`, `bedrock`, `azure_openai`, `foundry`, `vertex`, `gemini`, `openai`, `openrouter`, `mistral`, `deepseek`, `xai`, `moonshot`, `zai`, `minimax`); your own GPUs are `self_hosted`; else the backend's name |
| `zero_retention` | `true` if the provider keeps no prompts or outputs under your agreement; `false` if it keeps them; unset is unknown |
| `trains_on_data` | Whether the provider may train on what's sent; unset is unknown |
| `hipaa` | Whether a BAA you signed covers this backend; unset is unknown, and not eligible |

Merit Order never guesses these: retention depends on your contract, not the provider's name. Your own GPUs keep
nothing and train on nothing.

A request can carry the caller's policy:

```http
X-MeritOrder-Allowed-Providers: anthropic, bedrock
X-MeritOrder-Zero-Retention: required
X-MeritOrder-HIPAA: required
```

A team can carry its own, applied to every request whatever its headers say:

```yaml
teams:
  research:
    data_policy:
      allowed_providers: [bedrock, azure_openai]   # default: any provider
      zero_retention: required                     # default: optional
```

Headers can tighten a team's policy and never loosen it: the providers allowed are those both allow, and a requirement
either sets applies. Routes the policy rules out are left out of the choice, as `allowed_backends` would be.

- **Every route refused:** `403` with a message starting `data_policy:` that names each route's reason (and the team:
  `data_policy: no route for this request meets team 'clinic' (with the caller's) data policy (...)`).
- **An allowed route that's only down or busy** is an outage, not a refusal: `auto` moves the session to another
  allowed model, otherwise `503` with `Retry-After`, naming what's wrong and which routes the policy left out.
- **Everything follows it:** embeddings, every request of a batch (headers go on the call that creates it), and the
  gateway's own calls that carry the request's text: `/v1/messages/count_tokens`, [moderation](#moderation), the work
  classifier, the [security audit](#security-audit) and judged labels. With no allowed route, the call isn't made.
- **Checking first:** `GET /v1/routes` shows each tier's candidates with provider, price and these facts (`source`:
  `config`, `self_hosted` or `unknown`), and the caller's team's policy as `team_data_policy`. `GET /v1/capabilities`
  says both are offered.

**HIPAA** adds more: only covered backends on every endpoint, provider-run tools refused, nothing kept by the gateway,
provider error text withheld from logs. It has its own guide: [Speech and HIPAA](speech-and-hipaa.md).

## Request screening

Agents read web pages, run commands and edit files, and the gateway sees every tool call and result. Screening reads
them and records what a security team would want to know. It's per team (`screening.mode: shadow`, off by default) and
shadow only: **nothing is blocked or changed** ([decision 71](../decisions/071-screening-starts-in-shadow.md)). The settings that act are
[secrets](#secrets), [tool calls in answers](#tool-calls-in-answers) and [untrusted models](#models-after-untrusted-content).

Only what's new since the session's last turn is read, so each tool call and result is looked at once. Fixed rules,
no model, well under a millisecond a turn (`meritorder_screening_seconds`), in time proportional to the text. One
request has at most 400,000 characters read (20,000 of each message); past that, the latest messages are read and the
finding is `scan_limit`.

| Kind | What it means |
|---|---|
| `unicode_tags` | Unicode tag characters: invisible to people, read by models ("ASCII smuggling") |
| `unicode_bidi`, `unicode_invisible` | Bidirectional overrides; zero-width characters (not the joiner emoji use) |
| `secret_in_tool_call` | A provider-prefixed key (`sk-ant-`, `ghp_`, `AKIA`, private key blocks…) in a tool call the model made |
| `secret_in_prompt` | Such a key in text going to the provider: a prompt or a tool result |
| `pipe_to_shell` | A download piped into a shell or interpreter (`curl … \| sh`) |
| `decode_to_shell` | Something decoded and run: `base64 -d … \| sh`, `xxd -r \| bash`, `eval "$(… \| base64 -d)"` |
| `encoded_<kind>` | A shell rule's match inside base64 or hex a command carries (`encoded_pipe_to_shell`) |
| `encoded_secret` | A key inside base64 or hex in a prompt or tool result |
| `homoglyph` | A word mixing Latin letters with Cyrillic or Greek ones (`pаypal` with a Cyrillic `а`) |
| `upload` | Data sent out: `curl -d/-F/-T`, `wget --post-*`, `nc host port` |
| `dns_exfil` | `ping`, `dig`, `nslookup`… with command substitution |
| `credential_read` | Reading `.env`, SSH keys, `~/.aws/credentials`, `.netrc`, `.git-credentials`, kube or Docker config |
| `config_write` | Writing agent, editor, git-hook, CI or shell start-up config (`.claude/settings*.json`, `.mcp.json`, `.codex/config.toml`, pi's settings and extensions, `.git/hooks/*`, `.github/workflows/*`, `~/.zshrc`…), by an edit tool, `apply_patch` or a shell redirect |
| `md_image_url` | An image link with a query string in the model's own text: leaks data when a client renders it |
| `after_untrusted` | A risky kind above after the session read untrusted content: the shape of a prompt injection |
| `scan_limit` | More new text than one scan reads; earlier new messages were checked only for untrusted content |

**Untrusted content** is a result from a web fetch or search tool (`WebFetch`, `web_search`, browser tools, MCP fetch
tools), from an MCP server registered with `untrusted_content: true`, or from a shell command running
`meritorder ocr` or `meritorder transcribe`. Once a session has read some, its requests carry `screen_untrusted: 1`.

**Encodings.** Base64 runs (standard and URL-safe) of 24+ characters and hex runs of 32+ are decoded where they turn out to be
text, and read with the same rules ([decision 81](../decisions/081-decode-base64-hex-before-screening.md)). So are runs of 8+ percent-encoded bytes
(`%63%75%72%6C`) and escapes (`\x63`, `\u0063`, octal `\143`) as `printf`, `echo -e` and `$'...'` read them.

**Where it shows.** A request with findings gets a `screen` ledger tag (kinds joined with `+`, e.g.
`after_untrusted+credential_read`): Reports → Breakdown → Tag → `screen`, or the Requests view's `tag=screen`.
`meritorder_screening_findings_total` counts each kind by team. Only kinds and counts are kept, never the text,
command, path or key. A finding about a tool call lands on the next request, when the gateway first sees the call.
Clients and keys can't set or clear these tags.

**Not covered:** injections in prose (published detectors miss most injections against agents and flag up to a third
of ordinary tool output), ROT13, compressed or nested encodings, and redacting a secret that's only percent-encoded or
escaped (found, not replaced).

### Secrets

Keys end up in conversations: a `.env` an agent read, a connection string in a prompt, a token in a command's output.
`screening.secrets` decides what reaches the provider ([decision 79](../decisions/079-secret-redaction-in-requests.md)):

| Setting | What happens |
|---|---|
| `off` (default) | Sent as they are; shadow screening still records `secret_in_prompt` and `secret_in_tool_call` |
| `redact` | Each secret is replaced before the request is routed or sent: `[REDACTED:github:1a2b3c4d]` |
| `block` | A request whose new messages carry one is refused (400, naming the kind and where, never the secret); one already in the history is redacted |

Start with `redact`: it never stops anyone. `block` stops a conversation until the person removes the secret or
rewinds past it.

What's looked for, in the system prompt, every message, tool results and tool calls (the whole history), embedding
inputs, `count_tokens` and batch requests:

- provider-prefixed keys: Anthropic, OpenAI, GitHub, AWS access key ids, Google, Slack, GitLab, Stripe live keys,
  Hugging Face, npm, Merit Order keys, SendGrid;
- private key blocks (the whole block), basic-auth headers, JWTs, Azure storage account keys and SAS signatures;
- the password in a database or queue URL (`postgres://app:…@db`: only the password is replaced);
- any of these inside base64 (a Kubernetes Secret): the whole run is replaced;
- a value assigned to a name like `password`, `secret`, `api_key` or `access_token` that looks random (12+
  characters, 3 bits of entropy each, not a placeholder like `changeme`, `${VAR}` or `os.environ[…]`).

The marker's hex is the start of the secret's SHA-256, so the same secret gets the same marker every turn on every
gateway: the prompt cache keeps hitting and the model can tell two keys apart. Thinking blocks, images, encrypted
reasoning and documents sent as base64, file id or URL aren't changed. Every string in a tool call's input is
scanned, whatever its key. Tagged `screen_redacted`; `meritorder_secrets_redacted_total` and
`meritorder_secrets_blocked_total` count them. About 1.5 ms a turn for a 500 KB conversation, up to 15 ms the first
time a history is seen (`meritorder_secret_scan_seconds`). Not covered: responses (a key the model writes reaches the
client as is), a single text of over 4 million characters, and the MCP gateway, which has `mcp.secrets`.

### Tool calls in answers

Screening sees a tool call on the agent's next request, after it ran. With `screening.tool_calls`, the gateway reads
the model's answer first, and a risky call (`pipe_to_shell`, `upload`, `dns_exfil`, `credential_read`,
`config_write`, `secret_in_tool_call`, `decode_to_shell`, and the `encoded_…` shell kinds) is replaced with a short text: "[Merit Order held back a call to the tool
`Bash` (pipe_to_shell) after this conversation read untrusted content ...]". The agent never runs it, and with no call
left the answer ends as a normal turn, so the person sees why ([decision 80](../decisions/080-risky-tool-calls-held-back.md)).

| Setting | Held back |
|---|---|
| `off` (default) | Nothing |
| `after_untrusted` | Risky calls once the session has read untrusted content: the shape of a prompt injection |
| `always` | Every risky call |

It works on every backend and client format (Claude Code's `Bash`, Codex's `shell`, `exec_command` and
`apply_patch`, pi's tools). In a stream only a tool call is held, until its arguments are complete; text streams as it
comes. Held calls are tagged `screen_blocked` and counted in `meritorder_tool_calls_blocked_total`. Secrets in the
model's own output are counted (tag `screen_response`) and not changed. A command the model disguises from the rules
isn't caught.

### Models after untrusted content

Which model reads a prompt injection matters more than any detector: on AgentDojo with no other defense, one model
followed injected instructions in 1.1% of attacks and another in 47.7% ([decision 84](../decisions/084-injection-resistant-models-after-untrusted.md)). With
`screening.untrusted_models`, once a session has read untrusted content, `auto` and tiers send its requests only to
those models (globs with `!` exclusions, within `allowed_models`). A session on another model moves at its next
request, rebuilding its cache once, and stays.

Requests sent there are tagged `untrusted_route: routed`. A request for a named model goes to it; it and a request none
of the models can take are tagged `untrusted_route: unavailable` and routed as before: this never stops an agent.
`meritorder_untrusted_routes_total` counts both. It doesn't need shadow mode. Pair it with
`tool_calls: after_untrusted`.

## Moderation

Per team, `moderation.mode` has OpenAI's moderation endpoint (`omni-moderation-latest`, free with an OpenAI key,
through the `openai` backend) read what a person wrote, not tool results ([decision 82](../decisions/082-moderation-on-new-prompts.md)). Each
of their messages is read once, newest first, up to `read_chars` (8,000) characters per request. Requests that bring
nothing new from a person (an agent's tool results) aren't sent.

| Mode | What happens |
|---|---|
| `off` (default) | No check |
| `shadow` | Runs beside the model call, changes nothing; the ledger records what it flagged (`moderation: flagged:violence+harassment`) |
| `route` | Routing waits at most `wait_ms` (800); a flagged task goes only to `safe_models` (default `claude-*`, `gpt-*`) for the rest of the task, and is refused if none can take it |
| `refuse` | A flagged task gets a 400 naming the categories |

```yaml
teams:
  support-bots:
    moderation: {mode: route, safe_models: ["claude-*"]}
```

- **Data policy applies.** When the request's [data policy](#data-policy) or `allowed_backends` rules the moderation
  backend out, nothing is sent and the request is tagged `moderation: skipped`. That's no way around it: `refuse`
  then refuses (403 `data_policy:`) and `route` sends the task only to `safe_models`.
- **Failure lets it through.** A check that fails or comes late is tagged `moderation: failed` or `late` and retried
  at the next prompt. `meritorder_moderation_total` counts outcomes. Only categories are kept.
- **Scope.** Chat only (`/v1/messages`, `/v1/chat/completions`, `/v1/responses`). Batches, images, speech,
  transcription, embeddings, rerank and OCR aren't moderated: restrict those models with `allowed_models` where it
  matters.
- `backend` can name another OpenAI-format backend that serves `/moderations` (Azure OpenAI doesn't); `model` another
  version.

## Security audit

Screening sees the shape of an attack, not whether content was one. With `audit` on (per team, off by default, a
monthly cap required), a cheap model (`auto` at level 3 unless `model` is set) checks a sample (`sample_rate`, 5%) of
the untrusted content the team's agents read, in the background, as `security-audit:<team>` (ledger tag
`judged_label: audit`). **The sampled content goes to that model.** Only the verdict is kept (`audit_samples`: team,
tool, injection or not, a short label, whether a risky call followed, cost). Nothing is added to the request
([decision 83](../decisions/083-sampled-audit-of-untrusted-content.md)).

```yaml
teams:
  platform:
    audit: {enabled: true, sample_rate: 0.05, max_usd_month: 10}
```

## MCP gateway

Agents use MCP servers for tools: GitHub, an issue tracker, internal docs. Through the gateway each server is
registered once, with the organization's credential, and people connect to `/mcp/<server>` as themselves. The same
teams and roles apply, and every tool call is logged ([decision 75](../decisions/075-mcp-gateway-with-pinned-tools.md)).

```yaml
mcp:
  servers:
    github:
      url: https://api.githubcopilot.com/mcp/
      description: GitHub, as the org's app
      auth: {type: api_key, value_env: MERITORDER_MCP_GITHUB}   # the gateway's credential; never the caller's key
      pinning: enforce                 # a changed tool is hidden until an admin approves it
    linear:
      url: https://mcp.linear.app/mcp
      auth: {type: forward}            # each person's own token, sent in x-meritorder-mcp-authorization
      untrusted_content: true          # issues are other people's words (request screening marks the session)
  log_days: 90                         # how long the tool-call log is kept
teams:
  web:
    mcp:
      servers: ["*", "!github"]        # which servers the team may use
      tools: ["*", "!linear/delete_*"] # which tools, as server/tool globs
      calls_per_minute: 120            # each person's tool calls, across servers
      tool_limits:                     # each person's calls of particular tools (a call counts against each limit it matches)
        - {tools: "linear/create_*", calls: 20, per: hour}   # per: minute, hour (default) or day
      secrets: block                   # keys in tool arguments and results: off, shadow (default) or block
```

Servers are registered on Config → MCP and each team's access under Teams → "MCP servers through the gateway";
both apply within seconds. `GET /v1/mcp/servers` lists the servers the caller's team may use.

### Connecting an agent

The console's Tools page shows each server's commands. Agents sign in in the browser, as the person, so nobody pastes
a key ([below](#signing-agents-in)).

```bash
claude mcp add --transport http github https://gateway.example.com/mcp/github
claude mcp login github        # or /mcp in a session

codex mcp add github --url https://gateway.example.com/mcp/github
codex mcp login github
```

Scripts and CI send a Merit Order key instead: `--header "Authorization: Bearer $MERITORDER_API_KEY"` for Claude
Code, or in `~/.codex/config.toml`:

```toml
[mcp_servers.github]
url = "https://gateway.example.com/mcp/github"
bearer_token_env_var = "MERITORDER_API_KEY"
```

Name the server in the agent as it's named here, so screening recognizes its tools (`mcp__<server>__<tool>`; a
character a tool name can't hold becomes `_`, and both spellings are recognized).

### How the gateway signs in to a server

| `auth.type` | What the server gets |
|---|---|
| `api_key` | The gateway's own credential, from `value_env` (a saved configuration may read only `MERITORDER_MCP_*`) or `value_file`, in `header` (default `Authorization: Bearer`) |
| `forward` | Each person's own credential, which their agent sends in `forward_header` (default `x-meritorder-mcp-authorization`) and the gateway sends on in `header` |
| `none` (default) | Nothing: an internal server on a private network |

The caller's Merit Order key is never sent on. When a server refuses the gateway (401 or 403), the agent gets a 502
that says so, not a 401 that would look like its own key was wrong.

### What the gateway checks

- **Who may use what.** Tools a team may not use are left out of its tool lists and calls to them refused. An
  exclusion (`!linear/delete_*`) matches whatever the case.
- **Only tools the server lists.** A call is sent only when it names a tool exactly as the server lists it (names
  are kept a day in Redis; otherwise the gateway lists them first). Others are refused (`not_listed`), and so is a
  call when the list can't be read (`list_unavailable`).
- **Pinned definitions.** A tool's name, title, description, schemas and annotations are hashed when first listed. A
  later change (a "rug pull") is recorded as `changed`. With `pinning: enforce` the changed tool is hidden and calls
  refused until an admin approves it on the Tools page; with `new_tools: hold`, new tools wait too. `pinning: shadow`
  (default) records only. The server's `instructions` are pinned the same way, listed as `(server instructions)`.
- **Descriptions that address the model** (`<IMPORTANT>`, "don't tell the user", paths like `~/.ssh`) and hidden
  Unicode are flagged on the Tools page; for prompts and resources they're counted (`meritorder_mcp_findings_total`)
  but not pinned or filtered.
- **Keys** in arguments or results, with the screening patterns. With `secrets: block`, a call carrying one is
  refused and one in a result becomes `[key removed by Merit Order: <kind>]`. Up to 4 MB a request, 32 MB an answer.
- **The request the server gets is the one checked.** The gateway parses, checks and re-serializes it. Anything two
  JSON readers could read differently is refused with a 400: a duplicate key, or a protocol key (`method`, `name`,
  `arguments`, …) in another case. A `tools/call` without an `id`, or a batch reusing an `id`, is refused too.
- **Answers are rewritten too** ([decision 90](../decisions/090-mcp-gateway-rewrites-every-answer.md)): a 2xx that is neither JSON-RPC
  `application/json` nor `text/event-stream` gets a 502, and stream events whose data isn't JSON-RPC are dropped
  (`unreadable_event`). The server's own requests and notifications (sampling, elicitation, progress) pass as they are.
- **Limits.** `calls_per_minute` and `tool_limits` per person; a call refused earlier counts against none.
- **Sessions** are bound to the person who opened them; anyone else gets a 404.

A refused call comes back as a tool result with `isError: true` and the reason, so the agent can tell the person.

**What's kept.** Every tool call: when, who, which server and tool, outcome (ok, tool error, failed, refused),
duration, sizes, and the kinds of anything noticed. Never arguments or results. Admins see every team on the Tools
page, leads their own. `meritorder_mcp_calls_total`, `meritorder_mcp_findings_total` and
`meritorder_mcp_call_seconds` carry the same for alerts.

**Transport.** Streamable HTTP (2025-03-26 and later): POST answered with JSON or an event stream, the GET stream,
and DELETE to end a session. Stdio-only servers need a bridge that serves them over HTTP.

### Signing agents in

An agent that connects without a key gets a 401 whose `WWW-Authenticate` names the gateway's protected-resource
metadata (RFC 9728), and signs in with OAuth 2.1 ([decision 85](../decisions/085-agents-sign-in-with-oauth.md)):

1. It reads `/.well-known/oauth-protected-resource/mcp/<server>` and `/.well-known/oauth-authorization-server`, and
   registers at `/oauth/register`. Nothing is stored: the registration is the `client_id` itself.
2. It opens `/oauth/authorize` in the person's browser, which goes to the console. The person signs in (password or
   SSO), sees which agent asks, for which team and where it returns, and chooses **Allow** or **Deny**.
3. It trades the code at `/oauth/token` (PKCE S256 required) for an access token that lasts an hour and a refresh
   token replaced on each use. The sign-in ends `auth.agent_sign_in_days` (30) after approval.

A sign-in calls every MCP server and tool the person's team may use, as the person, with the same checks and logs. It
follows their record (a team move moves it), at most with the role they had when approving. Its tokens (`mo-mcp-…`)
work only on `/mcp/<server>`, never on models, and are stored as hashes.

It ends with **Sign out** under My usage, `claude mcp logout` (revokes at `/oauth/revoke`), `meritorder revoke`, disabling the person, a
password or two-factor change, or an admin's reset. `codex mcp logout` only deletes Codex's copy. Redirect URIs must
be loopback (`localhost`, `127.0.0.1` or `[::1]`, any port), so web clients that need an `https` redirect aren't
accepted. A console opened with an API key can't approve a sign-in.

Not yet built: the gateway signing in to servers with each person's OAuth tokens, and one endpoint joining several
servers' tools.

## What agents bring

Agents also load MCP servers and skills on the person's machine, which the MCP gateway never sees. Every model request
carries what the agent offers the model, though, so a team's `agent_tools` can limit it there, for Claude Code, Codex
and pi ([decision 76](../decisions/076-what-agents-bring-limited.md)):

```yaml
teams:
  web:
    agent_tools:
      mode: enforce                    # off (default), shadow (list and tag, change nothing) or enforce
      mcp_servers: ["*", "!personal-*"] # MCP servers by the name the agent gives them
      gateway_mcp_only: false          # true: only servers reached through this gateway that the team may use
      tools: ["*", "!WebFetch"]        # the agent's other tools, by name, any case
      skills: ["*", "!deploy-prod"]    # skills by name; [] or ["!*"]: none
```

The console sets the same under Config → Teams → "What agents bring". With the mode on, the Tools page lists
what each team's agents offer and when it was last seen (at most 2,000 names a team; names unseen for 30 days or over
200 characters aren't listed).

| | Claude Code | Codex | pi |
|---|---|---|---|
| MCP tools | `mcp__<server>__<tool>`, also in ToolSearch's list and results (both filtered) | the same, flat or namespaced (both filtered) | none built in |
| Skills | a reminder listing `- name: description`, run with `Skill` | `<skills_instructions>` with `- name: description (file: …)`; `skills.read` | `<available_skills>`, read with `read` |
| Other tools | Bash, Read, Edit, Write, WebFetch, Task… | shell, apply_patch, web_search… | read, bash, edit, write |

**What enforce does.** Disallowed tools leave the request's tool list (a `tool_choice` naming one goes back to auto),
Claude Code's deferred-tool list and ToolSearch results; disallowed skills leave the skill list, and with none
allowed the tool that runs skills goes too. The result is the same every turn, so the prompt cache holds. Tagged
`agent_tools=removed:<n>` (shadow: `would_remove:<n>`); `meritorder_agent_tools_removed_total` counts by team and kind.

**What it can't do.** It limits what the agent is offered, not what a person does: a skill they name themselves
(`/skill`, `$skill`) arrives as their own message, a skill's file can still be read, and an MCP server named like an
allowed one passes. Combine `gateway_mcp_only` with the agents' managed settings pushed by MDM (Claude Code's managed
settings, Codex's `requirements.toml`). Codex's tool search is filtered for backends that don't speak the Responses
API; a Responses backend gets its results as they came.

## Related

- [Access and budgets](access-and-budgets.md): sign-in, roles and spend limits
- [Speech and HIPAA](speech-and-hipaa.md): HIPAA-eligible routing end to end
- [Reporting](reporting.md): the ledger tags these layers write
