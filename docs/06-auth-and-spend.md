# 06 — Auth & spend

This doc covers who can call the gateway (keys, sign-in, teams and roles) and how spend is limited
(budgets, caps, safeguards) and recorded (the ledger).

**What's been checked.** Token verification runs in CI with a real signing key: expired, forged,
wrong audience or issuer, algorithm confusion, and tokens shaped like Google's. Budgets, limits and
safeguards are tested in CI against both in-memory storage and real Redis and Postgres. On 8 December
2026 the console's Entra sign-in and SCIM provisioning were run against a real Entra tenant (a non-gallery
enterprise application, as set up below): sign-in made the record under the object ID with the group's team
and role; provisioning found that record instead of making a second; a group arrived with its `externalId`,
renaming it changed nothing, and leaving it lowered team and role; disabling the person in Entra disabled the
record, ended their session and refused their next sign-in. `meritorder login` (device code) and Entra tokens
used directly as bearer tokens weren't part of that run. Google sign-in and Google Groups have not been run
against a real Workspace domain; those calls are written from Google's docs and tested against mocks.

## Getting a key into pi and Claude Code

Harnesses can't do interactive SSO, so people log in once with the CLI and get a short-lived
**virtual key** tied to their identity. The harness sends it like any API key.

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant CLI as meritorder CLI
    participant E as Entra ID or Google (OIDC)
    participant G as Gateway
    participant P as Postgres

    U->>CLI: meritorder login
    CLI->>E: Device-code flow
    E-->>U: "Go to microsoft.com/devicelogin (or google.com/device), enter code"
    U->>E: Signs in (MFA, conditional access)
    E-->>CLI: ID token (user, groups or verified email)
    CLI->>G: POST /auth/exchange
    G->>G: Verify JWT signature, issuer, audience (Google: domain, verified email)
    opt Google Groups on
        G->>E: Which groups is this person in? (Cloud Identity API)
    end
    G->>P: Map groups or email → team and role
    G->>P: Create virtual key (expires in 30 days)
    G-->>CLI: Virtual key
    CLI->>CLI: Save to ~/.config/meritorder/api_key (mode 600)
    U->>CLI: meritorder setup pi / setup claude-code
```

```bash
meritorder login --gateway https://llm.example.com    # or: meritorder use-key <key from an admin>
meritorder setup pi            # adds a "meritorder" provider to ~/.pi/agent/models.json
meritorder setup claude-code   # points Claude Code at the gateway, starting sessions on auto
meritorder setup claude-code --config-dir ~/.claude-meritorder   # …in a separate Claude Code profile
```

The key is saved to `~/.config/meritorder/api_key` (under `$XDG_CONFIG_HOME` when that's set), with
mode 600, next to `credentials.json`, which also records the gateway URL. Both harness configs read
the key file at request time (`!cat ...` for pi, `apiKeyHelper` for Claude Code), so logging in again
rotates the key without touching them. pi is configured to send its session ID as `x-session-id` and
to add cache breakpoints, which Merit Order uses for sticky routing and caching. `setup pi` keeps the
previous `models.json` as `models.json.bak`. A backup has the mode of the file it copies (a settings file
that is 600 because it holds a token gets a 600 backup), and the key file's folder is 700.

These commands take the gateway's address and the key from `--gateway` and `--key`, from
`MERITORDER_URL` and `MERITORDER_API_KEY` in your shell's environment, or from what `meritorder login`
saved, in that order. They never read a `.env` in the folder you run them in: a repository you cloned
can't choose where your key is sent. (The commands that run or administer an install, such as `serve`,
`worker`, `migrate`, `keys` and `accounts`, do read `.env` there, except for those two variables. A file
you name yourself with `MERITORDER_ENV_FILE` is read by every command.)

`setup --key <key>` saves that key to the key file when it differs from the one there (the harnesses read
the file, not the flag). A harness config that isn't valid JSON or TOML is left as it is, and setup says
which file to fix.

`setup claude-code` writes to Claude Code's settings file: `$CLAUDE_CONFIG_DIR/settings.json` when that's
set, else `~/.claude/settings.json`, or the folder given with `--config-dir` (then start Claude Code
with `CLAUDE_CONFIG_DIR=<folder> claude`). It sets:

| Setting | Value |
|---|---|
| `env.ANTHROPIC_BASE_URL` | the gateway |
| `apiKeyHelper` | `cat ~/.config/meritorder/api_key` |
| `model` | `auto` (`--model <name>` for another model `/v1/models` lists for your key; `--model none` leaves Claude Code's choice) |
| `env.CLAUDE_CODE_MAX_CONTEXT_TOKENS` | the gateway's context window for that model (from `/v1/models`; for `auto`, the largest among the models `auto` can pick for your key), so Claude Code doesn't assume 200,000 for a name it doesn't know |
| `env.ANTHROPIC_CUSTOM_MODEL_OPTION`, `…_NAME` | `auto`, "auto (Merit Order)": adds it to the `/model` picker |
| `env.CLAUDE_CODE_GATEWAY_HINT_HEADERS` | `1`: Claude Code labels side requests and compaction summaries only when asked; Merit Order caps their level (`routing.request_class_levels`) |

For a Claude model name (`claude-…`) the window and picker entries are left out (Claude Code knows those
models) and removed if an earlier setup added them. The previous file is kept as `settings.json.bak`.
With the Merit Order key, Claude Code's requests don't use a claude.ai login: subscription limits don't
apply, and spend is counted here like any other key's.

How the gateway knows who's calling: every request carries a key (`Authorization: Bearer` or
`x-api-key`). The gateway hashes it, looks it up (cached for a minute), and gets the user, team,
and role, which drive budgets, policy, and reports. Unknown, revoked, or expired keys get a 401.

| Client | Auth |
|---|---|
| People in the console | Their account: a password kept here, or SSO ([below](#signing-in-to-the-console)) |
| People with harnesses | `meritorder login` → virtual key (above) |
| Services / apps | An Entra token directly as the bearer token, or a key from `meritorder keys create` |
| Local dev / quickstart | `MERITORDER_DEV_KEY` (static admin key from the environment), until the first admin account exists |

Sign-in switches on when `MERITORDER_OIDC_ISSUER` and `MERITORDER_OIDC_CLIENT_ID` are set. With Entra,
map group IDs to teams and roles in `auth.oidc` in the config; SCIM provisioning (below) disables
people when they leave. Google needs a little more: see [Signing in with Google](#signing-in-with-google),
and [Google Groups](#google-groups) to map Google groups the same way.

**Setting up Entra.** One application does sign-in and SCIM:

1. Entra → Enterprise applications → New application → **Create your own application** → "Integrate any other
   application you don't find in the gallery (Non-gallery)". This makes both the app registration (sign-in) and
   the enterprise application (Provisioning, and who is assigned).
2. `MERITORDER_OIDC_ISSUER=https://login.microsoftonline.com/<tenant-id>/v2.0` and `MERITORDER_OIDC_CLIENT_ID` = the
   app registration's Application (client) ID.
3. App registration → Token configuration → **Add groups claim** → Security groups. Without it the ID token has no
   `groups` claim and `team_from_groups` / `role_from_groups` don't apply at sign-in (SCIM still applies them).
4. App registration → API permissions: if your tenant doesn't let users consent to apps (Enterprise applications →
   Consent and permissions), **Grant admin consent** for Microsoft Graph's `openid`, `profile`, `email` and
   `offline_access`; otherwise people get Entra's "Need admin approval" page instead of signing in.
5. For the console's button, the redirect URI and secret in [SSO in the browser](#sso-in-the-browser); for
   `meritorder login`, Authentication → "Allow public client flows" on.

A person's record is keyed by their object ID (the token's `oid`) and shows their user principal name as the email
address (the `preferred_username` claim): Entra sends no `email` claim for an account without a mailbox.

The issuer must be an `https://` URL, and so must the address it serves its signing keys from: the
configuration doesn't load with a plain `http://` issuer unless it's `localhost` (a test identity
provider). The signing keys are fetched when a token names a key the gateway doesn't know, at most
once every 30 seconds, and again after an hour; a token naming an unknown key in between is refused
without a call to the identity provider.

## Signing in to the console

People sign in to the console as themselves and get a session; keys are for harnesses, CI and services
([decision 69](09-decisions.md#69-people-sign-in-to-the-console-with-an-account-a-password-here-or-sso-not-a-pasted-key-keys-are-for-harnesses-and-services)).

| | Small team, no identity provider | Organization with Entra or Google |
|---|---|---|
| How people sign in | Email address and a password Merit Order keeps; `meritorder login` asks for them | The console's "Sign in with Microsoft / Google / your organization" button; `meritorder login` (device code) |
| How they join | An invite link from an admin or team lead (People → Invite someone) | The first time they sign in (or SCIM provisions them) |
| Forgotten password | An admin's or lead's reset link (People → Password link) | Their identity provider |
| Leaving | Disable them on the People page | Disable or remove them in the identity provider (with SCIM, at once) |
| Turning passwords off | | `auth.local.enabled: false` |

### SSO in the browser

With `auth.oidc` set, the console's sign-in page shows a "Sign in with …" button. It uses OIDC's authorization-code
flow with PKCE: the gateway sends the browser to your identity provider, takes the code back at
`/auth/sso/callback`, checks the ID token (signature, issuer, audience, expiry, the nonce it sent, and for Google the
Workspace domain), and opens a session for the person, created or updated from the same sign-in mappings as
`meritorder login`. A disabled person is refused. The answer is tied to the browser that asked (a short-lived
`mo_sso` cookie) and each sign-in attempt works once, within ten minutes. When a sign-in fails, the gateway sends the
browser back to the sign-in page with a short code (`/ui/#sso-error=expired`), and the console shows its own sentence
for that code, or a general one for anything it doesn't know. No text from the link or from the identity provider is
shown, so a crafted link can't put a message of its own on the sign-in page. The full reason is in the gateway's log.

| Provider | What to register |
|---|---|
| Entra | In the same app registration: Authentication → Add a platform → **Web**, redirect URI `https://<gateway>/auth/sso/callback`, and a client secret (Certificates & secrets) in `MERITORDER_OIDC_BROWSER_CLIENT_SECRET`. Or, without a secret, the redirect URI under **Mobile and desktop applications** (a public client; "Allow public client flows" is already on for `meritorder login`) |
| Google | A second OAuth client of type **Web application** (the device-login client can't do this), with that redirect URI as an authorized redirect URI. Its ID in `MERITORDER_OIDC_BROWSER_CLIENT_ID`, its secret in `MERITORDER_OIDC_BROWSER_CLIENT_SECRET`. Until both are set, the console doesn't show the button |
| Other OIDC providers | A client allowed the authorization-code flow with that redirect URI; its secret if it's confidential |

The gateway builds the redirect URI from the address the browser used (with `X-Forwarded-Proto` and
`X-Forwarded-Host` behind a proxy); set `auth.oidc.redirect_uri` if that isn't what you registered.
`auth.oidc.browser: false` hides the button. Where everyone should use SSO, set `auth.local.enabled: false`: the
password form and invite links go away, and keys still work for harnesses and services.

`meritorder login` signs in with the device-code flow where SSO is set up, and asks for the email address and password
where it isn't (or with `--password`); either way it saves a short-lived key for the harnesses.

**The first admin.** On a new install, either sign in once with the setup key (`MERITORDER_DEV_KEY` in `.env`:
"Sign in with an API key instead") and invite yourself and others from the People page, or create the account
directly:

```bash
docker compose exec gateway meritorder accounts create you@example.com --role admin   # asks for a password
docker compose exec gateway meritorder accounts create pat@example.com --link --url http://localhost:8080   # prints an invite link
docker compose exec gateway meritorder accounts reset pat@example.com --url http://localhost:8080          # prints a reset link
```

`accounts create` for someone who already exists keeps their team and role unless `--team` or `--role` names
new ones. Changing either ends what they had open, as on the People page: open password links, sessions, and
keys from `meritorder login`. With `--link`, someone who has a password gets a reset link. A password is checked
before anything is written (a refused one creates nobody), against `auth.local.min_password_length` as the
gateways have it.

A static admin key from the environment or the config file keeps working after that. Outside a laptop, take it out
once people have their own accounts and restart the gateway: anyone who has it can do anything.

**Sessions.** A session is a random token in an `HttpOnly`, `SameSite=Strict` cookie: `mo_session` over plain HTTP,
and over HTTPS (directly or through a proxy that sets `X-Forwarded-Proto`) `__Host-mo_session`, marked `Secure`, which
no other subdomain can set, so a sibling site can't sign your browser in to an account of its choosing. The gateway keeps only its hash.
It lasts `auth.session_hours` (12 by default). Like a key, it acts as the person's record as it is now, at most a
minute old, so moving, demoting or disabling someone applies to their console sessions too. Signing out ends the
session on the gateway, not only in that browser. When a session ends while the console is open, its next call takes it back to the
sign-in page, which says why; signing in again returns to the page you were on. Changing your password (account menu → Change password) ends your
other sessions; a reset link ends all of them.

**Invite and reset links** work once, for `auth.local.invite_hours` (72 by default). Each person has at most one open
link; making a new one withdraws the old, and so does changing their team, role or access. Merit Order doesn't send
email: the person who makes the link sends it. An admin may make one for anyone; a team lead for people on their own
team with the user role, and to invite someone new to it (not an address that has a static key in the config file:
that person exists already, and only an admin gives them a password). A password set through a team lead's link acts at
most as a user: if the person is promoted later, it stops signing in and they need an admin's link, so whoever chose
it can't follow them up. Open links are listed on the People page, where they can be withdrawn. The link's token goes
in the request body, never a URL, so access logs don't record it.

**Passwords are only for people invited by email.** Someone who signs in with SSO, or who only has a key, can't be
given one (People → Password link refuses, and so does inviting an address an SSO person already has), so removing
them in the identity provider or revoking their key is enough. Inviting someone by email in an organization that also
has SSO gives them a separate, local account; set `auth.local.enabled: false` where that shouldn't happen.

**Passwords** need at least 12 characters (`auth.local.min_password_length`) and no particular mix of characters:
length is what makes a password hard to guess. They're kept as scrypt hashes. Each attempt counts before it's checked
(a right one is taken back off), so after 10 failed sign-ins for one address in 15 minutes, or 30 from one client in a
minute, the gateway answers 429 until the window ends, however many attempts arrive at once. A wrong address gets the
same answer as a wrong password. The per-address limit means anyone can lock a known address out for 15 minutes;
that's the trade for stopping guessing. Behind a proxy, the gateway sees every client as the proxy's address unless
the proxy is trusted (`FORWARDED_ALLOW_IPS`, [07](07-deployment.md)): then the per-client limit applies to everyone at
once. Resetting or changing a password also revokes the keys `meritorder login` got with the old one.

### Two-factor sign-in

People with a password here can turn on two-factor (account menu → Two-factor sign-in): signing in then also takes a
six-digit code from an authenticator app (1Password, Apple Passwords, Google Authenticator, Authy and others), on the
console and in `meritorder login` ([decision 73](09-decisions.md#73-two-factor-sign-in-for-local-accounts-authenticator-codes-and-recovery-codes)).
People who sign in with SSO get two-factor from their identity provider instead.

- **Turning it on** takes a console session opened with your password (or SSO), not an API key or a console
  opened with one: whoever holds one of your keys can't put their own authenticator on your account.
  The console shows a QR code to scan, an `otpauth://` link (opening it on the phone or Mac with the
  app adds the account) and the key to type in; entering the code the app shows turns it on, ends your other sessions, and shows ten recovery codes,
  once. Each recovery code signs you in once in place of a code.
- **Codes:** the standard time-based kind (SHA-1, 6 digits, 30 seconds), accepted one step either side for clock drift;
  each code works once. A wrong code counts against the sign-in limit like a wrong password.
- **A forgotten password** doesn't turn it off: a reset link sets a new password only with a code from the app (or a
  recovery code), whoever made the link, and the code is still asked for at every sign-in after. So a link alone,
  in the hands of the team lead who made it or of someone who read the message it was sent in, doesn't open the account.
- **A lost device:** a recovery code, or an admin's **Reset two-factor** on the People page, which turns it off and ends
  the person's sessions. Team leads can't. Someone who lost both the password and the device needs the admin's reset
  first, then a reset link.
- **Storage:** the authenticator secret has to be read to check a code, so it's sealed (AES-256-GCM, tied to its person)
  with `MERITORDER_AUTH_KEY` when that's set, and stored as it is otherwise; recovery codes are stored as hashes.

**Keys in the console.** "Sign in with an API key instead" still works: the gateway checks the key and opens a
session tied to it, so the browser never stores the key, and revoking the key ends the session. A console that kept
a key from an earlier version trades it for a session the next time it opens, and forgets it.

**Requests the cookie can make.** A browser sends the cookie on its own, so a request made with it that changes
something (anything but `GET`) must also carry the console's `x-meritorder-console` header and, when the browser
says where it came from (`Origin`), come from the gateway's own address. Other sites can't send that header, and
`SameSite=Strict` already keeps the cookie off requests other sites start. Behind a proxy that changes the host
name, have it send `X-Forwarded-Host`. Requests with a key in the `Authorization` header don't need either, and
the proxy's own APIs (`/v1/chat/completions`, `/v1/messages`, …) never accept the cookie.

| Setting | Default | |
|---|---|---|
| `auth.local.enabled` | `true` | Password sign-in and invite links. Off: SSO and keys only |
| `auth.local.min_password_length` | `12` | 8 to 128 |
| `auth.local.invite_hours` | `72` | How long an invite or reset link works |
| `auth.session_hours` | `12` | How long a console sign-in lasts |
| `auth.agent_sign_in_days` | `30` | How long an agent's sign-in to the MCP gateway lasts ([Signing agents in](#signing-agents-in)) |
| `auth.oidc.browser` | `true` | The console's SSO button |
| `auth.oidc.browser_client_id` | `client_id` | The client the browser signs in with (Google: the Web application client) |
| `auth.oidc.browser_client_secret_env` | | The environment variable holding that client's secret (`MERITORDER_OIDC_BROWSER_CLIENT_SECRET` in the shipped config) |
| `auth.oidc.redirect_uri` | the browser's address + `/auth/sso/callback` | Set it if a proxy hides the gateway's public address |

## Data policy

Each backend says who receives what's sent to it and what your agreement with that provider says, so a caller can keep
some data away from some providers ([decision 72](09-decisions.md#72-named-tiers-a-route-listing-and-a-callers-data-policy)).

| Backend setting | |
|---|---|
| `provider` | Who receives the data. Default: from the address (`anthropic`, `bedrock`, `azure_openai`, `foundry`, `vertex`, `gemini`, `openai`, `openrouter`, `mistral`, `deepseek`, `xai`, `moonshot`, `zai`, `minimax`); your own GPUs are `self_hosted`; anything else is the backend's name |
| `zero_retention` | `true` if the provider keeps no prompts or outputs under your agreement (for example Anthropic's or OpenAI's zero-data-retention terms, if you have them); `false` if it keeps them; unset is unknown |
| `trains_on_data` | Whether the provider may train on what's sent; unset is unknown |
| `hipaa` | Whether a BAA you signed covers this backend ([HIPAA](#hipaa)); unset is unknown, and not eligible |

Merit Order never guesses these: retention depends on your contract, not on the provider's name. Your own GPUs keep
nothing and train on nothing.

A request can carry the caller's policy, and a team can carry its own ([below](#a-teams-data-policy)):

```
X-MeritOrder-Allowed-Providers: anthropic, bedrock
X-MeritOrder-Zero-Retention: required
X-MeritOrder-HIPAA: required
```

Routes to other providers, or (with zero retention required) to providers not stated as zero-retention, are left out
of the choice, as a team's `allowed_backends` would be. If the policy refused every route, the request is refused with
`403` and a message starting `data_policy:` that names each route's reason. If a route the policy allows is only down,
busy or being skipped after a failure, that's an outage and not a refusal: `auto` moves a session to another model the
policy allows, and otherwise the answer is a `503` with `Retry-After` that says what's wrong with that route and which
routes the policy left out. Embeddings follow the same rules, and so does every
request of a batch, embeddings included (the headers go on the call that creates the batch).

The gateway's own calls about a request follow its policy too, and the team's `allowed_backends`, since they carry
the request's text: `/v1/messages/count_tokens` (counted by the gateway when no allowed backend can count it),
[moderation](#moderation), the work classifier's embedding and label of the prompt, and the security audit's check of
sampled tool results. Where no allowed route exists, the call isn't made. `GET /v1/routes`
shows each tier's candidates with their provider, price and these facts (with `source`: `config`, `self_hosted` or
`unknown`), so a caller can check its policy before sending; `GET /v1/capabilities` says both are offered.

### A team's data policy

A team can carry a policy of its own, applied to every request of the team whatever its headers say:

```yaml
teams:
  clinic:
    data_policy:
      allowed_providers: [bedrock, azure_openai]   # default: any provider
      zero_retention: required                     # default: optional
      hipaa: required                              # default: optional (see HIPAA, below)
```

A request's headers can tighten it and never loosen it. The providers allowed are those both the team and the header
allow, and a requirement either one sets applies. A header saying `optional`, or naming more providers, changes nothing.
The policy is written into the request's headers once it's authenticated, so every gateway call made about the request
carries it too: count_tokens, moderation, the work classifier, the security audit and judged labels. Refusals name the
team (`data_policy: no route for this request meets team 'clinic' (with the caller's) data policy (...)`).
`GET /v1/routes` shows the caller's team's policy as `team_data_policy`.

### HIPAA

When an application sends protected health information (PHI), for example transcripts of medical or dental visits,
every call that carries it must go only to services covered by a Business Associate Agreement (BAA) you have signed,
and nothing may keep a copy you didn't agree to. Merit Order enforces the routing and keeps no copy of the content
itself. Signing the agreements and configuring the providers is your part; Merit Order can't check either.

**Backends.** A backend is HIPAA-eligible only when you say so:

| Backend setting | |
|---|---|
| `hipaa` | `true` when a BAA you signed covers this backend's account **and** the service is on the provider's HIPAA-eligible list. `false` if not. Unset is unknown, and unknown isn't eligible |
| `batch.hipaa` | `true` when the BAA covers the provider's batch API as well (and, for Bedrock and Vertex AI, the batch bucket is in the covered account). Batches that require HIPAA go only where this is true. Your own GPUs' batch work runs on the deployment, under the backend's `hipaa` |

Merit Order never infers eligibility from the provider's name: one account can be covered and another not, and
providers cover named services, not everything they offer. Your own GPUs are no exception. They keep nothing, but the
machines, disks and network under them must be covered too (by your cloud provider's BAA, or your own controls), so a
self-hosted backend is eligible only when you set `hipaa: true`.

**What you do for each provider** (read each page yourself; coverage changes):

| Provider | What to do | Official page |
|---|---|---|
| OpenAI (`openai`) | An organization admin accepts OpenAI's BAA in the API Platform settings (Settings → Organization → General, HIPAA compliance support; self-serve needs some API usage history). Check OpenAI's list of HIPAA-eligible products and functionality for which endpoints are covered, and agree zero data retention for them where it requires it; then set `zero_retention: true` too | [How can I get a BAA with OpenAI?](https://help.openai.com/en/articles/8660679-how-can-i-get-a-business-associate-agreement-baa-with-openai) |
| Azure OpenAI, Azure AI Speech (`azure_openai`, `foundry`) | Microsoft's BAA is part of the Product Terms / Data Protection Addendum for Azure; confirm the service you use (Azure OpenAI in Foundry, Azure AI Speech) is in scope for HIPAA | [Microsoft: HIPAA and HITECH](https://learn.microsoft.com/en-us/compliance/regulatory/offering-hipaa-hitech) |
| AWS Bedrock, Amazon Transcribe (`bedrock`) | Accept the AWS BAA in AWS Artifact for the account, and use only services on AWS's HIPAA-eligible list (Bedrock and Transcribe are on it) | [AWS HIPAA compliance](https://aws.amazon.com/compliance/hipaa-compliance/), [HIPAA eligible services](https://aws.amazon.com/compliance/hipaa-eligible-services-reference/) |
| Google Vertex AI, Speech-to-Text (`vertex`, `gemini`) | Accept Google Cloud's BAA for the project's account, and check the product is on Google's covered list (Speech-to-Text is; Google lists its generative AI under its current Agent Platform names). Don't opt into Speech-to-Text data logging. The Gemini Developer API (`generativelanguage.googleapis.com`) isn't Google Cloud: check it separately | [Google Cloud: HIPAA](https://docs.cloud.google.com/docs/security/compliance/hipaa) |
| Anthropic (`anthropic`) | The organization's Primary Owner signs Anthropic's BAA, then asks Anthropic's sales team to turn it on for the API. Covered models keep data for 30 days, not zero, so leave `zero_retention` unset (a team that requires both reaches no Anthropic backend). Anthropic's BAA leaves out its Batch, Files and Skills APIs, code execution and web fetch: don't set `batch.hipaa` on an Anthropic backend | [Anthropic: BAAs for commercial customers](https://privacy.claude.com/en/articles/8114513-business-associate-agreements-baa-for-commercial-customers) |

**Requiring it.** The header `X-MeritOrder-HIPAA: required` requires HIPAA for one request. For an application that
handles PHI, set it on the team instead, so a key on that team can't reach an uncovered backend through a missing
header:

```yaml
teams:
  clinic-transcription:
    data_policy:
      hipaa: required
backends:
  bedrock-us:
    hipaa: true          # your AWS BAA covers this account
  azure-speech:
    hipaa: true          # Microsoft's BAA, Azure AI Speech
```

Give the application its own key on that team.

**What happens when HIPAA is required:**

- **Routing.** Every endpoint sends the request only to backends with `hipaa: true`: chat in every format
  (`/v1/messages`, `/v1/chat/completions`, `/v1/responses` and its WebSocket), `/v1/messages/count_tokens`,
  embeddings, OCR, transcription, speech, images, rerank and batches. With none, the request is refused with
  `403 data_policy:`, naming each backend and why. If a covered backend is only down, the answer is a `503`, as for any
  data policy.
- **Tools the provider runs.** A request with a tool the provider runs on its side is refused with `403 data_policy`,
  since BAAs often leave these services out. That covers Anthropic's web search, web fetch and code execution, `mcp_servers`
  and `container`, OpenAI's hosted tools (web search, file search, code interpreter, remote MCP and others), and
  `web_search_options`. Tools your client runs itself (functions, custom tools, Codex's shell, Claude Code's tools) are
  fine.
- **Nothing kept by the gateway:**
  - [response cache](04-caching-and-sessions.md): not read or written.
  - stored responses: `store: true`, `background`, `previous_response_id`, `conversation` and `item_reference` are
    refused with `403 data_policy`. A `/v1/responses` turn that doesn't say `store` isn't stored: the gateway sends
    `store: false`, so the provider keeps nothing either.
  - conversations: `/v1/conversations` refuses to create or add items.
  - judged labels: no sample is taken.
  - work labels: no sample is taken, since a label adds the prompt's embedding to a stored centroid.
  - model compression: not used, since its service isn't a backend the policy can check. Rule-based compression runs
    in the gateway and still applies.
  - learned router: its row keeps no hashed words of the prompt and no hash of its working directory.

  A team with `hipaa: required` can't also turn on the response cache, stored responses or judged labels: the
  configuration doesn't load. Its settings say what happens.
- **The gateway's own calls** go only to covered backends, or aren't made: moderation (its backend must be covered, or
  the check is skipped, or refused in `refuse` mode), the work classifier's embedding, the security audit's check,
  count_tokens.
- **Errors.** Providers' error messages can quote the request. For a HIPAA request, or any request to a backend with
  `hipaa: true`, the ledger's `error`, log lines, outage alerts and the outage message other callers see say
  `(the provider's message is withheld: HIPAA)` in place of the provider's words. The caller still gets the provider's
  message in its own response.

**What the gateway never keeps, HIPAA or not:** the ledger has no request or response text: token counts, costs, model
and backend names, tags (what callers send in `X-MeritOrder-Tags`: don't put PHI there), the error and the routing
reason, which names rules, not words. Logs and metrics carry no content.

**Hashes of the content.** Two hashes of a request's text are kept to route its session:
- the session's id, when the request sends no session header: a hash of the person's id, the system prompt and the first
  message, kept on the ledger and in Redis;
- its prefix hash, kept in Redis, which shows when a client rewrote its history.

For a HIPAA request both are keyed BLAKE2b, so nobody without the key can check a guessed text against them. The key is
the learned router's feature key: `MERITORDER_FEATURE_KEY`, else one the gateway makes once and keeps in Postgres. Keep
it out of the database by setting the variable. Other requests keep their plain hashes, so their sessions carry on
across an upgrade. Sending `X-Session-Id` (or Claude Code's or Codex's own) avoids the session hash altogether.
Model compression is skipped under HIPAA, so its cache keys (hashes of tool results) aren't made. Redaction markers are
short hashes of the secret they replace.

**Batches under HIPAA.** A batch can't work without the gateway holding some of its content for a while:
- the uploaded file, until it's submitted, when it's deleted;
- results of work on your own GPUs, until they're read.

The gateway keeps these encrypted (`MERITORDER_BATCH_KEY`) in Postgres or your bucket, so that storage must be covered
by your BAA too. Bedrock's and Vertex AI's input and output sit in the bucket you name, and the other providers keep
results until they're deleted.

A batch made under HIPAA is tagged `data_policy: hipaa`. It and everything it left (at the gateway, in the buckets, at
the providers) is deleted `batches.hipaa_retention_days` after it ends: 1 day by default, if that's shorter than
`batches.retention_days`. An upload made under HIPAA and never used goes after the same time. The worker deletes them
on its hourly pass, so collect the results within the day.

Without batches, a HIPAA request leaves no copy of its content in the gateway.

`GET /v1/routes` shows `hipaa` on every route, and `GET /v1/capabilities` lists the covered routes by model under
`hipaa.eligible_routes`. In the console, **Backends** shows each backend's provider and HIPAA status, **Models**
marks covered routes, and the configuration editor has both settings, plus the team's data policy.

## Request screening

Agents read web pages, run commands and edit files on someone's machine, and the gateway sees every tool call they
make and every result they send back. Request screening reads those and records what a security team would want to
know. It's per team (`screening.mode: shadow`, off by default) and, for now, shadow only: **nothing is blocked or
changed**, so it can run on real traffic to show what it would catch and how often it would be wrong before anything
acts on it ([decision 71](09-decisions.md#71-request-screening-starts-in-shadow-with-fixed-rules-on-what-agents-do-not-a-detector)).

Each request is read once: only what's new since the session's last turn, so an agent's tool calls and their results
are each looked at as they arrive. Fixed rules, no model; a turn takes well under a millisecond
(`meritorder_screening_seconds`). The rules run in time proportional to the text, whatever the text is, and one request
has at most 400,000 characters read (20,000 of each message): a request with more that's new, such as the first one of
a long conversation the gateway hasn't seen, has its latest messages read and the finding `scan_limit`.

| Kind | What it means |
|---|---|
| `unicode_tags` | Unicode tag characters: invisible to people, read by models ("ASCII smuggling") |
| `unicode_bidi`, `unicode_invisible` | Bidirectional overrides; zero-width characters (not the joiner emoji use) |
| `secret_in_tool_call` | A provider-prefixed key (`sk-ant-`, `ghp_`, `AKIA`, private key blocks and others) in a tool call the model made: it may be sending it somewhere |
| `secret_in_prompt` | Such a key in text going to the provider: a prompt or a tool result |
| `pipe_to_shell` | A download piped into a shell or interpreter (`curl … \| sh`) |
| `decode_to_shell` | Something decoded and run: `base64 -d … \| sh`, `xxd -r \| bash`, `eval "$(… \| base64 -d)"` |
| `encoded_<kind>` | A shell rule's match inside base64 or hex a command carries (`encoded_pipe_to_shell`) |
| `encoded_secret` | A key inside base64 or hex in a prompt or tool result |
| `homoglyph` | A word mixing Latin letters with Cyrillic or Greek ones (`pаypal` with a Cyrillic `а`) |
| `upload` | Data sent out: `curl -d/-F/-T`, `wget --post-*`, `nc host port` |
| `dns_exfil` | `ping`, `dig`, `nslookup`… with command substitution: a known way to leak data through DNS |
| `credential_read` | Reading `.env`, SSH keys, `~/.aws/credentials`, `.netrc`, `.git-credentials`, kube or Docker config |
| `config_write` | Writing agent, editor, git-hook, CI workflow or shell start-up configuration (`.claude/settings*.json`, `.mcp.json`, `.cursor/mcp.json`, `.codex/config.toml`, pi's `settings.json` and extensions, `.git/hooks/*`, `.github/workflows/*`, `~/.zshrc`…), by an edit tool, a Codex `apply_patch` or a shell redirect |
| `md_image_url` | An image link with a query string in the model's own text: a way to leak data when a client renders it |
| `after_untrusted` | One of the risky kinds above after the session read untrusted content: the shape of a prompt injection |
| `scan_limit` | The request had more new text than one scan reads; its earlier new messages were checked only for untrusted content |

Untrusted content is a result from a web fetch or search tool (`WebFetch`, `web_search`, browser tools, MCP fetch
tools), from a tool of an MCP server registered with `untrusted_content: true` (see [MCP gateway](#mcp-gateway)), or
from a shell command running `meritorder ocr` (a document's text, [03](03-routing.md#ocr)) or `meritorder transcribe` (a
recording's, [03](03-routing.md#speech-to-text)).
Once a session has read some, its requests carry `screen_untrusted: 1`.

**Where it shows.** Each request with findings gets a `screen` ledger tag (the kinds, joined with `+`, for example
`after_untrusted+credential_read`), so Reports → Breakdown → Tag → `screen` lists them and the Requests view filters
by `tag=screen`. `meritorder_screening_findings_total` counts each kind by team for alerts. Only kinds and counts are
kept: never the text, the command, the path or the key. A finding about a tool call lands on the request after it,
which is when the gateway first sees the call. Clients and keys can't set or clear these tags.

**Encodings.** Base64 (standard and URL-safe) and hex runs of 24 characters or more are decoded where they turn out to be
text (most such runs are hashes, ids or binary data, and decode to noise), and read with the same rules: a key, a hidden
character, or a shell command that would run once decoded ([decision 81](09-decisions.md)). So are runs of 8 or more
percent-encoded bytes (`%63%75%72%6C`) and escapes (`\x63`, `\u0063`, octal `\143`), as `printf`, `echo -e`, `$'...'`
and most languages read them.

**What it doesn't do yet.** Detect injections in prose (published detectors miss most
injections against agents and flag up to a third of ordinary tool output, [decision 71](09-decisions.md)); decode ROT13,
compressed data or encodings nested in each other; redact a secret that's only percent-encoded or escaped (it's found,
not replaced). Secrets in requests are redacted or blocked ([below](#secrets)), and risky tool calls in answers held
back ([below](#tool-calls-in-answers)).

### Tool calls in answers

Screening sees an agent's tool calls on its next request, after they've run. With `screening.tool_calls`, the gateway
reads the model's answer before the agent gets it, and a call the rules above mark as risky (`pipe_to_shell`, `upload`,
`dns_exfil`, `credential_read`, `config_write`, `secret_in_tool_call`) is replaced with a short text: "[Merit Order held
back a call to the tool `Bash` (pipe_to_shell) after this conversation read untrusted content ...]". The agent never
runs it; with no call left, the answer ends as a normal turn (`end_turn`, `stop`), so the person sees why
([decision 80](09-decisions.md)).

| Setting | Held back |
|---|---|
| `off` (the default) | Nothing |
| `after_untrusted` | Risky calls once the session has read untrusted content (a web fetch or search, an untrusted MCP server, `meritorder ocr`): the shape of a prompt injection |
| `always` | Every risky call |

It works on both kinds of backend and every client format (the answer is read before it's translated): Claude Code's
`Bash`, Codex's `shell` and `exec_command`, pi's tools. In a stream, only a tool call is held, until its arguments are
complete; text streams as it comes. Parallel calls that a provider sends on one index, each with its own id, are read
as the separate calls they are. Held calls are tagged `screen_blocked` (their kinds) and counted in
`meritorder_tool_calls_blocked_total`. Secrets in the model's own text and tool calls are counted too (tag
`screen_response`, e.g. `secret_github`), and not changed. Codex's `apply_patch` is read for the files it writes (its
`*** Add File:`, `*** Update File:` and `*** Move to:` lines), as a tool and as a shell command, so a patch to
`.codex/config.toml`, `.claude/settings.json`, pi's settings or extensions, a git hook or a CI workflow is a
`config_write`. A risky command the model hides from the rules isn't caught.

### Models after untrusted content

Which model reads a prompt injection matters more than any detector: on AgentDojo with no other defense, Claude 3.5
Sonnet followed injected instructions in 1.1% of attacks and GPT-4o in 47.7% ([decision 84](09-decisions.md)). With
`screening.untrusted_models`, once a session has read untrusted content (a web fetch or search, an untrusted MCP
server's result, `meritorder ocr`), `auto` and tiers send its requests only to those models (globs with !exclusions,
within the team's own `allowed_models`), mid-task too: a session on a model that isn't one moves at its next request,
rebuilding its cache once, and stays.

```yaml
teams:
  platform:
    screening:
      untrusted_models: ["claude-*"]
```

Requests sent there are tagged `untrusted_route: routed`. A request for one named model goes to it; it and a request
none of the models can take (none at the task's level, or all out of budget or down) are tagged `untrusted_route:
unavailable` and routed as before: this never stops an agent. `meritorder_untrusted_routes_total` counts both by team,
and Reports → Security shows them. It doesn't need shadow mode: the session's mark is recorded either way
(`screen_untrusted`). Pair it with `tool_calls: after_untrusted` to hold back the risky calls an injection would make.

### Secrets

Keys and passwords end up in conversations: a `.env` an agent read, a connection string pasted into a prompt, a token in
a command's output. Per team, `screening.secrets` decides what reaches the provider ([decision 79](09-decisions.md)):

| Setting | What happens |
|---|---|
| `off` (the default) | Sent as they are; shadow screening still records `secret_in_prompt` and `secret_in_tool_call` |
| `redact` | Each secret is replaced with a marker before the request is routed or sent: `[REDACTED:github:1a2b3c4d]` |
| `block` | A request whose new messages (after the model's last turn) carry one is refused with a 400 that says what kind and where (`github in a tool result`), never the secret; one already in the history is redacted |

What's looked for, in the system prompt, every message's text, tool results and tool calls (the whole history, every
turn), embedding inputs, `count_tokens` and batch requests:

- provider-prefixed keys: Anthropic, OpenAI, GitHub, AWS access key ids, Google, Slack, GitLab, Stripe live keys, Hugging
  Face, npm, Merit Order keys, SendGrid;
- private key blocks (the whole block);
- the password in a database or queue URL (`postgres://app:…@db`: only the password is replaced);
- JWTs; Azure storage account keys and SAS signatures;
- any of these inside base64 (a Kubernetes Secret's data, a basic-auth header): the whole encoded run is replaced;
- a value assigned to a name like `password`, `secret`, `api_key` or `access_token` that looks random: at least 12
  characters, 3 bits of entropy each, and not a placeholder (`changeme`, `${VAR}`, `os.environ[…]`, `xxxx`).

The marker's hex is the start of the secret's SHA-256, so the same secret gets the same marker on every turn and every
gateway: the conversation's bytes don't change turn to turn and the prompt cache keeps hitting, and the model can still
tell two keys apart. A marker the model repeats is left as it is. Thinking blocks (their signature covers their text),
images, encrypted reasoning, and documents sent as base64, a file id or a URL aren't changed. A document sent as text
is scanned like any other text. Inside a tool call's input every string is scanned, whatever its key is called (a
`url` argument holding a database URL with a password).

Requests carrying a secret are tagged `screen_redacted` (the kinds, joined with `+`); `meritorder_secrets_redacted_total`
counts them by kind and team (a secret in the history counts on each request that carries it), and
`meritorder_secrets_blocked_total` the refused requests. Scanning takes about 1.5 ms a turn for a 500 KB agent
conversation (a text already scanned is remembered by its digest) and up to 15 ms the first time a session's history is
seen; `meritorder_secret_scan_seconds`.

`block` stops a conversation until the person takes the secret out or rewinds past it; `redact` never stops anyone and
is the one to start with. Not covered: responses (a key the model writes goes back to the client as it is), and the
MCP gateway, which has its own setting (`mcp.secrets`).

## Security audit

Screening's rules see the shape of an attack, not whether the content was one. Per team (`audit`, off by default, a
monthly cap required), a cheap model checks a sample (5%) of the untrusted content the team's agents read (web fetches
and searches, untrusted MCP servers, `meritorder ocr`) for prompt injection, in the background, as
`security-audit:<team>` (ledger tag `judged_label: audit`). **The sampled content goes to that model**; only its verdict
is kept (`audit_samples`: team, tool, whether it held an injection, a short label, whether the request also had a risky
call after untrusted content, cost). Nothing is added to the request ([decision 83](09-decisions.md)).

```yaml
teams:
  platform:
    audit: {enabled: true, sample_rate: 0.05, max_usd_month: 10}
```

**Reports → Security** (`GET /v1/reports/security`; admins and finance every team, team leads theirs) puts it together:
requests by screening finding, requests in sessions that read untrusted content, secrets redacted (and written by
models), tool calls held back, moderation's categories, the audit's injection rate per team, and each team's settings.

## Moderation

Per team, `moderation.mode` has OpenAI's moderation endpoint (`omni-moderation-latest`, free with an OpenAI key, through
the `openai` backend) read what a person wrote, not tool results, each time a new prompt arrives
([decision 82](09-decisions.md)). It reads every message of theirs in the request that the session hasn't had checked
yet, newest first, up to `read_chars` (8,000) characters: a first request that arrives with a history has its history
read, and after that each message is read once. A prompt is read on whichever request brings it, not only one that
starts a task: text a person wrote beside a tool result, or before an assistant message the client wrote itself, is
checked like any other, and a task flagged that way moves to `safe_models` from that request on. Requests that bring
nothing new from a person (an agent's tool results) aren't sent.

| Mode | What happens |
|---|---|
| `off` (the default) | No check |
| `shadow` | The check runs beside the model call and adds nothing to the request; the ledger records what it flagged (`moderation: flagged:violence+harassment`) |
| `route` | Routing waits for it, at most `wait_ms` (800); a flagged task goes only to `safe_models` (globs; default `claude-*`, `gpt-*`) for every request of the task, and is refused if none of them can take it |
| `refuse` | A flagged task gets a 400 naming the categories |

The prompt goes to the moderation backend, so it's sent only where the request's data may go. When the caller's
[data policy](#data-policy) or the team's `allowed_backends` rules that backend out, nothing is sent and the request is
tagged `moderation: skipped`. That is not a way around moderation: with `refuse` the request is refused (403,
`data_policy:`), and with `route` the task goes only to `safe_models`. In `shadow` it goes as it would have.

Moderation covers chat requests (`/v1/messages`, `/v1/chat/completions`, `/v1/responses`). Batches, images, speech,
transcription, embeddings, rerank and OCR are not moderated: a team that must refuse flagged prompts should not be
allowed those models (`allowed_models`), or should rely on the provider's own moderation there. Text beyond
`read_chars` isn't read.

A check that fails or doesn't come back in time lets the request through as it would have gone, tagged `moderation:
failed` or `late`, and is made again at the session's next prompt. `meritorder_moderation_total` counts outcomes by team. Only the categories are kept. Set `backend` to
another OpenAI-format backend that serves `/moderations` (Azure OpenAI doesn't), and `model` for another version.

```yaml
teams:
  support-bots:
    moderation: {mode: route, safe_models: ["claude-*"]}
```

## MCP gateway

Agents use MCP servers for their tools: GitHub, an issue tracker, internal docs. Through the gateway, each server is
registered once, with the organization's credential for it, and people connect to `/mcp/<server>` with their Merit
Order key, as they do for models. The same people, teams and roles apply, and every tool call is logged
([decision 75](09-decisions.md#75-an-mcp-gateway-servers-registered-once-reached-with-a-merit-order-key-tools-pinned)).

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

**Connecting an agent.** The console's Tools page shows each server's commands. Agents sign in in the browser, as the
person, so nobody pastes a key ([Signing agents in](#signing-agents-in)). Claude Code:

```bash
claude mcp add --transport http github https://gateway.example.com/mcp/github
claude mcp login github        # or /mcp in a session
```

Codex:

```bash
codex mcp add github --url https://gateway.example.com/mcp/github   # signs in when it finds the gateway asks for it
codex mcp login github
```

Scripts and CI send a Merit Order key instead: `--header "Authorization: Bearer $MERITORDER_API_KEY"` for Claude Code, or
in `~/.codex/config.toml`:

```toml
[mcp_servers.github]
url = "https://gateway.example.com/mcp/github"
bearer_token_env_var = "MERITORDER_API_KEY"
```

`GET /v1/mcp/servers` lists the servers the caller's team may use. Name a server in the agent as it's named here, so
request screening recognizes its tools (`mcp__<server>__<tool>`). Agents write a character a tool name can't hold as
`_` (the tools of `my.docs` are `mcp__my_docs__…`); both spellings are recognized.

**How the gateway signs in to a server** (`auth.type`):

| Type | What the server gets |
|---|---|
| `api_key` | The gateway's own credential, from `value_env` (a saved configuration may read only `MERITORDER_MCP_*`) or `value_file`; in `header` (default `Authorization: Bearer`) |
| `forward` | Each person's own credential for that server, which their agent sends in `forward_header` (default `x-meritorder-mcp-authorization`) and the gateway sends on in `header` |
| `none` | Nothing: an internal server on a private network |

The caller's Merit Order key is never sent on, as MCP's authorization rules require. When a server refuses the
gateway (401 or 403), the agent gets a 502 that says so, not a 401 that would look like its Merit Order key was wrong.

**What the gateway checks.**

* **Who may use what.** Tools a team may not use are left out of its tool lists, and calls to them are refused. An
  exclusion (`!linear/delete_*`) matches whatever the case of the name a call sends.
* **Only tools the server lists.** A call is sent on only when it names a tool exactly as the server lists it: the
  allow-list and the pins are checked against that name, and a server that matches names loosely would otherwise run
  a tool under a spelling nothing was checked for. The gateway keeps the names from the tool lists it passes to
  clients (for a day, in Redis); when it holds none, it asks the server for its list itself before the call, as the
  caller. A name that isn't listed is refused (`not_listed` in the call log), and so is a call when the list can't
  be read (`list_unavailable`).
* **Pinned tool definitions.** The first time a tool is listed, its name, title, description, schemas and annotations
  are hashed and kept. A server that later changes a tool (the "rug pull", where a description is rewritten to steer
  the agent) is recorded as `changed`. With `pinning: enforce` the changed tool is hidden, and calls to it refused, until
  an admin reviews the old and new definitions on the Tools page and approves the new one; with `new_tools: hold`, a
  tool first seen waits for approval too. `pinning: shadow` (the default) records and changes nothing.
* **The server's instructions.** A server may send `instructions` when a session starts, and agents put them in front
  of the model. They're pinned like a tool's definition and listed on the Tools page as `(server instructions)`:
  a change is recorded, and with `pinning: enforce` changed instructions are left out of the answer until an admin
  approves them there (new ones wait too with `new_tools: hold`).
* **Descriptions that address the model** (`<IMPORTANT>`, "don't tell the user", paths like `~/.ssh`), and hidden
  Unicode in them, are flagged on the Tools page, for tools and for the server's instructions. The same is counted
  (`meritorder_mcp_findings_total`) for what a server lists as prompts, resources and resource templates; those aren't
  pinned, held or filtered by team.
* **Keys** (the same patterns as request screening) in a call's arguments or a tool's result. With `secrets: block`, a
  call whose arguments carry one is refused, and one in a result is replaced with `[key removed by Merit Order: <kind>]`.
  The whole message is read, object keys included, up to the size limits (4 MB for a request, 32 MB for an answer or
  one event). A prompt's text (`prompts/get`) and a resource's contents (`resources/read`) are scanned as a tool's
  result is.
* **Every tool call.** Each `tools/call` is checked, in a batch too. One sent without an `id` (a JSON-RPC
  notification, which has no answer) is refused with a 400 and never sent on, as is a batch with two requests under
  one `id`.
* **The request the server gets is the one that was checked.** The gateway parses a request, checks it, and sends the
  server what it parsed, written again; the client's own bytes go nowhere. A request that two JSON readers could read
  differently is refused with a 400: one with the same key twice in an object (at any depth), or with a key in the
  message or its `params` that is `jsonrpc`, `id`, `method`, `params`, `result`, `error`, `name` or `arguments` in
  another case (`Method`, `Name`). Some servers match names without case or take the first of two keys, and would run
  a call the checks never saw. A tool's own arguments may use any names.
* **A per-person limit** on tool calls a minute, and limits on particular tools. A call the gateway refused before
  it reached these (a tool the team may not use, a key in its arguments) counts against none of them.
* **Sessions.** A server's session ID is bound to the person who opened it; anyone else presenting it gets a 404.

A refused call comes back as a tool result with `isError: true` and the reason, so the agent can read it and tell the
person, rather than as a protocol error.

**What's kept.** Every tool call is logged: when, who, which server and tool, how it went (ok, tool error, failed,
refused), how long it took, sizes, and the kinds of anything noticed. Never the arguments or the results. Admins see
every team on the Tools page; team leads see their own team's calls. `meritorder_mcp_calls_total`,
`meritorder_mcp_findings_total` and `meritorder_mcp_call_seconds` carry the same for alerts.

**Transport.** MCP's Streamable HTTP (2025-03-26 and later): POSTs answered with JSON or an event stream, the GET
stream for the server's own messages, and DELETE to end a session. Servers that only speak stdio need a bridge that
serves them over HTTP.

The gateway parses every answer and writes it again, so nothing reaches the agent that the checks didn't read
([decision 90](09-decisions.md)). The media type is compared without case or parameters. A 2xx answer that is neither
JSON-RPC in `application/json` nor `text/event-stream` gets a 502; an error status keeps its status, with the
gateway's own message in place of a body it couldn't read. In an event stream, lines end at CR, LF or CRLF only, a
leading byte order mark is dropped, each event is written again from its `event`, `id`, `retry` and `data` fields, and
an event whose data isn't a JSON-RPC message is dropped (counted as `unreadable_event`). Anything with a `result` or an
`error` is treated as an answer. What isn't checked: the server's own requests and notifications (sampling,
elicitation, progress, log messages) pass through as they are.

#### Signing agents in

An agent that connects without a key gets a 401 whose `WWW-Authenticate` names the gateway's protected-resource metadata
(RFC 9728), and signs in with OAuth 2.1, as MCP's authorization rules describe ([decision 85](09-decisions.md)):

1. It reads `/.well-known/oauth-protected-resource/mcp/<server>` and `/.well-known/oauth-authorization-server`, and
   registers itself at `/oauth/register` (dynamic client registration). Nothing is stored: the registration (the
   agent's name and redirect URIs) is the `client_id` itself.
2. It opens the person's browser at `/oauth/authorize`, which sends it to the console. The person signs in there as
   usual (password or SSO) and sees which agent is asking, for which team, and where it returns to; **Allow** or
   **Deny**.
3. The agent trades the code for tokens at `/oauth/token` (PKCE with S256, required): an access token that lasts an hour
   and a refresh token, replaced on each use. The sign-in ends `auth.agent_sign_in_days` (30) after it was approved; the
   agent then asks the person to sign in again.

What a sign-in may do: call every MCP server and tool the person's team may use, as the person, with the same checks
and logs as a key. It acts as the person's record does now (moving them to another team moves it), at most with the
role they had when they approved it. It can't call models: the tokens (`mo-mcp-…`) work only on `/mcp/<server>`.

What ends it: **Sign out** under My usage (Agents signed in to MCP servers), `claude mcp logout` (which revokes it at
`/oauth/revoke`), disabling the person, a new password or two-factor change, or an admin's reset. `codex mcp logout`
only deletes Codex's own copy of the tokens; the sign-in stays listed under My usage until it's signed out there or
ends. Tokens are stored only as hashes.

Limits: redirect URIs must be loopback (`http://localhost`, `127.0.0.1` or `[::1]`, any port), so the code only ever
reaches a program on the person's own computer; Claude Code and Codex both listen there. Web clients that need an
`https` redirect (claude.ai's connectors) aren't accepted. A console opened with an API key can't approve a sign-in; the
person signs in with their password or SSO.

**Not yet.** The gateway signing in to servers with each person's OAuth tokens, and one endpoint that joins several
servers' tools.

Servers are registered on the console's Configuration page (MCP tab), and each team's access is set in its settings
(Teams tab, "MCP servers through the gateway"). Both are saved to the configuration and applied within seconds.

## What agents bring: their own MCP servers, tools and skills

Agents also load MCP servers and skills on the person's machine, which the MCP gateway never sees. Every model request
carries what the agent offers the model, though, so a team's `agent_tools` can limit it there, for Claude Code, Codex
and pi ([decision 76](09-decisions.md#76-what-agents-bring-limited-in-their-model-requests)):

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

The console sets the same on Configuration → Teams → the team → "What agents bring". With the mode on, the Tools page
lists what each team's agents offer (MCP servers, tools, skills), when each was last seen, and whether the policy
leaves it out, so you can choose from what's in use.

**How each agent names them.**

| | Claude Code | Codex | pi |
|---|---|---|---|
| MCP tools | `mcp__<server>__<tool>`, also listed by name for ToolSearch (the list and what ToolSearch loads are filtered too) | the same (flat, or a `mcp__<server>__` namespace; both are filtered) | none built in |
| Skills | a reminder listing `- name: description`, run with the `Skill` tool | `<skills_instructions>`, `### Available skills`, `- name: description (file: …)`; `skills.read` for packaged skills | `<available_skills>` with `<skill><name>…</name>…</skill>`, read with `read` |
| Other tools | Bash, Read, Edit, Write, WebFetch, Task… | shell, apply_patch, web_search… | read, bash, edit, write |

**What enforce does.** Tools that aren't allowed are left out of the request's tool list (and a `tool_choice` naming
one goes back to auto), and out of Claude Code's list of deferred tools and what its ToolSearch returns, so they can't
be found and loaded later; skills that aren't allowed are taken out of the agent's skill list; with no skill allowed, the
tool that runs skills goes too. Everything else in the request is untouched. The same request gets the same result
every turn, so the prompt cache's prefix doesn't change; only changing the policy mid-session does, once. Requests
with something left out are tagged `agent_tools=removed:<n>` (shadow: `would_remove:<n>`), and
`meritorder_agent_tools_removed_total` counts it by team and kind.

The Tools page's list of what agents offered is bounded, since the names come from requests: a team's list
keeps at most 2,000 names (the ones seen longest ago go first), a name not seen for 30 days goes, and a name
over 200 characters isn't listed (the policy still applies to it).

**What it can't do.** It limits what an agent is offered, not what a person can do on their own machine: a skill the
person names themselves (`/skill`, `$skill`) reaches the model as their own message, an agent can still read a skill's
file with its file tools, and an MCP server named like an allowed one passes. To make sure agents only use your
servers, combine `gateway_mcp_only` with what the agent's managed settings enforce on people's machines (Claude Code's
managed settings, Codex's `requirements.toml`, pushed by an MDM; see each for which MCP and skill controls it has). Codex's tool search, which loads MCP tools later in a
conversation, is filtered for backends that don't speak the Responses API; a Responses backend gets tool search's
results as they came. Tested live with Claude Code and Codex (22 Nov 2026); pi's format is tested from its source.

## People and teams

| What | Where it's managed |
|---|---|
| Who exists, and their group membership | Your identity provider (Entra or Google). People are created in Merit Order the first time they sign in with `meritorder login`, when they're issued a key, or when Entra provisions them through SCIM. |
| Teams, with budgets, limits, and model policy | Merit Order: Config → Teams. An IdP has no notion of "$5,000 a month, these models only". |
| Which team and role someone gets | Entra groups, or with Google, Google groups (read by the gateway) and verified email addresses and domains, mapped to teams and roles in Config → Access. Re-read at each sign-in; Google groups also while people use the gateway. |
| Exceptions | The People page: an admin can move someone or change their role (either pins team and role, so later sign-ins and SCIM don't override them), hand them back to the sign-in mappings (Follow sign-in), set a monthly limit, or disable them. |

The user record decides a person's team, and it can lower what a key acts as but never raise it: a key
acts as the lower of the role it was issued with and the role on its person's record (`ROLE_RANK`: user,
team lead, finance, admin). Moving, demoting or disabling someone takes effect within a minute on every
gateway, including keys they already have and static keys from the config file. Promoting someone applies to
keys issued after it: their next `meritorder login`, or a key an admin issues. So a `user` key a team lead
issued for someone stays a user key when that person becomes an admin. The
Keys page shows each key's role and, where the person's record outranks it, what the key acts as.

A team lead issues and revokes keys only for themselves and for people who are already on their own team with
the user role ([decision 96](09-decisions.md#96-a-team-leads-keys-are-for-people-already-on-their-team)). Keys for
anyone else need an admin: another team, a lead, an admin, and anyone who has no record yet. An id with no record may
be someone who hasn't signed in (SSO ids are readable by everyone in the tenant), or someone with a static key in the
config file or the bootstrap admin key; a key made for it would act as that person. To bring someone new onto a
team, a lead invites them by email address (local accounts), or they sign in once with SSO, or an admin issues the key.
A key a lead made for someone else works only while that person is on the team it was made for: moved to another
team, they keep their own keys, and the lead's stops (401) until they are back. Such a key carries the tag
`issued_by_lead` (the lead's id) on the Keys page; it isn't a tag on its requests. Their keys expire within
`expires_days` (default 90, at most 3650); only an admin can issue a key that never expires. A disabled person
can't sign in: `POST /auth/exchange` answers 403 and issues no key.

Batches and uploaded files belong to the person who made them on the team they made them for: a key reads them only
when it acts as that person on that team (an admin sees and cancels any batch, but reads no one else's results).

| Role | Sees | Can change |
|---|---|---|
| user | Their own usage | Nothing (`meritorder login` gets them a new key) |
| team lead | Their team: reports, requests, ledger export | Keys for people on their team (they issue only `user` keys) |
| finance | Every team, aggregated: no per-request rows, exports or live request feed (`/v1/reports/requests` and `/v1/console/feed` answer 403) | Nothing |
| admin | Everything, except the content of other people's stored responses | Everything |

No role reads another person's stored responses ([below](#stored-responses-who-holds-them-and-who-can-read-them))
unless their team lists that role in `stored_responses.readers`.

**SCIM provisioning** (`/scim/v2`, enabled by `MERITORDER_SCIM_TOKEN`): Entra pushes people and
group changes as they happen. Group membership recomputes team and role with the same mappings as
sign-in (an admin's pin still wins), and anyone deactivated or removed in Entra is disabled at once:
their keys stop working within a minute (spend history is kept), their console sessions and agents'
sign-ins end, and anything they kept in the Responses API's stored mode is deleted. SCIM's `active` flag
works both ways: if Entra later sends the person as active again, they are enabled again, even if an admin
disabled them on the People page. To keep someone out, disable or remove them in Entra too.

Setup, in Entra → Enterprise applications → your app → Provisioning:

1. Provisioning mode Automatic; Tenant URL `https://<gateway>/scim/v2`, Secret token = `MERITORDER_SCIM_TOKEN`;
   Test Connection. The gateway must be reachable from the internet: Entra's provisioning service calls it.
2. **Map the object ID to `externalId`. This step is required.** Attribute mapping → Provision Microsoft Entra ID
   Users → the row whose target is `externalId` → set its source attribute to `objectId` (Entra's default is
   `mailNickname`). Sign-in knows a person by their object ID (the token's `oid`), and SCIM knows them by
   `externalId`; they must be the same value, or one person gets two records.
3. Leave the group mapping as Entra ships it: `objectId` → `externalId`, `displayName`, `members`.
4. Assign the groups to provision (Users and groups; assigning a group needs Entra ID P1 or P2, otherwise assign
   people one by one), and start provisioning. Provision on demand, on the same page, sends one person or one
   group (with up to five of its members) at once, to check the setup without waiting for a cycle.

What Entra does with these mappings:

- **Matching.** Entra looks a person up by `userName` (their user principal name) before creating them, and the
  gateway answers with the record that has that email address. Someone who signed in before they were provisioned
  keeps that record (same object ID); nothing new is made.
- **Groups** are matched by `displayName` the first time and by the gateway's id after that, so renaming a group in
  Entra renames it here and changes no one's team or role (the mappings use `externalId`).
- **Reading a group** (`GET /scim/v2/Groups` and `/Groups/{id}`) leaves out its member list when `excludedAttributes`
  names `members` (Entra sends `excludedAttributes=members` before every update), in any case and spacing, in the
  full form `urn:ietf:params:scim:schemas:core:2.0:Group:members`, or as a sub-attribute such as `members.value`. When
  `attributes` is given, the member list comes back only if it names `members` (or one of those forms). Only the member
  list is left out this way; a group's other attributes always come back.
- **Leaving a group** removes the membership here, and their team and role are recomputed. If that group was how
  they were assigned to the app, they're out of scope as well, and Entra deactivates them: their record is disabled.
- **Disabling** someone in Entra (Account enabled: No) sends `active: false` on the next cycle, even though Entra's
  `active` mapping only names `IsSoftDeleted`; enabling them sends `active: true`, and their record is enabled
  again. Sign-in is refused while it's disabled.

**How SCIM groups map.** `team_from_groups` and `role_from_groups` are keyed by the group's Entra object ID, as
for sign-in. A SCIM group counts by its `externalId` only. Its display name never counts: a group's owner
chooses the name, and any member of the directory may be able to create a group. A group sent without an
`externalId` maps to nothing.

**If step 2 was missed.** Someone provisioned before their first sign-in then has two records: one from SCIM
(id: their mail nickname) and one from sign-in (id: their object ID), which their keys belong to. The gateway
handles this as far as it safely can, by the email address the two records share:

- Creating a person whose `externalId` isn't an object ID (with an Entra issuer) logs a warning and raises an
  alert, once a day, that says what to change.
- Deactivating or deleting the person in Entra disables every record with their email address, revokes the
  other records' keys and ends their sessions. Reactivating them in Entra enables only the record SCIM knows;
  an admin enables the other on the People page.
- Someone deactivated before they ever signed in has no sign-in record to disable. Their first sign-in is then
  refused (403, naming the disabled record): no new record is made for an id whose email address, as the
  directory gives it, is a disabled record's. This holds for any disabled record with that address, whoever
  disabled it. A record sign-in made earlier is not refused by this; it was disabled with the other, and an admin
  who enabled it since meant to.
- A group change that lowers their role lowers it on the other record too. It never raises a role or moves a
  team there: a match by email address must not give anyone access. Their next sign-in sets team and role from
  their own token's groups.

Fix the mapping and restart provisioning: Entra then finds each person by email and updates the record sign-in
made. The records with nickname ids stay; disable them on the People page.

Neither sign-in nor SCIM creates a person whose id is the user of a static key in the config file, or `admin`
(the bootstrap key's): the key would start acting as that person. Rename the static key's user instead.

**Entra group overage.** A person in more than 200 groups gets a token without the `groups` claim (Entra
puts a pointer to Microsoft Graph in `_claim_names` instead). The gateway doesn't call Graph, so their group
mappings don't apply: they get the email mappings and `default_team`, and the gateway logs a warning naming
them. Configure the app registration to send only groups assigned to the application ("Groups assigned to the
application" in Token configuration), or map them by email, or provision them with SCIM (setup above).

## Signing in with Google

Google sign-in uses the same `meritorder login` (device code) and the same `/auth/exchange` as Entra.
Google's tokens and login flow differ in a few ways, and the gateway handles each:

| | Entra | Google |
|---|---|---|
| Who can get a token | Members of your tenant: the issuer is per tenant | Anyone with a Google account: one issuer for everyone. `hosted_domains` limits sign-in to your Workspace domains, checked against the token's `hd` claim. It's required: the gateway won't start with the Google issuer and no domains |
| Groups in the token | Yes (`groups`) | None. The gateway can read them from Google ([Google Groups](#google-groups)); verified addresses and whole domains map too (`team_from_emails`, `role_from_emails`), and exceptions go on the People page |
| Email | `preferred_username`; not verified, so never used for mapping | `email` with `email_verified`. A token whose address isn't verified is refused |
| Who the person is | `oid` | `sub` (Google says addresses can change and be reused; `sub` never is) |
| Device login | A public client with no secret | An OAuth client of type "TVs and Limited Input devices". Its secret goes with every poll; Google treats it as public for that client type, so the gateway hands it to `meritorder login` |
| Scopes | `openid profile email offline_access` | `openid email profile`, set automatically (Google refuses `offline_access`, and its device login allows only these) |
| Issuer in tokens | As discovered | `https://accounts.google.com` or `accounts.google.com`; both are accepted |

Setup:

1. In the Google Cloud console, open **Google Auth Platform** (APIs & Services → OAuth consent screen) and
   set the audience to **Internal**, so only accounts in your Workspace can sign in at all.
2. **Clients → Create client**, application type **TVs and Limited Input devices**. Copy the client
   ID and secret.
3. On the gateways (`.env`, or the Helm secret):

   ```bash
   MERITORDER_OIDC_ISSUER=https://accounts.google.com
   MERITORDER_OIDC_CLIENT_ID=123456789012-abc.apps.googleusercontent.com
   MERITORDER_OIDC_CLIENT_SECRET=GOCSPX-...
   MERITORDER_OIDC_HOSTED_DOMAINS=example.com          # comma-separated if you have several
   ```

   The shipped config reads all four. If your configuration was already saved from the console
   before these fields existed, fill in the client secret and domains on Config → Access. The
   secret must stay a reference (`${MERITORDER_OIDC_CLIENT_SECRET}`), since secrets aren't stored.

4. Map teams and roles in `auth.oidc` (or Config → Access):

   ```yaml
   auth:
     oidc:
       team_from_emails:
         "@example.com": platform            # everyone in the domain
         "@research.example.com": research
         "bob@example.com": data-science     # one person
       role_from_emails:
         "carol@example.com": admin
         "dana@example.com": finance
       key_ttl_days: 7                       # see "Leavers" below
   ```

   A key with `@` in the middle is one address; `@example.com` or `example.com` is a whole domain.
   Team: the entry for the exact address, else a mapped group ([Google Groups](#google-groups)), else
   the address's domain, else `default_team`. Role: the highest any of them gives; everyone else is a
   user. Matching ignores case. These lists apply only to an `email` the token marks verified, which
   Google's are and Entra's aren't: with Entra, map groups.

5. People run `meritorder login`. It prints `https://www.google.com/device` and a code; they sign in
   with their Workspace account, and the gateway issues a key as with Entra.

Refusals: an account outside `hosted_domains` (a personal Gmail account, say) gets 403 "sign-in is
limited to accounts in example.com", and an unverified address gets 403 "this account's email address
isn't verified". Both checks also apply to a Google ID token sent directly as a bearer token. A Google
service account's ID token has no `hd`, so services use a key from `meritorder keys create`. If the issuer is
written another way (`https://accounts.google.com:443`, say) the start-up check doesn't see Google, so the gateway
also refuses every token Google's issuer signed while `hosted_domains` is empty.

**Leavers.** Google Workspace doesn't provision custom apps over SCIM, so a suspended account isn't
disabled here at once. It can't sign in again, and its keys stop when they expire (`key_ttl_days`,
30 by default; 7 is a reasonable choice with Google). To cut someone off now, disable them on the
People page. With Google Groups on, taking someone out of their groups also takes away the team and
role those groups gave, at the next refresh, while their keys still work.

### Google Groups

Google's ID tokens never include groups, so the gateway can read them itself from Google's Cloud
Identity Groups API (v1, as documented in November 2026) and map them as it maps Entra groups:
`team_from_groups` and `role_from_groups`, keyed by the group's address.

```yaml
auth:
  oidc:
    issuer: https://accounts.google.com
    # client_id, public_client_secret, hosted_domains as above
    google_groups:
      enabled: true          # the shipped config: MERITORDER_GOOGLE_GROUPS=true
      credentials_env: MERITORDER_GOOGLE_GROUPS_CREDENTIALS   # the service account's JSON key (or credentials_file)
    team_from_groups:        # the first group in this list someone is in sets their team
      "platform-team@example.com": platform
      "research@example.com": research
    role_from_groups:
      "gateway-admins@example.com": admin
      "finance@example.com": finance
    team_from_emails:
      "bob@example.com": data-science   # an exact address still wins over a group
      "@example.com": general           # the domain catches everyone in no mapped group
```

**Which mapping wins.** The team comes from, in order:

1. the person's exact address in `team_from_emails`;
2. the first group in `team_from_groups` they're in, directly or through nested groups;
3. their domain in `team_from_emails`;
4. `default_team`.

The role is the highest that any of their groups, their address or their domain gives; everyone else
is a user. Addresses match ignoring case. A team or role an admin set on the People page wins over all
of them. Map only groups whose membership your admins control: a group anyone in the organization can
join, mapped to a role, lets anyone take that role.

**Setup.** You need a Google Cloud project and a Google Workspace super admin.

1. Google Cloud console → **APIs & Services → Library** → **Cloud Identity API** → **Enable**.
2. **IAM & Admin → Service Accounts → Create service account**, for example `meritorder-groups`. It
   needs no IAM roles in the project. Copy its email address.
3. Give the gateways a way to act as it, one of:
   - **GKE Workload Identity** (no key to keep): let the gateways' Kubernetes service account act as it,

     ```bash
     gcloud iam service-accounts add-iam-policy-binding meritorder-groups@PROJECT.iam.gserviceaccount.com \
       --role roles/iam.workloadIdentityUser --member "serviceAccount:PROJECT.svc.id.goog[NAMESPACE/KSA]"
     ```

     and annotate it in the Helm values: `serviceAccount.annotations: {iam.gke.io/gcp-service-account:
     meritorder-groups@PROJECT.iam.gserviceaccount.com}`. Leave `MERITORDER_GOOGLE_GROUPS_CREDENTIALS`
     unset. A pod has one Google identity, so if the gateways already use a service account for Vertex,
     give that one the role in step 4 instead. Compute Engine and Cloud Run work the same way, through
     the service account attached to the VM or service.
   - **A key**: the service account → **Keys → Add key → Create new key → JSON**. Put the file's
     contents on one line (`jq -c . key.json`) in `MERITORDER_GOOGLE_GROUPS_CREDENTIALS`, in `.env` or
     the gateways' Secret. With `secrets.mountAsFiles` in Helm, also set `credentials_file:
     /run/secrets/meritorder/MERITORDER_GOOGLE_GROUPS_CREDENTIALS`, so a rotated key is used without a
     restart. If your organization blocks key creation (`iam.disableServiceAccountKeyCreation`), use
     Workload Identity.
4. In the Google Admin console (admin.google.com), signed in as a super admin: **Menu → Account →
   Admin roles**. Point to **Groups Reader**, click **Assign admin**, then **Assign service
   accounts**. Enter the service account's email address, click **Add**, then **Assign role**. To
   limit the role to security groups, choose that while assigning it and set
   `security_groups_only: true`. If multi-party approval is on for role changes, another admin
   approves it.
5. Set `MERITORDER_GOOGLE_GROUPS=true` (or switch on **Read Google Groups** on Config → Access) and map
   groups by address. `meritorder check` shows which key or identity the gateway will call Google as,
   without calling it; the first sign-in shows whether Google answers (People page, and an alert if not).

That's all: no domain-wide delegation and no scopes to authorize in the Admin console. The gateway asks
Google for one read-only scope, `https://www.googleapis.com/auth/cloud-identity.groups.readonly`. If
the metadata server gives a token with the broader `cloud-platform` scope instead (GKE Workload
Identity does), the Cloud Identity API accepts that too, and the service account can still only read
groups: that's all its role allows. Keys and tokens are never logged or stored.

**When groups are read.** At sign-in, and again for people using the gateway: anyone who made a
request, or used the console signed in with Google, since their groups were last read is read again
once `refresh_seconds` (60) have passed, by one gateway at a time. A removal reaches the user record then, and every gateway's key cache within a
minute after, as when SCIM brings an Entra group change: about two minutes in all by default. People
who stop using the gateway aren't read until they're back. Each reading is one call to Google per
person (and a page per 1,000 groups). People who signed in with Google before groups were turned on
are read the first time they use the gateway after that.

**Nested groups.** Google's transitive search (`searchTransitiveGroups`) lists every group someone is
in, through nested groups too, in one call. Google offers it on Workspace Enterprise Standard and
Plus, Enterprise for Education, and Cloud Identity Premium; other editions get a 403. The gateway then
lists direct groups (`searchDirectGroups`) and follows the nesting itself, one call per group, keeping
each group's parents for a refresh period. A group the service account can't see into (another
organization's, say) is left out and logged.

**When Google can't be reached.** Each person keeps the groups last read for them for
`keep_last_known_hours` (24). After that, their team and role come from the email and domain rules
alone, until Google answers again. Each step raises an alert on the console's attention list and the
webhook: Google Groups unavailable (for a setup problem, such as a missing role, scope or API, the
alert says what to fix), the fallback to the email rules, and the recovery. The last groups read live
in Redis with the rest of the gateways' shared state.

**On the People page**, a Google groups column shows each person's mapped groups (the one that set
their team filled, nested ones marked), the rest on hover, which mapping set their team and role, and
whether Google answered last time. Team leads see only the groups the mappings use. **Follow sign-in**
reads the person's groups at once and applies them.

## Stored responses: who holds them and who can read them

A team can turn on stored mode for OpenAI's Responses API (Config → Teams → Stored responses;
[04](04-caching-and-sessions.md#stateful-apis), decision 51). **Then the gateway holds conversation content**:
each response's input and output, and each conversation's items, sealed with `MERITORDER_RESPONSES_KEY`, for the
`retention_days` the operator set (required; there is no default). Elsewhere the gateway keeps none.

| Who | Can |
|---|---|
| The person whose key made it, on the team it was made in | Read it, list its input items, chain from it, cancel it (background), delete it |
| A role listed in the team's `stored_responses.readers` | Read and chain from it: admins from any team, the other roles on the same team. Not delete it, and not add to a conversation (items, or a turn in it) |
| Anyone else, admins included | Nothing: it's 404 to them, as if it didn't exist |

- **A response belongs to its person and team.** Someone moved to another team can't read or chain from what they
  stored on the old one; it expires with the old team's retention.
- **Removing someone deletes what they stored.** Disabling them on the People page, or deactivating or deleting them
  through SCIM, deletes their stored responses and conversations at once, and the providers' copies (backends with
  `responses_store`). Enabling them again doesn't bring them back. Their ledger rows stay, as for anyone.
- **Spend is as for any request.** Each stored turn is one ledger row, checked against the organization, team, person
  and session budgets, rate limits and the per-request cost limit before it's sent. A chained turn is priced on the
  whole conversation it's rebuilt into, which is what the provider bills.
- **The console shows sizes, never content.** Config → Teams and the Teams page show, per team, how many responses,
  conversations and items are stored, their sealed size, for how many people, and since when. No page shows what
  they say.

## Secrets in a saved configuration

An admin who saves a configuration from the console chooses both where a backend's key comes from and the
backend's `base_url`, and the backend sends its key to that URL. So a saved configuration may read only what the
operator allows (the YAML file on disk is the operator's and isn't checked; `configstore.secret_problems`):

| Field | May read |
|---|---|
| A backend's or bill source's `auth.value_env`, or `${NAME}` in its `auth.value` | A provider's key variable the shipped configs use (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`, `AZURE_OPENAI_API_KEY`, `AZURE_FOUNDRY_API_KEY`, `XAI_API_KEY`, `DEEPSEEK_API_KEY`, `MISTRAL_API_KEY`, `MOONSHOT_API_KEY`, `ZAI_API_KEY`, `MINIMAX_API_KEY`, `ANTHROPIC_ADMIN_KEY`, `OPENAI_ADMIN_KEY`, `AZURE_EXPORT_SAS`), or any `MERITORDER_BACKEND_<NAME>` |
| The gateway's own secret fields | Only their own variable: `reporting.clickhouse.auth` `MERITORDER_CLICKHOUSE_PASSWORD`, `compressor.api_key_env` `MERITORDER_COMPRESSOR_KEY`, `auth.oidc.google_groups.credentials_env` `MERITORDER_GOOGLE_GROUPS_CREDENTIALS`, `auth.oidc.public_client_secret` `MERITORDER_OIDC_CLIENT_SECRET`, `batches.key_env` `MERITORDER_BATCH_KEY` (and `_PREVIOUS`), `response_store.key_env` `MERITORDER_RESPONSES_KEY` (and `_OLD_KEYS`). A static key's `key_env` may name any variable: its value is only compared with callers' keys |
| Any `*_file` field (`value_file`, `key_file`, `credentials_file`, ...) | A file inside `MERITORDER_SECRETS_DIR` (default `/run/secrets/meritorder`, the chart's `secrets.mountAsFiles`), with `..` refused and symlinks resolved, named for a variable the field may read |
| `${NAME}` anywhere else (a `base_url`, a region, a budget) | Only the variables the shipped config uses there (`AZURE_OPENAI_ENDPOINT`, `AWS_REGION`, `MERITORDER_ORG_BUDGET_USD`, ...; `configstore.PLAIN_ENVS`) |

Anything else (`MERITORDER_DATABASE_URL`, `MERITORDER_SCIM_TOKEN`, `MERITORDER_ALERT_WEBHOOK_URL`, any file
elsewhere) is refused with a message saying what the field may read. The operator adds names in the gateways'
environment: `MERITORDER_CONFIG_SECRET_ENVS` for secret fields and `MERITORDER_CONFIG_ENVS` for `${NAME}` elsewhere
(comma-separated, a trailing `*` for a prefix). Restoring an old version applies the same rules.

A `*_env` or `*_file` field holds the variable's name or the file's path written out in full: `${NAME}` inside one
is refused, since it would be expanded after the check and the file read wouldn't be the file checked. A file is
checked again each time it's read, with symlinks and `..` resolved then: one that no longer resolves to an allowed
file inside `MERITORDER_SECRETS_DIR` isn't read, and the backend counts as having no key. That also covers a
version stored before these rules. Literal secrets are refused for backends and bill sources whether the section
is written as a mapping or a list.

## Where budgets and limits are set

Every budget and limit below is a field in the configuration. There are two places a configuration
can come from, and only one is in effect at a time:

1. **The YAML file**, `config/meritorder.yaml` (or `MERITORDER_CONFIG`), with its `include:` files.
   It is in effect only until someone saves a configuration from the console.
2. **The newest version saved in Postgres.** The console saves one when an admin saves on the
   Controls page (**Save as new config version**) or the Config page (**Save and apply**), restores
   an old version (Config → History), or applies an eval run's scores. Once any version exists,
   every gateway, the worker and the controller use the newest one and ignore the YAML file.
   Editing the file after that has no effect, so make later changes on the console (the Config
   page's YAML tab takes the whole document).

**Two saves never undo each other.** Every save names the version it was made to (`base_version`: the
`version` that `GET /v1/admin/config/source` returned, `null` while the file is in effect). If someone
saved another version since, the gateway refuses with 409 ("someone else saved the configuration
(version N) since you opened version M; reload to see their change, then make yours again") and saves
nothing. The check and the insert are one step in Postgres (an advisory lock), so of two admins saving
together exactly one wins. Every console save sends it: Config (**Save and apply**, **Restore** in
History) and Controls. Changes the gateway or the worker writes for you (an eval run's scores, a level
from the outcome report, the worker's `auto_apply`) are made to the newest version, read just before
saving, and checked the same way; the worker skips a recommendation that loses the race and tries it on
its next pass. `base_version` is optional on `PUT /v1/admin/config` and
`POST /v1/admin/config/versions/{id}/restore`: a script that leaves it out saves over whatever version
is newest, as before.

The first save copies the whole running document into Postgres (the file with its `include:` files
merged in), with the fields you changed set to their new values. `${NAME}` references are copied as
written, not as their values. Each process fills them in from its own environment every time it
loads the configuration.

```mermaid
flowchart TD
    L["A gateway, the worker or the controller<br/>loads the configuration"] --> Q{"Any version saved<br/>in Postgres?"}
    Q -- no --> F["YAML file<br/>config/meritorder.yaml + includes"]
    Q -- yes --> D["Newest stored version<br/>(the YAML file is ignored)"]
    F --> R{"Does the field hold<br/>a ${NAME} reference?"}
    D --> R
    R -- yes --> E["Value of NAME in this process's environment,<br/>else the default after :-, else no limit"]
    R -- no --> V["The number written there"]
```

So the environment variables in the shipped file (`MERITORDER_ORG_BUDGET_USD` and the others under
[Organization-wide safeguards](#organization-wide-safeguards)) set a field only while that field
still holds its `${...}` reference. That is true of the file, and of stored versions in which nobody
has changed that field. When an admin sets the field on the Controls page, the saved version holds
the number instead, and the variable no longer has any effect on it. Clearing a field on the
Controls page removes it from the document, which means no limit, not the variable's value.

Saving needs Postgres (`MERITORDER_DATABASE_URL`). Without it the console can edit and validate,
but not save, and the YAML file stays in effect. If a stored version can't be loaded when a gateway starts, the
gateway logs the error and runs on the YAML file. The worker and the controller log it and keep
the configuration they already had (the YAML file, if they had just started).

```mermaid
sequenceDiagram
    actor A as Admin
    participant C as Console (Controls page)
    participant G as Gateway that gets the save
    participant P as Postgres
    participant R as Redis
    participant O as Other gateways
    participant W as Worker and controller

    A->>C: Change the org budget, click Save
    C->>G: GET /v1/admin/config/source (the document in effect)
    C->>C: Set safeguards.org_budget_usd_month in it
    C->>G: POST /v1/admin/config/validate
    C->>G: PUT /v1/admin/config (base_version N-1)
    G->>P: Save as version N (author, comment), unless another was saved since: 409
    G->>G: Apply version N
    G->>R: Publish a new config token
    loop every 5 seconds
        O->>R: Has the token changed?
        O->>P: If so, load version N
    end
    W->>P: On each pass (every minute by default), load the newest version if it changed
```

| Setting | Where to change it |
|---|---|
| Organization budget, GPU budget, GPU burn rate and replica caps, per-request cost limit | **Controls** page (admins; finance can view it), or `safeguards:` in the file |
| Team budget, per-person default, per-session cap | **Controls** page or **Config → Teams**, or `teams:` in the file |
| Rate limits, model and backend policy, exploration | **Config → Teams**, or `teams:` in the file |
| A level moved by the outcome report (`routing.level_map`) | **Reports → Levels** → *Apply* (admins), **Config → YAML**, or `routing:` in the file |
| One person's own monthly limit | **People** page, or `PATCH /v1/admin/users/{id}`. Kept on the user record in Postgres, not in the configuration |

Each save is a new version with its author, time and comment. **Config → History** lists them and
restores any of them, which saves it again as the newest version.

## Budgets

```mermaid
flowchart TD
    ORG["Org budget<br/>$/month"] --> T1["Team: platform<br/>$/month"]
    ORG --> T2["Team: data-science<br/>$/month"]
    T1 --> U1["User budget"]
    T1 --> U2["User budget"]
    T2 --> U3["User budget"]
    U1 --> K1["Key"]
    U1 --> K2["Key"]
```

- A request must fit **every** level above it: organization, team, and person.
- **Each person can have their own monthly limit.** Without one, the team's per-person default
  (`user_budget_usd_month`) applies. A person's own limit replaces that default, higher or lower;
  the team and organization budgets still apply on top. `$0` stops their requests. Set it in either
  place below; the People page wins when both are set, and changes apply within a minute on every
  gateway, keys already issued included:
  - The console's **People** page (admins), or `PATCH /v1/admin/users/{id}` with
    `{"budget_usd_month": 250}`. Send `null` to clear it and go back to the default.
  - `budget_usd_month` on a static key in the config file, for people who use one.
- A person's limit counts everything they spent this month, on whichever team they were on.
- Spend is checked before a request is sent and counted when it finishes (Redis counters seeded
  from the Postgres ledger, which stays the source of truth). A request that finishes after Redis lost a month's
  counter (a flush, a failover, eviction) doesn't start it again: the next request seeds it from the ledger. One that
  finishes while the ledger is being read for a seed is kept aside and added to it, so it isn't lost.
- **The worker checks the counters against the ledger** every cycle (a minute): this month's for the organization, each
  team and each person, recomputed from the ledger plus running batches' reservations, the same sum a seed uses. That
  covers a Redis restored from an old snapshot, whose counters exist but are behind; the compose file runs Redis
  without persistence so that doesn't happen ([07](07-deployment.md)). How a difference is told from traffic:
  - Each counter is read, the ledger summed, and the counter read again. Requests that finish meanwhile move both, so
    a sum between the two readings is no difference. A sum above both means the counter is behind. A sum below both
    means it's ahead, or a request's row is a moment behind its counter: the ledger is summed again half a second
    later before that counts. Comparing a snapshot of every counter with sums made later, as it used to, never gave
    the same difference twice on a busy counter, so one that was behind stayed behind.
  - A counter that's off the same way on two cycles running is corrected by the smaller of the two differences (the
    part both agree on; the rest is found on the next cycles), by adding it, so what requests add meanwhile is kept.
  - One worker runs the check at a time (a lease in Redis). The lease is extended before each counter and checked
    again before each correction, so a check that takes longer than a cycle on a large ledger isn't joined by a second
    worker making the same correction.
  - The organization's sum reads every row of the month, once a cycle. The hourly rollup would be cheaper, but it's
    recomputed for the last three hours only, so after a worker outage it can be short, and the counter would be
    corrected down to it. The check doesn't read the month's GPU time any more (two more scans it never used).
- **A ledger row that can't be written is kept and written again.** A request's cost goes into the counters, then its
  row into the ledger: every row, a chat request's, an embedding's, a media request's, a cache hit's. If that write
  fails (Postgres restarting, a failover) or takes more than 10 seconds, the gateway keeps the row in memory and
  tries again after 1 second, then 2, up to every 30, until it's written; a gateway that's shut down tries for 10 more
  seconds. A row is written once however often it's tried (the ledger's key is the request's time and id). While rows
  wait, the counters are ahead of the ledger by real requests, so the gateway says so in Redis and the worker corrects
  no counter downwards meanwhile. At most 10,000 rows wait; beyond that, and for a row Postgres refuses for what's
  in it, the row is dropped and logged with its cost. A row whose write keeps failing for another reason while other
  rows are written goes behind them, so it holds nothing up, and is dropped after 10 such failures; while nothing can
  be written, no row is counted against. `meritorder_ledger_rows_retried_total` and
  `meritorder_ledger_rows_dropped_total{reason}` (full, refused, failed, shutdown) count them: alert on the second. A gateway
  that's killed with rows waiting loses them; the worker then brings the counters down to the ledger.
- **A batch** is checked once, against its estimated cost at batch prices, and refused if that doesn't fit what's left of
  any budget it counts against. The estimate is reserved in the same counters (so live requests see it) until the worker
  settles each result at what it cost. A request sent to a GPU reserves its fallback provider's estimate, since it may end
  up there, and settles at the GPU time it took. Rate limits and `max_session_usd` don't apply to batches
  ([02](02-request-flow.md#batches-work-that-can-wait)). A reservation counts in every month it's outstanding: a batch made
  on the 31st that settles on the 1st is charged in the new month, so the new month's budgets hold room for it. A batch
  that can't be stored takes its reservation back at once.
- **Judged labels** (opt-in per team, [03](03-routing.md#judged-labels)) spend as an internal client of the team,
  `judged-labels:<team>`, which shows as its own line in reports by person. Its requests count against the team's and
  the organization's budgets and are refused at 100% like anyone's; no per-person limit applies to it. Its monthly cap
  (`judged_labels.max_usd_month`, required, no default) is checked when each sample starts: none starts once it's spent,
  and one that started finishes. The worker alerts at 80% and 100% of the cap.
- **Exploration** (opt-in per team, `teams.<name>.exploration`, Config → Teams → Exploration;
  [03](03-routing.md#exploration)) sends a few of the team's `auto` task starts a level down or up, while the learned
  router is on (shadow mode at least). A task explored up
  costs more, so exploring up stops once any budget that applies to the request (the organization's, the person's, the
  team's, the session's) is 90% spent; exploring down goes on. It never goes past the team's `allowed_models` or
  `allowed_backends`, or the per-request cost limit. Explored requests are ordinary requests of the person: they count
  against every budget, and the ledger tags them `explore` and `explore_from`.
- Alerts go out at 80% and 100%; at 100% requests are refused with a 429 that says which budget
  was reached.
- **Stepping down instead** (opt-in per team, `budget_step_down`, [decision 74](09-decisions.md#74-cheaper-models-as-a-budget-runs-out-not-only-a-refusal-at-100)):
  once any budget that applies to a request (the organization's, the team's, the person's, the session's) is `at`
  spent (80% by default), new `auto` and tier tasks go to models at `level` (1 by default) at most, even above a
  client's `X-Route-Floor`. A named model is served as asked, and a task already under way keeps its model (moving it
  would throw away its prompt cache). The ledger tags those requests `budget_step_down` (the level), so Breakdown → Tag
  shows what stepping down covered. At 100% requests are refused as before, unless `grace_share` lets stepped-down
  requests go on past the team's and the person's budgets by that share (0.1: 10% more); the organization's budget and
  `max_session_usd` stay hard limits.

  ```yaml
  teams:
    platform:
      budget_usd_month: 5000
      budget_step_down: {at: 0.8, level: 1, grace_share: 0.1}
  ```
- Policy lives alongside budgets, per team: `allowed_models` and `allowed_backends`, glob lists
  with `!` exclusions. For example `allowed_backends: ["*", "!deepseek"]` keeps a team's requests off
  the `deepseek` backend (DeepSeek's own API).

## Limits that stop runaway spend

| Setting (per team) | What it does |
|---|---|
| `budget_usd_month`, `user_budget_usd_month` | Monthly caps for the team, and the default for each person on it; requests are refused at 100% (alerts at 80%). A person's own limit replaces the per-person default ([Budgets](#budgets)) |
| `max_session_usd` | Stops one session (typically an agent stuck in a loop) once it has spent this much. A Claude Code session's subagents and side requests count toward it |
| `rate_limits: {user_rpm, user_tpm, team_rpm, team_tpm}` | Requests and prompt tokens per minute; 429 with `Retry-After` |

## Organization-wide safeguards

Hard limits for everyone. The console's **Controls** page shows each one next to this month's
spend and the pace it's on. An admin changes them there, which saves a new config version in
Postgres that every gateway picks up within seconds
([Where budgets and limits are set](#where-budgets-and-limits-are-set)).

The shipped `config/meritorder.yaml` fills them from environment variables, so a new install can
set its starting values in `.env` without editing the file:

| Field | Variable in the shipped file | If the variable is unset or blank |
|---|---|---|
| `org_budget_usd_month` | `MERITORDER_ORG_BUDGET_USD` | no limit |
| `gpu_budget_usd_month` | `MERITORDER_GPU_BUDGET_USD` | no limit |
| `max_gpu_usd_per_hour` | `MERITORDER_MAX_GPU_USD_PER_HOUR` | no limit |
| `max_gpu_replicas` | `MERITORDER_MAX_GPU_REPLICAS` | no limit |
| `max_request_usd` | `MERITORDER_MAX_REQUEST_USD` | 25 |

A variable is read only while its field still holds the `${...}` reference. Once an admin sets that
field on the Controls page, the stored number wins and the variable is ignored.

These are the fastest stop there is: they act on the gateway's own ledger, request by request.

**What "spent" means for a budget.** One total, `spend.budget_spend(store, cfg, kind, ident)`, is what every surface
shows for a budget: admission seeds its counters from it, and Controls, the console's attention panel and the budget
alerts show it. It is the month's ledger (from Postgres) plus what running batches have reserved (shown on its own as
"reserved by running batches"), and for the organization the GPU time no request paid for. A person's spend is across
every team they were on this month, as admission counts it. A team's and a person's GPU requests count at their shares
of the GPU's time; the idle time is the organization's alone, so a team's budget can't be used up by GPUs it didn't
start. Each gateway reads the organization's GPU time at most once a minute (the controller adds to it once a cycle).
Cloud budgets (AWS Budgets, Azure Cost Management) see spend hours later, and on their own only
send email, so treat them as a backstop for anything that doesn't go through the gateway.

| Setting | What it does |
|---|---|
| `org_budget_usd_month` | All LLM spend: the ledger, what running batches have reserved, and GPU time no request paid for (idle, starting, draining), so GPUs count at what they cost to run ([08](08-reporting.md#gpu-time-in-spend)). At 100% every request is refused until the month ends or it's raised |
| `gpu_budget_usd_month` | GPU time alone (replicas × hourly price), a cap of its own; the same time also counts in the org budget. At 100% running GPUs drain and none start, pins included |
| `max_gpu_usd_per_hour` | Burn-rate cap for the whole GPU fleet; deployments whose demand best covers their cost get capacity first. Each replica counts at its expected (cheapest) price, or, while it runs, at what it really burns when that's more (a pricier region, a spot price that moved). A GPU with no price is never started, so nothing escapes the cap |
| `max_gpu_replicas` | Replica cap across all deployments |
| `max_request_usd` | Per request. One that sets `max_tokens` is checked at its worst case (input tokens × the prompt's highest price + `max_tokens` × output price; self-hosted routes count as $0; the parts are below the table): cheaper candidates are used instead, and if none fit it's refused (400) with what it would have cost. One without `max_tokens` may write as much as the model can, less whatever wouldn't fit under the limit (the reply's `x-meritorder-max-tokens` header says how much it got, and `x-meritorder-max-tokens-source: cost limit` that it was trimmed); it's refused only if its input alone costs more |
| `alert_at` | Fractions of the org and GPU budgets that send alerts (default 80% and 100%) |

GPUs can also be stopped, pinned, or stopped all at once from the console; see
[05](05-gpu-autoscaling.md#controls-and-safeguards).

**What the per-request worst case counts.** It is a bound on what the request can be charged, so each part is counted
at the most it can cost:

- **The prompt**, at the highest price one of its tokens can be billed: the input price, or the cache-write price where
  that's higher (Claude's is 1.25 × input, and the gateway turns caching on itself, so a cold prompt is all written), or
  the 1-hour cache-write price (2 × input) when the request has a 1-hour marker or the backend is set to an hour
  (`cache_ttl_seconds`) and the gateway will add one. A warm prompt is charged far less than this; the limit is on the
  worst case.
- **The output**, at `max_tokens` (or the allowance) × the output price, for each of `n` choices.
- **OpenAI's hosted tools** on a Responses backend, where the route prices them: 50 calls (the cap the gateway sends
  as `max_tool_calls`; the request's own `max_tool_calls` when that's lower) at the dearest tool's price.
- **Price-raising options** (`inference_geo`, `speed`): every token price above times the route's multiplier.

A long-prompt tier applies as it would be billed. The token counts are the gateway's estimates before the request is
sent, so a bill can pass the limit by the estimate's error (a few percent once a model's replies have calibrated it).
Not in the bound: Claude's own web searches, which have no cap unless the client's tool sets `max_uses` ($10 per
1,000 searches).

## What gets charged

| Backend | Charged to the user's budget |
|---|---|
| API | Provider cost of the cached, uncached, and output tokens at the route's live list price (OpenRouter's catalog or LiteLLM's price list, refreshed every 15 minutes) or its `price:` override. OpenRouter picks among providers whose prices differ, so for OpenRouter the ledger records what it billed (`usage.cost`; with your own provider key, its fee plus the provider's charge). Set `billed_cost: reported` or `catalog` on a backend to choose |
| Embeddings | The reply's token count at the route's input price; on a GPU, its time (the row below), whether or not the route has a price. A reply that reports no usage is counted by the gateway, never recorded as free |
| Self-hosted | Chargeback: the GPU time the request's tokens take at `capacity_tokens_per_second`, at the replica's hourly price (SkyPilot's catalog price for the running replicas, or on Kubernetes their node type's configured price, else `gpu_cost_per_hour`), so it's not $0. Idle GPU time isn't charged to anyone; the GPU budget covers all GPU time |
| Server-side tools | Anthropic web search at $10 per 1,000 searches (`price.web_search_per_1k`), on top of tokens. Web fetch adds only tokens; code-execution container time isn't modeled |
| OpenAI's hosted tools | On a backend with `api: responses`: each call in the reply (`web_search`, `file_search`, `code_interpreter`, `image_generation`, `computer_use`...) at the route's `price.hosted_tool_per_1k` for that tool, dollars per 1,000 calls, on top of tokens. A code interpreter is billed by the container, not the call: each container the reply used counts once, at the price for the size the request asked for (`code_interpreter` for 1 GB, OpenAI's default; `code_interpreter_4g`, `_16g`, `_64g`), dollars per 1,000 containers. A hosted tool or container size the route has no price for isn't sent: the turn goes without it and the reply names it in `x-meritorder-dropped-tools`. A remote MCP server's tools and OpenAI's tool search cost nothing per call and always pass. The shipped `openai` routes carry OpenAI's published prices for web search ($10 per 1,000 calls), file search ($2.50) and code interpreter containers (1 GB $0.03, 4 GB $0.12, 16 GB $0.48, 64 GB $1.92 per 20-minute session), as its pricing page had them on December 8, 2026: check them against the page, and write the others yourself (below). Image generation and computer use have no per-call price published, so none is shipped and they aren't sent. A request's own `max_tool_calls` is sent on, never above the gateway's cap of 50 where calls are charged. The reply keeps the hosted calls' items (`web_search_call`...) as OpenAI wrote them |
| Price-raising options | Claude's `inference_geo` (other than `global`) and `speed` (other than `standard`) raise every token price at Anthropic. A request with one goes only to a route that says what it multiplies the price by (`price.option_multipliers`), is charged and limited at that, and is refused (400, naming the option) when no route does. In a batch they're refused |
| A reply with no usage | A reply or stream that finishes without saying what it used (some OpenAI-compatible servers) is charged at the gateway's estimate, tagged `usage: estimated` ([08](08-reporting.md#estimated-rows)). A batch result with no usage is charged what was reserved for it |
| Batch requests | The route's batch price: the live list's batch price, else the provider's published discount (half; Moonshot 40%, xAI 20%), or the route's `price.batch`. On a GPU, the GPU time it took, like live GPU work |

**Pricing what a provider charges on top.** Both are written on the route, and a `price` that sets only these keeps
the live list's token prices:

```yaml
models:
  gpt:
    routes:
      - backend: openai
        model: gpt-x
        price:
          hosted_tool_per_1k: {web_search: 10, file_search: 2.5, code_interpreter: 30, code_interpreter_4g: 120}   # your provider's prices
  claude-opus:
    routes:
      - backend: anthropic
        model: claude-opus-x
        price:
          option_multipliers: {inference_geo: {us: 1.1}, speed: {fast: 2}}               # likewise
```

The numbers above show the shape; take the real ones from your provider's price page. A hosted tool is named by its
type, with OpenAI's dated and preview variants as one (`web_search_preview` is `web_search`; `computer_use_preview`
is `computer_use`). Image generation is billed by OpenAI by the image's tokens, which the reply doesn't report: price
a call at what one image costs at the size and quality you allow.

**Code interpreter is an estimate.** OpenAI bills a container "per 20-minute session", and also says sessions are
"billed by the minute, with a 5-minute minimum" (https://developers.openai.com/api/docs/pricing, read December 8,
2026). The reply says which containers were used (`container_id` on each `code_interpreter_call`) but not for how
long, so each container a reply used is charged one whole 20-minute session. A container lives until it has been idle
for 20 minutes, so that covers the time each reply adds to it; a container that later turns use again is charged again
on each of them, which can count more than OpenAI bills, not less.

Each container is charged at its own size, and the gateway asks the provider for it (`GET /v1/containers/{id}`, with
the route's own key and base URL, at most 3 seconds), since neither the request nor the reply always says it. A
container named by its id (`"container": "cntr_..."`) was made earlier: it's asked about beside the model call. A
container the reply ran in (`container_id` on its `code_interpreter_call` items) is asked about after the reply. In
auto mode OpenAI "creates a new container, or reuses an active container that was used by a previous
`code_interpreter_call` item in the model's context" (its code interpreter guide, read December 9, 2026), so a turn
asking for 1 GB can run in a 64 GB container an earlier turn made. The answer is kept in the gateway process until the
container expires (20 minutes after its `last_active_at`, or its own `expires_after`), so a session that uses one
container asks once. Only an id shaped as OpenAI's are (letters, numbers, `_` and `-`, at most 128; OpenAI's look
like `cntr_682d...`) is asked about; any other is of unknown size and never goes in a URL.

Neither lookup holds up the reply. A non-streamed reply's `x-meritorder-cost-usd` says what's known when it's sent; its
ledger row (and its response-cache entry) is written once the lookup is done, as a stream's is. So the header can
differ from the row, by the container: it errs high, never low. The same goes for the rows of attempts that don't end
in the answer (a refusal, a reply cut off and sent elsewhere): they wait for the lookup on their own, and the next
route is tried at once.

If the provider can't be asked, doesn't have the container or doesn't give a size: a container that may have been
made before (the request names it, or an earlier `code_interpreter_call` in the conversation ran in it) is charged at
the dearest size the route prices, and the row is tagged `usage: estimated` ([08](08-reporting.md#estimated-rows)); a
container no item in the request mentions was made for this reply, at the size the request asked for
(`container.memory_limit`, or 1 GB when left out), and is charged that. A failed lookup isn't kept, so the next
request asks again. A request naming a container goes only to a route that prices 64 GB, the largest size.

A stream that ends without its usage (the client went away, 499, or the connection broke, 502) is still charged the
hosted calls that streamed before it ended: each container at its size, each search at its price, and the row is
tagged `usage: estimated`. So is a non-streamed reply read from a stream that broke, and Claude's web searches when its
stream breaks before the final count.

The per-request limit doesn't wait for a lookup: it counts each code interpreter in the request as one container at
the size it asks for, or 64 GB for one named by id. An auto mode interpreter in a conversation whose earlier
`code_interpreter_call` items ran in containers counts as the dearest of those, at the size the gateway knows for
each, or 64 GB for one it doesn't, when that's more. The rest of the 50 calls count at the dearest per-call price
([decision 110](09-decisions.md)).

**A price list's mistake isn't followed.** OpenRouter lists `-1` for a price it doesn't know (its own router, models
priced per request): such a route is unpriced, not free. And a refreshed price below a tenth of the route's last price,
or above ten times it, is held back: routing keeps the last price, the worker raises an alert naming both, and the
admin API's price status records it (`prices.held`), and the console's Models page lists it: the price in use, what the
list says, and when that would apply. Every price a route has is compared, not only input and output: cache reads and
writes, a page, an image, a second, a character or a search, image and audio tokens, OCR add-ons, each long-prompt
tier and the batch prices. A unit price that disappears from the list counts as a drop to nothing. If the list still
says so 24 hours after it first did, the new price is taken as real and applied
([decision 99](09-decisions.md)). Small moves in what the list says don't start the 24 hours again; another jump out
of bounds does. A refresh that can't fetch the list leaves the hold as it was. To settle it sooner either way, set the
route's `price:`. `meritorder prices refresh` follows the same rules against the prices already in `prices.json`, and
keeps a route's price there when its list can't be fetched.

**An unknown price is never served as free.** A route with no price (none in the live list yet, no `price:` override)
on an API backend can't be used: `auto` passes it by, and a request that names its model, an embedding request and a
batch request get a 503 that says so ("no price known for this route yet; set `price:` or wait for the price list"),
unless the model has another, priced route. The worker raises a critical alert for each such route, once a day. A
self-hosted route is charged by its GPU time, so a named request may use one without a price. Mock backends stand in for
an API and follow the same rule: give their routes a `price:` (the shipped config's mocks have one).

**Output tokens include thinking, wherever the provider counts it.** OpenAI counts a model's reasoning inside
`completion_tokens`. Some OpenAI-format providers don't: Vertex's OpenAI-compatible endpoint answers a thinking Gemini
request with `completion_tokens: 6`, `completion_tokens_details.reasoning_tokens: 187`, `prompt_tokens: 49` and
`total_tokens: 242` (measured 8 December 2026; streamed, the same request gave 6, 361, 49 and 416). The thinking is
billed as output, and only `total_tokens` shows it. So for every Chat Completions reply the gateway compares
`total_tokens` with `prompt_tokens + completion_tokens`, and counts what's left over as output
([decision 106](09-decisions.md)):

| The reply says | Output tokens counted |
|---|---|
| total = prompt + completion (OpenAI, Azure, OpenRouter, Mistral, DeepSeek), or no `total_tokens` | `completion_tokens` |
| total is larger, and `reasoning_tokens` is reported | `completion_tokens` plus the difference, up to `reasoning_tokens` (6 + 187 = 193 above) |
| total is larger, and no `reasoning_tokens` | `completion_tokens` plus the difference |
| total is larger by exactly the cached tokens | `completion_tokens`: the provider left the cached part out of `prompt_tokens`, and it isn't output |

The ledger row, the budgets, the `x-meritorder-cost-usd` header and the usage a translated reply carries (a Messages or
Responses client's `output_tokens`) all use that count. `reasoning_tokens` is still reported as the provider gave it,
as a part of the output. A Chat Completions client on a Chat Completions backend gets the provider's `usage` object
untouched, so there the ledger can show more output than the reply's `completion_tokens`.

A stream may report usage more than once (the prompt first, the whole count at the end). Each report that counts the
prompt replaces the one before, so a prompt reported first without its cached part and then with it is counted once.

**OpenRouter's `usage.cost`** comes back on every response without asking: OpenRouter's usage accounting docs (November
2026) say `usage: {include: true}` is deprecated and has no effect, so the gateway doesn't send it. Streams ask for
usage with `stream_options.include_usage`, as for every OpenAI-format backend. A response without `usage.cost` is
charged at the catalog price.

Some `anthropic-beta` features change pricing (for example 1M-token context) in ways the cost model
doesn't track. To keep them off, list the betas a backend may forward: `anthropic_betas: [...]`
(prefix match; unset forwards everything the client sends).

Budgets use chargeback; the router uses marginal cost. They answer different questions.

These are computed costs. Reports → Bills checks them against each provider's own cost data (Anthropic's and
OpenAI's admin APIs, AWS Cost Explorer or its CUR 2.0 export, the Google Cloud billing export, Azure Cost Management
or its exports) and alerts when a day's bill and ledger drift apart; see
[08](08-reporting.md#checking-costs-against-the-bills).

## The savings ledger

One row per request, written async:

| Field | Example |
|---|---|
| user, team, key, session | |
| model requested / floor / served | `auto` / `coding:3` / `qwen3-coder-next` |
| backend | `gpu-qwen-coder` |
| tokens: uncached in / cache read / cache write / out | 2,100 / 118,000 / 0 / 640 |
| **actual cost** (`actual_cost`) | what budgets are charged: chargeback on a self-hosted backend |
| **served model at API prices** (`served_api_cost`) | the same tokens on the model's API route |
| **baseline cost** (`baseline_cost`) | the team's `baseline_model` at API prices, without caching Merit Order added |
| **list cost** (`list_cost`) | the served model at list price, no caching |
| savings by cause | routing, caching, self-hosting, batch discount, compression by the rules, compression by the model, response cache |
| service tier, batch | `batch` and the batch's id, for a request sent through a provider's batch API |
| upgraded for free? | yes |

Reports add these rows up: what was spent, what it would have cost, savings by cause, and how many
requests were upgraded for free. How savings are calculated and reported is in
[08, Reporting](08-reporting.md).
