# Access and budgets

Who can call the gateway, and how much they can spend. People sign in as themselves; keys are for agents, CI and
services. Every request is checked against the organization's, the team's and the person's budget before it's sent,
and recorded on the ledger when it finishes.

![The organization budget and safeguards sit above team budgets, which sit above each person's limit and their keys. A request must fit every level.](../img/access-spend-hierarchy.svg)

## How a request is identified

Every request carries a key (`Authorization: Bearer` or `x-api-key`). The gateway hashes it, looks it up (cached for
a minute), and gets the user, team and role. Those drive budgets, policy and reports. Unknown, revoked or expired keys
get a 401.

| Client | How it authenticates |
|---|---|
| People in the console | Their account: a password kept here, or SSO ([below](#signing-in-to-the-console)) |
| People with agents (Claude Code, Codex, pi) | `meritorder login` or the sign-in helper: a one-hour token that renews itself, or a 30-day key. Either acts as a user |
| Services and apps | A key from `meritorder keys create`, or an Entra token as the bearer token |
| Local dev and quickstart | `MERITORDER_DEV_KEY`, a static admin key from the environment; remove it once an admin has an account |

**Getting a key into your tools.** `meritorder login`, `meritorder setup claude-code`, `setup pi` and the Codex setup
are covered in [Connect your tools](connect-your-tools.md).

## Signing in to the console

People sign in to the console as themselves and get a session. Keys are for harnesses, CI and services
([decision 69](../decisions/069-people-sign-in-with-accounts.md)).

![Sign-in flow: an identity provider or a local password signs people in to the console, which gives a 12-hour session, and to meritorder login, which gives agents a one-hour token that renews itself, or a 30-day key. Services use keys an admin creates.](../img/access-sign-in.svg)

| | Small team, no identity provider | Organization with Entra or Google |
|---|---|---|
| How people sign in | Email address and a password kept here; `meritorder login` asks for them | "Sign in with Microsoft / Google / your organization"; `meritorder login` opens the same sign-in (or `--device` for a code) |
| How they join | An invite link from an admin or team lead (People → Invite someone) | The first time they sign in, or when SCIM provisions them |
| Forgotten password | An admin's or lead's reset link (People → Password link) | Their identity provider |
| Leaving | Disable them on the People page | Disable or remove them in the identity provider (with SCIM, at once) |
| Turning passwords off | | `auth.local.enabled: false` |

Sign-in with an identity provider switches on when `MERITORDER_OIDC_ISSUER` and `MERITORDER_OIDC_CLIENT_ID` are set.
Entra: [below](#signing-in-with-entra). Google: [Signing in with Google](#signing-in-with-google).

**The first admin.** On a new install, sign in once with the setup key (`MERITORDER_DEV_KEY`: "Sign in with an API
key instead") and invite people from the People page, or create accounts directly:

```bash
docker compose exec gateway meritorder accounts create you@example.com --role admin   # asks for a password
docker compose exec gateway meritorder accounts create pat@example.com --link --url http://localhost:8080   # prints an invite link
docker compose exec gateway meritorder accounts reset pat@example.com --url http://localhost:8080          # prints a reset link
```

`accounts create` for someone who exists keeps their team and role unless `--team` or `--role` names new ones.
Changing either ends their open password links, sessions and `meritorder login` keys. With `--link`, someone who has a
password gets a reset link. A password is checked against `auth.local.min_password_length` before anything is written.

> [!WARNING]
> A static admin key from the environment or the config file keeps working after people have accounts. Outside a
> laptop, remove it and restart the gateway: anyone who has it can do anything. With SSO on, the gateway's log names
> each one at start-up.

### Passwords, invites and sessions

- **Passwords** need at least 12 characters (`auth.local.min_password_length`), no particular mix, kept as scrypt
  hashes. After 10 failed sign-ins for one address in 15 minutes, or 30 from one client in a minute, the gateway
  answers 429 until the window ends, however many attempts arrive at once. A wrong address gets the same answer as a
  wrong password. Behind a proxy, trust it (`FORWARDED_ALLOW_IPS`, [Deployment](deployment.md)), or the per-client
  limit applies to everyone at once.
- **Invite and reset links** work once, for `auth.local.invite_hours` (72). A new link, or a change to the person's
  team, role or access, withdraws the open one. Merit Order sends no email: whoever makes the link sends it. Admins
  make links for anyone; team leads for user-role people on their team and new invitees, and a password set through a
  lead's link acts at most as a user.
- **Only people invited by email get passwords.** SSO users and key-only users can't be given one, so removing them in
  the identity provider or revoking their key is enough.
- **Sessions** are a random token in an `HttpOnly`, `SameSite=Strict` cookie (`__Host-mo_session`, `Secure`, over
  HTTPS; `mo_session` over plain HTTP). The gateway keeps only its hash. A session lasts `auth.session_hours` (12) and
  follows the person's record within seconds (a minute at most if Redis is away). A password change ends your other
  sessions, a reset link all of them. Both also end laptop and agent sign-ins, and the keys `meritorder login` got with the old
  password.
- **Keys in the console.** "Sign in with an API key instead" opens a session tied to the key; revoking the key ends it.
- **Cross-site requests.** A cookie request that changes something must carry the `x-meritorder-console` header and,
  when the browser sends `Origin`, come from the gateway's own address (behind a renaming proxy, set
  `MERITORDER_PUBLIC_URL`). The model APIs never accept the cookie.

### SSO in the browser

With `auth.oidc` set, the sign-in page shows a "Sign in with …" button. It uses the authorization-code flow with
PKCE, returning to `/auth/sso/callback`. The gateway checks the ID token (signature, issuer, audience, expiry, nonce,
and for Google the Workspace domain) and opens a session with the same mappings as `meritorder login`; a disabled
person is refused. Each attempt is tied to the browser (a short-lived `mo_sso` cookie) and works once, within ten
minutes. A failure shows only the console's own sentence for a short code (`/ui/#sso-error=expired`), never text from
the link or the provider; the full reason is in the gateway's log.

| Provider | What to register |
|---|---|
| Entra | In the app registration: Authentication → Add a platform → **Web**, redirect URI `https://<gateway>/auth/sso/callback`, and a client secret in `MERITORDER_OIDC_BROWSER_CLIENT_SECRET`. Or, without a secret, the redirect URI under **Mobile and desktop applications** |
| Google | A second OAuth client of type **Web application** with that redirect URI. Its ID in `MERITORDER_OIDC_BROWSER_CLIENT_ID`, its secret in `MERITORDER_OIDC_BROWSER_CLIENT_SECRET`. The button shows only when both are set |
| Other OIDC providers | A client allowed the authorization-code flow with that redirect URI, and its secret if it's confidential |

The redirect URI is the gateway's public address. Set `MERITORDER_PUBLIC_URL=https://llm.example.com` (several,
comma-separated, if it has several) and requests can only choose among those. Without it, the address comes from each
request's `X-Forwarded-Proto` and `X-Forwarded-Host`, whoever sent them. Set `auth.oidc.redirect_uri` if you registered
something else. Where everyone should use SSO, set
`auth.local.enabled: false`: the password form and invite links go away, and keys still work.

### Two-factor sign-in

People with a password here can turn on two-factor (account menu → Two-factor sign-in). Signing in then also takes a
six-digit code from an authenticator app, on the console and in `meritorder login`
([decision 73](../decisions/073-two-factor-for-local-accounts.md)). SSO users get two-factor from their identity provider.

- **Turning it on** needs a session opened with your password or SSO, not a key, so a key holder can't add their own
  authenticator. You get ten single-use recovery codes, once, and your other sessions end.
- **Codes** are standard TOTP (SHA-1, 6 digits, 30 seconds, one step of drift), each usable once.
- **A reset link** sets a new password only with a code from the app or a recovery code.
- **A lost device:** a recovery code, or an admin's **Reset two-factor** on the People page (team leads can't).
- **Storage:** the secret is sealed (AES-256-GCM) with `MERITORDER_AUTH_KEY` when set, else stored as is; recovery
  codes as hashes.

### Console sign-in settings

| Setting | Default | What it does |
|---|---|---|
| `auth.local.enabled` | `true` | Password sign-in and invite links. Off: SSO and keys only |
| `auth.local.min_password_length` | `12` | 8 to 128 |
| `auth.local.invite_hours` | `72` | How long an invite or reset link works |
| `auth.local.only` | everyone | The only addresses that may have a password ([Emergency access](#emergency-access)) |
| `auth.local.require_two_factor` | `false` | A password alone acts as a user; the person's own role needs two-factor |
| `auth.session_hours` | `12` | How long a console sign-in lasts |
| `auth.agent_sign_in_days` | `30` | How long a laptop's sign-in, or an agent's to the MCP gateway, lasts ([Security](security.md)) |
| `auth.oidc.browser` | `true` | The console's SSO button |
| `auth.oidc.browser_client_id` | `client_id` | The client the browser signs in with (Google: the Web application client) |
| `auth.oidc.browser_client_secret_env` | | Variable holding that client's secret (`MERITORDER_OIDC_BROWSER_CLIENT_SECRET` in the shipped config) |
| `auth.oidc.redirect_uri` | browser's address + `/auth/sso/callback` | Set it if a proxy hides the public address |

### Emergency access

With SSO for everyone, keep one or two accounts for the day the identity provider is down:

```yaml
auth:
  local:
    only: [break.glass@example.com]   # nobody else may have a password
    require_two_factor: true          # without it, a password acts as a user, not an admin
```

1. Create it: `meritorder accounts create break.glass@example.com --role admin`.
2. Sign in, turn on two-factor, and keep the password and recovery codes in your vault.
3. Sign out, and sign in again with a code. **Check that you see the Config page.**
4. Only then remove the static admin key.

In a terminal, use `meritorder login --password --admin`: without `--password` it asks the provider that is down.

Every sign-in is in the
[audit trail](security.md#audit-trail).

## Limits on keys

```yaml
auth:
  keys:
    max_days: 90              # no new key lasts longer, or forever
    allow_admin_role: false   # admins sign in (meritorder login --admin) instead of holding a key
    known_people_only: true   # only for people who have signed in or come from your directory
```

These bind admins on the Keys page and the admin API. Keys that exist already keep their dates.

**Changing a key** without an outage: **Replace** on the Keys page (or `POST /v1/admin/keys/{id}/rotate`) makes a new key with the
same person, role, label and length, and lets the old one work for another 24 hours.

**A laptop's renewal token used twice** ends that sign-in, since two machines then hold it. Sign in again.

`meritorder login` ends the key this computer got the last time.

## Signing in with Entra

One Entra application does sign-in and SCIM:

1. Entra → Enterprise applications → New application → **Create your own application** → "Integrate any other
   application you don't find in the gallery (Non-gallery)".
2. Set `MERITORDER_OIDC_ISSUER=https://login.microsoftonline.com/<tenant-id>/v2.0` and `MERITORDER_OIDC_CLIENT_ID` to
   the app registration's Application (client) ID.
3. App registration → Token configuration → **Add groups claim** → Security groups. Without it `team_from_groups` and
   `role_from_groups` don't apply at sign-in (SCIM still applies them).
4. If users can't consent to apps in your tenant, **Grant admin consent** for Microsoft Graph's `openid`, `profile`,
   `email` and `offline_access`, or people see "Need admin approval".
5. For the console button, register the redirect URI ([SSO in the browser](#sso-in-the-browser)). For
   `meritorder login --device` and `meritorder login --admin`, turn on Authentication → "Allow public client flows". The browser
   sign-in doesn't need it.

**Who may come in.** By default, everyone in your tenant can sign in. Close that in one of these ways:

| Way | What it does |
|---|---|
| Entra: Enterprise applications → your app → Properties → **Assignment required: Yes** | Entra refuses anyone not assigned to the app. Do this first |
| `auth.oidc.required_groups: [<group object ID>]` | The gateway refuses a token that lists none of these groups |
| `auth.oidc.require_provisioned: true` | The gateway refuses anyone SCIM (or an admin) hasn't created |

Both settings also apply to Entra tokens that services send as their bearer token. They're checked when someone signs in, so
use SCIM too: it ends access when someone leaves.

Then map group object IDs to teams and roles in `auth.oidc` (`team_from_groups`, `role_from_groups`). A person's
record is keyed by their object ID (`oid`); the email shown is `preferred_username`, since Entra sends no `email` for
accounts without a mailbox. That address isn't verified, so it's never used for mapping.

The issuer, and the address its signing keys come from, must be `https://` (plain `http://` only for `localhost`).
Signing keys are fetched when a token names an unknown key, at most once every 30 seconds, and refreshed after an
hour.

**Group overage.** Someone in more than 200 groups gets a token without `groups`. The gateway doesn't call Microsoft
Graph, so they get `default_team` (with `required_groups`, a 403), and a warning is logged. Send only "Groups assigned to the
application" in Token configuration, or provision them with SCIM.

### SCIM provisioning

With `MERITORDER_SCIM_TOKEN` set, Entra pushes people and group changes to `/scim/v2` as they happen. Group changes
recompute team and role with the sign-in mappings (an admin's pin still wins). Anyone deactivated or removed in Entra
is disabled at once: their keys stop within seconds (spend history stays), their console sessions and agents'
sign-ins end, and their stored responses are deleted. `active` works both ways: if Entra sends them as active again,
they're enabled and their unexpired keys work again, unless an admin here disabled them. That ends their keys for good, and only an
admin can enable them.

**Changing the secret:** put the new one in `MERITORDER_SCIM_TOKEN` and the old one in `MERITORDER_SCIM_TOKEN_PREVIOUS`, restart,
give Entra the new one, then remove the old.

Setup, in Entra → Enterprise applications → your app → Provisioning:

1. Provisioning mode Automatic; Tenant URL `https://<gateway>/scim/v2`; Secret token = `MERITORDER_SCIM_TOKEN`; Test
   Connection. The gateway must be reachable from the internet.
2. **Map the object ID to `externalId`. This is required.** Attribute mapping → Provision Microsoft Entra ID Users →
   the row whose target is `externalId` → source attribute `objectId` (Entra's default is `mailNickname`). Otherwise
   one person gets two records.
3. Leave the group mapping as shipped: `objectId` → `externalId`, `displayName`, `members`.
4. Assign the groups to provision (needs Entra ID P1 or P2; otherwise assign people one by one), and start. Provision
   on demand checks one person or group at once.

How it behaves:

- **Matching.** Entra looks people up by `userName` first, so someone who signed in earlier keeps their record.
- **Groups** map by `externalId` only, never display name (a group's owner chooses it). Renaming changes nothing.
- **Leaving a group** recomputes team and role; if it was their assignment to the app, their record is disabled.
- **Disabling** someone in Entra sends `active: false` on the next cycle; sign-in is refused while disabled.
- Neither sign-in nor SCIM creates a person whose id is a static key's user or `admin`: the key would start acting as
  them. Rename the static key's user instead.

<details><summary>If step 2 was missed: two records per person</summary>

Someone provisioned before their first sign-in then has a SCIM record (id: mail nickname) and a sign-in record (id:
object ID, which owns their keys). The gateway handles this by the email address both share:

- Creating a person whose `externalId` isn't an object ID (with an Entra issuer) logs a warning and raises a daily
  alert saying what to change.
- Deactivating or deleting them in Entra disables every record with their email address, revokes the other records'
  keys and ends their sessions. Reactivating enables only the record SCIM knows; enable the other on the People page.
- Someone deactivated before they ever signed in is refused at first sign-in (403, naming the disabled record).
- A group change that lowers their role lowers it on the other record too. It never raises a role or moves a team
  there: a match by email address must not give anyone access.

Fix the mapping and restart provisioning: Entra then finds each person by email and updates the sign-in record.
Disable the leftover nickname records on the People page.

</details>

## Signing in with Google

Google uses the same `meritorder login` (in the browser once the Web client is set, else a device code) and `/auth/exchange` as Entra. What differs:

| | Entra | Google |
|---|---|---|
| Who can get a token | Members of your tenant | Anyone with a Google account. `hosted_domains` limits sign-in to your Workspace domains (the token's `hd`). Required: the gateway won't start with the Google issuer and no domains |
| Groups in the token | Yes (`groups`) | None. The gateway can read them ([Google Groups](#google-groups)); verified addresses and domains map too |
| Email | `preferred_username`, not verified, never mapped | `email` with `email_verified`; unverified is refused |
| Who the person is | `oid` | `sub` (addresses can change; `sub` never does) |
| Device login | A public client, no secret | A "TVs and Limited Input devices" client. Its secret goes with every poll, so the gateway hands it to `meritorder login` |
| Scopes | `openid profile email offline_access` | `openid email profile`, set automatically |
| Issuer in tokens | As discovered | `https://accounts.google.com` or `accounts.google.com` |

Setup:

1. Google Cloud console → **Google Auth Platform** (APIs & Services → OAuth consent screen): audience **Internal**.
2. **Clients → Create client**, type **TVs and Limited Input devices**. Copy the client ID and secret.
3. On the gateways (`.env` or the Helm secret):

   ```bash
   MERITORDER_OIDC_ISSUER=https://accounts.google.com
   MERITORDER_OIDC_CLIENT_ID=123456789012-abc.apps.googleusercontent.com
   MERITORDER_OIDC_CLIENT_SECRET=GOCSPX-...
   MERITORDER_OIDC_HOSTED_DOMAINS=example.com          # comma-separated if you have several
   ```

   The shipped config reads all four. If your configuration was saved from the console before these fields existed,
   fill in the secret and domains on Config → Access, keeping the secret as `${MERITORDER_OIDC_CLIENT_SECRET}`.

4. Map teams and roles in `auth.oidc` (or Config → Access) with `team_from_emails` and `role_from_emails`, as in the
   [Google Groups](#google-groups) example. A key with `@` in the middle is one address; `@example.com` or
   `example.com` is a domain. Matching ignores case and applies only to an `email` the token marks verified.

5. People run `meritorder login`, or with `--device` open `https://www.google.com/device` and enter the code.

**Refusals.** An account outside `hosted_domains` gets 403 "sign-in is limited to accounts in example.com"; an
unverified address gets 403 "this account's email address isn't verified". Both apply to a Google ID token sent
directly as a bearer token. Service accounts' tokens have no `hd`, so services use a `meritorder keys create` key. If
the issuer is written another way (`https://accounts.google.com:443`), every token Google signed is refused while
`hosted_domains` is empty.

**Leavers.** Google Workspace doesn't provision custom apps over SCIM, so a suspended account can't sign in again but
its keys work until they expire (`key_ttl_days`, 30 by default; 7 is reasonable with Google). To cut someone off now,
disable them on the People page. With Google Groups on, removing them from groups takes away that team and role at
the next refresh.

### Google Groups

Google's ID tokens have no groups, so the gateway can read them from the Cloud Identity Groups API and map them like
Entra groups, keyed by the group's address.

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
    role_from_emails:
      "carol@example.com": admin
    key_ttl_days: 7                     # see "Leavers" above
```

**Which mapping wins.** Team: the exact address in `team_from_emails`, then the first group in `team_from_groups`
they're in (nested too), then their domain, then `default_team`. Role: the highest any group, address or domain
gives; otherwise user. A team or role set on the People page beats all of them. Map only groups whose membership your
admins control.

**Setup** (a Google Cloud project and a Workspace super admin):

1. Google Cloud console → **APIs & Services → Library** → **Cloud Identity API** → **Enable**.
2. **IAM & Admin → Service Accounts → Create service account** (e.g. `meritorder-groups`), no IAM roles.
3. Let the gateways act as it, one of:
   - **GKE Workload Identity** (no key): bind the gateways' Kubernetes service account with
     `gcloud iam service-accounts add-iam-policy-binding meritorder-groups@PROJECT.iam.gserviceaccount.com --role
     roles/iam.workloadIdentityUser --member "serviceAccount:PROJECT.svc.id.goog[NAMESPACE/KSA]"`, annotate it in the
     Helm values (`serviceAccount.annotations: {iam.gke.io/gcp-service-account: <that email>}`), and leave
     `MERITORDER_GOOGLE_GROUPS_CREDENTIALS` unset. A pod has one Google identity: if it already has one for Vertex,
     give that one the role in step 4. Compute Engine and Cloud Run work the same way.
   - **A JSON key**, on one line (`jq -c . key.json`), in `MERITORDER_GOOGLE_GROUPS_CREDENTIALS`. With Helm's
     `secrets.mountAsFiles`, set `credentials_file: /run/secrets/meritorder/MERITORDER_GOOGLE_GROUPS_CREDENTIALS` so a
     rotated key needs no restart.
4. Google Admin console → **Menu → Account → Admin roles** → **Groups Reader** → **Assign admin** → **Assign service
   accounts** → add its email → **Assign role**. To limit it to security groups, choose that and set
   `security_groups_only: true`.
5. Set `MERITORDER_GOOGLE_GROUPS=true` (or **Read Google Groups** on Config → Access). `meritorder check` shows which
   identity the gateway will use; the first sign-in shows whether Google answers.

No domain-wide delegation is needed. The gateway asks for one read-only scope,
`https://www.googleapis.com/auth/cloud-identity.groups.readonly` (a `cloud-platform` token from Workload Identity also
works). Keys and tokens are never logged or stored.

| Behavior | Detail |
|---|---|
| When groups are read | At sign-in, and for anyone who used the gateway since their last read, once `refresh_seconds` (60) passed. A removal reaches every gateway in about two minutes |
| Nested groups | `searchTransitiveGroups` where the edition has it (Workspace Enterprise, Cloud Identity Premium); else direct groups followed one call per group |
| Google unreachable | The last groups read are kept for `keep_last_known_hours` (24), then the email and domain rules alone apply. Each step raises an alert that says what to fix |
| People page | A Google groups column: mapped groups, which mapping set team and role, whether Google answered. **Follow sign-in** reads and applies groups at once |

## People and teams

| What | Where it's managed |
|---|---|
| Who exists, and their groups | Your identity provider. People are created here at first sign-in, when issued a key, or by SCIM |
| Teams, with budgets, limits and model policy | Merit Order: Config → Teams |
| Which team and role someone gets | Entra groups, or Google groups and verified addresses and domains, mapped in Config → Access. Re-read at each sign-in |
| Exceptions | The People page: move someone or change their role (this pins them, so sign-in and SCIM don't override it), Follow sign-in, set a monthly limit, or disable them |

| Role | Sees | Can change |
|---|---|---|
| user | Their own usage | Nothing (`meritorder login` gets them a new key) |
| team lead | Their team: reports, requests, ledger export | Keys for people on their team (only `user` keys) |
| finance | Every team, aggregated: no per-request rows, exports or live feed (`/v1/reports/requests` and `/v1/console/feed` answer 403) | Nothing |
| admin | Everything, except other people's stored responses | Everything |

**A key never outranks its person.** A key acts as the lower of the role it was issued with and the role on the
person's record (user < team lead < finance < admin). Moving, demoting or disabling someone applies within seconds on
every gateway, to keys they already have and to static keys. Promotion applies only to keys issued afterwards. The
Keys page shows what each key acts as.

**Team leads' keys** ([decision 96](../decisions/096-lead-keys-for-own-team.md)). A lead issues and revokes keys only for themselves and
for user-role people already on their team. Anyone else needs an admin: another team, a lead, an admin, or an id with
no record yet. A key a lead made works only while that person stays on the team (401 otherwise) and is tagged
`issued_by_lead` on the Keys page. Keys made in the console or API expire after `expires_days` (default 90, at most
3650); only an admin makes one that never expires. A disabled person can't sign in: `POST /auth/exchange` answers 403.

Batches and uploaded files belong to the person and team that made them. An admin sees and cancels any batch but reads
no one else's results.

## Stored responses: who can read them

A team can turn on stored mode for OpenAI's Responses API (Config → Teams → Stored responses;
[Caching and sessions](caching-and-sessions.md)). **Then the gateway holds conversation content**: inputs, outputs and
conversation items, sealed with `MERITORDER_RESPONSES_KEY`, for the team's `retention_days` (required, no default).

| Who | Can |
|---|---|
| The person whose key made it, on that team | Read, list input items, chain from it, cancel (background), delete |
| A role in the team's `stored_responses.readers` | Read and chain from it (admins from any team, other roles on the same team). Not delete, not add to a conversation |
| Anyone else, admins included | Nothing: 404, as if it didn't exist |

Someone moved to another team can't read what they stored on the old one. Disabling someone, on the People page or
through SCIM, deletes their stored responses and conversations at once, including the providers' copies. Each stored
turn is one ledger row, checked against every budget; a chained turn is priced on the whole rebuilt conversation. The
console shows counts and sizes per team, never content.

## Secrets in a saved configuration

An admin who saves a configuration from the console chooses both a backend's key and its `base_url`, so a saved
configuration may read only what the operator allows. The YAML file on disk is the operator's and isn't checked.

| Field | May read |
|---|---|
| A backend's or bill source's `auth.value_env`, or `${NAME}` in its `auth.value` | A shipped provider key variable (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`, `AZURE_OPENAI_API_KEY`, `AZURE_FOUNDRY_API_KEY`, `XAI_API_KEY`, `DEEPSEEK_API_KEY`, `MISTRAL_API_KEY`, `MOONSHOT_API_KEY`, `ZAI_API_KEY`, `MINIMAX_API_KEY`, `ANTHROPIC_ADMIN_KEY`, `OPENAI_ADMIN_KEY`, `AZURE_EXPORT_SAS`, `COHERE_API_KEY`, `VOYAGE_API_KEY`, `JINA_API_KEY`, `DEEPGRAM_API_KEY`, `MERITORDER_EMBEDDER_KEY`), or any `MERITORDER_BACKEND_<NAME>` |
| The gateway's own secret fields | Only their own variable: `reporting.clickhouse.auth` `MERITORDER_CLICKHOUSE_PASSWORD`, `compressor.api_key_env` `MERITORDER_COMPRESSOR_KEY`, `auth.oidc.google_groups.credentials_env` `MERITORDER_GOOGLE_GROUPS_CREDENTIALS`, `auth.oidc.public_client_secret` `MERITORDER_OIDC_CLIENT_SECRET` (Google only), `auth.oidc.browser_client_secret_env` `MERITORDER_OIDC_BROWSER_CLIENT_SECRET`, a tool server's `auth.value_env` `MERITORDER_MCP_<NAME>`, `alert_webhook_env` `MERITORDER_TEAM_WEBHOOK_<NAME>`, `batches.key_env` `MERITORDER_BATCH_KEY` (and `_PREVIOUS`), `response_store.key_env` `MERITORDER_RESPONSES_KEY` (and `_OLD_KEYS`). A static key's `key_env` may name any variable |
| Any `*_file` field | A file inside `MERITORDER_SECRETS_DIR` (default `/run/secrets/meritorder`), named for a variable the field may read; `..` refused, symlinks resolved |
| `${NAME}` anywhere else | Only the variables the shipped config uses there (`AZURE_OPENAI_ENDPOINT`, `AWS_REGION`, `MERITORDER_ORG_BUDGET_USD`, …) |

Anything else (`MERITORDER_DATABASE_URL`, `MERITORDER_SCIM_TOKEN`, `MERITORDER_ALERT_WEBHOOK_URL`, a file elsewhere) is
refused with a message saying what the field may read. To allow more, set `MERITORDER_CONFIG_SECRET_ENVS` (secret
fields) or `MERITORDER_CONFIG_ENVS` (`${NAME}` elsewhere) on the gateways: comma-separated, a trailing `*` for a
prefix. Restoring an old version applies the same rules. A `*_env` or `*_file` field must hold a plain name or path
(`${NAME}` inside one is refused), and a file is checked again each time it's read. Literal secrets are refused
everywhere.

## Where budgets and limits are set

Every budget and limit is a field in the configuration, which comes from one of two places:

1. **The YAML file**, `config/meritorder.yaml` (or `MERITORDER_CONFIG`) with its `include:` files, until someone saves
   a configuration from the console.
2. **The newest version saved in Postgres**, once any exists. Saving on Controls or Config, restoring a version, or
   applying eval scores creates one. Every gateway, the worker and the controller then ignore the YAML file.

The first save copies the whole running document, includes merged, with `${NAME}` references kept as written. So an
environment variable sets a field only while the field still holds its `${...}`. Once an admin sets it on Controls,
the stored number wins. Clearing a field removes it: no limit, not the variable's value.

| Setting | Where to change it |
|---|---|
| Organization budget, GPU budget, GPU burn rate and replica caps, per-request cost limit | **Controls** (admins; finance can view), or `safeguards:` |
| Team budget, per-person default, per-session cap | **Controls** or **Config → Teams**, or `teams:` |
| Rate limits, model and backend policy, exploration | **Config → Teams**, or `teams:` |
| A level moved by the outcome report (`routing.level_map`) | **Reports → Levels** → *Apply*, **Config → YAML**, or `routing:` |
| One person's monthly limit | **People**, or `PATCH /v1/admin/users/{id}`. Kept on the user record, not the configuration |

**Saves never undo each other.** Each save names the version it was made from (`base_version`, from
`GET /v1/admin/config/source`; `null` while the file is in effect). If another version was saved since, the gateway
answers 409 and saves nothing; an advisory lock in Postgres makes exactly one of two concurrent saves win. Changes the
gateway or worker write for you (eval scores, an applied level, `auto_apply`) are checked the same way.
`base_version` is optional on `PUT /v1/admin/config` and `POST /v1/admin/config/versions/{id}/restore`.

A save is applied at once on the gateway that took it; others check a Redis token every 5 seconds, and the worker and
controller on each pass. **Config → History** lists versions and restores any as the newest. Saving needs Postgres
(`MERITORDER_DATABASE_URL`). If a stored version can't be loaded, a starting gateway isn't ready, and the worker and
controller don't run ([decision 128](../decisions/128-what-runs-while-a-store-is-away.md)).

### Settings for every team

```yaml
team_defaults:                  # what every team starts from; its own settings win
  user_budget_usd_month: 200
  max_session_usd: 25
  rate_limits: {user_rpm: 60}
team_rules:                     # what no team can change
  data_policy: {zero_retention: required}
  allowed_backends: ["*", "!openrouter*"]
routing:
  backend_order: [foundry-claude, anthropic, bedrock*]
```

- **Defaults and rules** take any setting a team has, and also hold for teams that aren't listed. A team that sets
  something else than a rule is an error when you save, and so is a misspelled rule.
- **`backend_order`**: where a model with several backends goes first. The next one is used when that one is full or failing.
  A session under way stays where its prompt cache is. A team can have its own order;
  `["*"]` means by price.

Edit these on Config → YAML.

### The configuration in Git

```bash
meritorder login --admin
meritorder config export gateway.yaml     # no secrets in it, only the names of their variables
meritorder config diff gateway.yaml       # the file against what runs now
meritorder config apply gateway.yaml --comment 'Cap sessions at $25'
```

To allow changes only through the file, set `MERITORDER_CONFIG_SOURCE=file` on every process. The gateways then ignore saved
versions, and the console can't save. People, keys, limits on a person and kill switches still work.

`MERITORDER_UPSTREAM_HOSTS` limits which hosts backends, tool servers, bill sources, the sign-in provider, the compressor and
ClickHouse may be on. List every one you use, sign-in too:

```bash
MERITORDER_UPSTREAM_HOSTS=api.anthropic.com,*.services.ai.azure.com,*.openai.azure.com,login.microsoftonline.com
```

Buckets for batch files and cost exports go in the same list, as `s3://my-bucket` or `gs://my-bucket`; Azure storage by its
host, `<account>.blob.core.windows.net`. A configuration that names
anything else is refused, and the gateway doesn't start with one: the error lists every host that's missing. Turn off the
backends you don't use (`enabled: false`), or they count too.

## Budgets

- **A request must fit every level**: organization, team and person (and the session's cap).
- **Each person can have their own monthly limit.** Otherwise the team's `user_budget_usd_month` applies. A person's
  limit replaces that default, higher or lower; `$0` stops their requests. Set it on the **People** page or with
  `PATCH /v1/admin/users/{id}` `{"budget_usd_month": 250}` (`null` clears it), or as `budget_usd_month` on a static
  key. The People page wins when both are set. A person's limit counts their whole month, across teams.
- **Checked before, counted after.** Spend is checked before a request is sent and counted when it finishes, in Redis
  counters seeded from the Postgres ledger, which stays the source of truth.
- **Alerts at 80% and 100%.** At 100% requests are refused with a 429 naming the budget.
- **Policy** sits beside budgets, per team: `allowed_models` and `allowed_backends`, globs with `!` exclusions.
  `allowed_backends: ["*", "!deepseek"]` keeps a team off DeepSeek's own API.

**Stepping down instead of refusing** (opt-in per team, `budget_step_down`, [decision 74](../decisions/074-cheaper-models-as-budget-runs-out.md)).
Once any budget that applies is `at` spent (0.8), new `auto` and tier tasks go to models at `level` (1) at most, even
above a client's `X-Route-Floor`. A named model is served as asked, and a task under way keeps its model. Requests are
tagged `budget_step_down`. `grace_share` (default 0) lets stepped-down requests go past the team's and person's
budgets by that share; the organization budget and `max_session_usd` stay hard.

```yaml
teams:
  platform:
    budget_usd_month: 5000
    budget_step_down: {at: 0.8, level: 1, grace_share: 0.1}
```

**Other spend that counts:**

- **Batches** are checked once, against their estimated cost at batch prices, and refused if that doesn't fit. The
  estimate is reserved in the counters until the worker settles each result. A GPU-bound request reserves its fallback
  provider's estimate. Rate limits and `max_session_usd` don't apply. A reservation counts in every month it's
  outstanding.
- **Judged labels** ([Routing](routing.md)) spend as `judged-labels:<team>` against the team and organization budgets,
  under `judged_labels.max_usd_month` (required). The worker alerts at 80% and 100% of the cap.
- **Exploration** (with the learned router on, shadow at least) sends a few `auto` task starts a level up or down.
  Exploring up stops once any applicable budget is 90% spent. It never passes `allowed_models`, `allowed_backends` or
  the per-request limit. Tagged `explore` and `explore_from`.

<details><summary>How the counters stay right: reconciliation and retried ledger writes</summary>

- **The worker reconciles** every cycle (a minute): each month counter (organization, team, person) against the
  ledger plus batch reservations. It reads the counter, sums the ledger, reads the counter again; only a sum outside
  both readings is a difference. One off the same way two cycles running is corrected by the smaller difference, by
  adding it. One worker checks at a time (a Redis lease). Compose runs Redis without persistence so a stale snapshot
  can't restore old counters ([Deployment](deployment.md)).
- **A lost counter** (flush, failover, eviction) is reseeded from the ledger by the next request.
- **A ledger row that can't be written is retried** after 1 s, then 2, up to every 30 (a write taking over 10 s counts
  as failed), and is written once however often it's tried. While rows wait, no counter is corrected downwards. At
  most 10,000 wait; past that, or for a row Postgres refuses, or after 10 failures while others succeed, the row is
  dropped and logged with its cost. Watch `meritorder_ledger_rows_retried_total` and alert on
  `meritorder_ledger_rows_dropped_total{reason}` (full, refused, failed, shutdown).

</details>

### Discounts and cost centers

- **A negotiated discount:** `backends.<name>.discount_pct: 12` takes 12% off every price there, a route's own `price:` too.
  Routing, budgets and reports then count what you pay. Compare with the invoice in Reports → Bills.
- **Cost centers:** `teams.<name>.tags: {cost_center: "4711"}` labels every request of a team. With SCIM, map
  `department` and `employeeOrgData.costCenter` in Entra's provisioning to the enterprise attributes `department` and `costCenter`,
  and each person's requests carry `department` and `cost_center`. A person's win over their team's, and neither can be changed by a
  key or a request header.
- **Where nothing sets one,** a client can still name its own in `X-MeritOrder-Tags`. Close that with a value for everyone:
  `team_defaults: {tags: {cost_center: none, department: none}}`.
- **Reports** group and filter by these like any [tag](reporting.md).

## Limits that stop runaway spend

| Setting (per team) | What it does |
|---|---|
| `budget_usd_month`, `user_budget_usd_month` | Monthly caps for the team, and the default for each person on it. Refused at 100%, alerts at 80% |
| `max_session_usd` | Stops one session (typically an agent stuck in a loop) once it has spent this much. A Claude Code session's subagents and side requests count toward it |
| `rate_limits: {user_rpm, user_tpm, team_rpm, team_tpm}` | Requests and prompt tokens per minute; 429 with `Retry-After` |
| `spend_spikes` | When a person's hour of spend raises an alert, in place of the [organization's rule](#organization-wide-safeguards) |
| `alert_webhook_env` | Name of the variable holding the team's own webhook URL, `MERITORDER_TEAM_WEBHOOK_<NAME>`, set on the worker. The team's budget, spike and digest messages go there instead of the organization's webhook; the console still lists the alerts |

## Organization-wide safeguards

Hard limits for everyone, admins' GPU pins included. The console's **Controls** page shows each one next to this
month's spend and pace; an admin changes them there. These act on the gateway's own ledger, request by request: the
fastest stop there is. Cloud budgets (AWS Budgets, Azure Cost Management) see spend hours later, so treat them as a
backstop for traffic that doesn't go through the gateway.

| Setting | Variable in the shipped file | Default if unset | What it does |
|---|---|---|---|
| `org_budget_usd_month` | `MERITORDER_ORG_BUDGET_USD` | no limit | All LLM spend: the ledger, running batches' reservations, and GPU time no request paid for ([Reporting](reporting.md#gpu-time-in-spend)). At 100% every request is refused |
| `gpu_budget_usd_month` | `MERITORDER_GPU_BUDGET_USD` | no limit | GPU time alone (replicas × hourly price); also counts in the org budget. At 100% GPUs drain and none start, pins included |
| `max_gpu_usd_per_hour` | `MERITORDER_MAX_GPU_USD_PER_HOUR` | no limit | Burn-rate cap for the fleet. A GPU with no price is never started |
| `max_gpu_replicas` | `MERITORDER_MAX_GPU_REPLICAS` | no limit | Replica cap across all deployments |
| `max_request_usd` | `MERITORDER_MAX_REQUEST_USD` | 25 | Per-request worst case ([below](#the-per-request-limit)) |
| `alert_at` | | `[0.8, 1.0]` | Fractions of the org and GPU budgets that send alerts |
| `spend_spikes` | | `{factor: 5, min_usd: 20, new_person_days: 7}` | Alerts when a person's last hour cost at least `min_usd` and `factor` times their average hour over 7 days, at most once a day. People who started in the last `new_person_days` have no average yet, so none for them. `enabled: false` turns it off |

A variable is read only while its field still holds the `${...}` reference
([Where budgets and limits are set](#where-budgets-and-limits-are-set)). GPUs can also be stopped, pinned or stopped
all at once from the console ([GPUs](gpus.md)).

**What "spent" means.** One total (`spend.budget_spend`) is what admission, Controls, the attention panel and the
alerts all use: the month's ledger, plus running batches' reservations, plus, for the organization only, GPU time no
request paid for. Teams and people pay their GPU requests' shares of GPU time; idle time is the organization's alone.
A person's spend counts across every team they were on this month.

### The per-request limit

A request that sets `max_tokens` is checked at its worst case. Cheaper candidates are tried instead, and if none fit
it's refused (400) with what it would have cost. A request without `max_tokens` may write as much as fits under the
limit: `x-meritorder-max-tokens` says how much it got, and `x-meritorder-max-tokens-source: cost limit` that it was
trimmed. It's refused only if its input alone costs more. Self-hosted routes count as $0.

The worst case counts each part at the most it can cost:

- **The prompt** at its highest possible token price: input, or cache write where higher (Claude's 1.25 × input), or
  the 1-hour write price (2 × input) when the request or backend (`cache_ttl_seconds`) uses an hour.
- **The output** at `max_tokens` (or the allowance) × output price, for each of `n` choices.
- **OpenAI's hosted tools** on a Responses backend: 50 calls (the gateway's `max_tool_calls` cap, or the request's
  lower one) at the dearest tool's price. Each code interpreter counts as one container at its requested size, or 64 GB
  when named by id or unknown ([decision 110](../decisions/110-code-interpreter-priced-by-container.md)).
- **Price-raising options** (`inference_geo`, `speed`): every price times the route's multiplier.

Long-prompt tiers apply as billed. Token counts are estimates, so a bill can pass the limit by the estimate's error.
Claude's own web searches aren't bounded unless the tool sets `max_uses` ($10 per 1,000 searches).

## What gets charged

| Backend | Charged to the budget |
|---|---|
| API | Cached, uncached and output tokens at the route's live list price (OpenRouter's catalog or LiteLLM's list, refreshed every 15 minutes) or its `price:` override. For OpenRouter, what it billed (`usage.cost`), plus its fee for buying credits (`purchase_fee_pct`, 5.5% as shipped; `MERITORDER_OPENROUTER_FEE_PCT`). `billed_cost: reported` or `catalog` on a backend chooses |
| Embeddings | The reply's tokens at the input price; on a GPU, its time. A reply without usage is counted by the gateway, never free |
| Self-hosted | Chargeback: the GPU time the request's tokens take at `capacity_tokens_per_second`, at the replica's hourly price (SkyPilot's catalog, a Kubernetes node type's price, else `gpu_cost_per_hour`). Idle time isn't charged to anyone |
| Anthropic server tools | Web search at $10 per 1,000 (`price.web_search_per_1k`) on top of tokens. Web fetch adds only tokens; code-execution container time isn't modeled |
| OpenAI hosted tools | On `api: responses` backends, each call at the route's `price.hosted_tool_per_1k`. A tool or container size with no price isn't sent; the reply names it in `x-meritorder-dropped-tools` |
| Price-raising options | Claude's `inference_geo` (not `global`) and `speed` (not `standard`) go only to routes with `price.option_multipliers`, and are charged at that. No such route: 400. Refused in batches |
| No usage in the reply | Charged at the gateway's estimate, tagged `usage: estimated` ([Reporting](reporting.md#estimated-rows)). A batch result without usage is charged its reservation |
| Batch requests | The route's batch price: the list's, else the provider's discount (half; Moonshot 40%, xAI 20%), or `price.batch`. On a GPU, its GPU time |

Budgets use chargeback; the router uses marginal cost. They answer different questions.

**Pricing what a provider charges on top.** Write it on the route. A `price` that sets only these keeps the list's
token prices:

```yaml
models:
  gpt:
    routes:
      - {backend: openai, model: gpt-x, price: {hosted_tool_per_1k: {web_search: 10, file_search: 2.5, code_interpreter: 30, code_interpreter_4g: 120}}}
  claude-opus:
    routes:
      - {backend: anthropic, model: claude-opus-x, price: {option_multipliers: {inference_geo: {us: 1.1}, speed: {fast: 2}}}}
```

The shipped `openai` routes carry OpenAI's published prices as of December 8, 2026: web search $10 and file search
$2.50 per 1,000 calls, code interpreter containers 1 GB $0.03, 4 GB $0.12, 16 GB $0.48, 64 GB $1.92 per 20-minute
session. Check them against OpenAI's page. Image generation and computer use have no published per-call price, so none
ships and they aren't sent. Dated and preview tool names count as one (`web_search_preview` is `web_search`). A remote
MCP server's tools and OpenAI's tool search cost nothing per call and always pass.

<details><summary>How code interpreter containers are charged</summary>

OpenAI bills a container per 20-minute session. The reply names the containers used but not for how long, so each
container a reply used is charged one session at its own size (`code_interpreter` for 1 GB, `code_interpreter_4g`,
`_16g`, `_64g`). A container reused by later turns is charged on each: this errs high, never low.

The size comes from `GET /v1/containers/{id}` (the route's key, at most 3 seconds), cached until the container
expires, and only for ids shaped like OpenAI's. The lookup never holds up the reply, so `x-meritorder-cost-usd` can be
lower than the ledger row, written after it. If the size can't be found, a container that may have existed before is
charged at the dearest size the route prices (`usage: estimated`); one made for this reply at the requested size
(`container.memory_limit`, default 1 GB). A request naming a container goes only to a route that prices 64 GB. A
stream that ends early (499, 502) is still charged the hosted calls that streamed, tagged `usage: estimated`.

</details>

**A price list's mistake isn't followed** ([decision 99](../decisions/099-price-outliers-held-a-day.md)). OpenRouter's `-1` price means
unpriced, not free. A refreshed price below a tenth or above ten times the route's last price, for any unit, is held
back: routing keeps the last price, the worker alerts, and the Models page and the admin API (`prices.held`) list it.
If the list still says so after 24 hours, it's applied. Set the route's `price:` to settle it sooner.
`meritorder prices refresh` follows the same rules.

**An unknown price is never served as free.** An API route with no price can't be used: `auto` skips it, and a
request that names it gets a 503 ("no price known for this route yet; set `price:` or wait for the price list")
unless another priced route exists. The worker raises a daily critical alert per route. Self-hosted routes are priced
by GPU time; mock backends need a `price:` (the shipped mocks have one).

**Output tokens include thinking.** Some OpenAI-format providers leave reasoning out of `completion_tokens` (Vertex's
OpenAI-compatible endpoint, measured December 8, 2026: `completion_tokens: 6`, `reasoning_tokens: 187`,
`prompt_tokens: 49`, `total_tokens: 242`). So for every Chat Completions reply the gateway compares `total_tokens` with
`prompt_tokens + completion_tokens` and counts what's left as output ([decision 106](../decisions/106-output-tokens-from-total.md)):

| The reply says | Output tokens counted |
|---|---|
| total = prompt + completion, or no `total_tokens` | `completion_tokens` |
| total is larger, with `reasoning_tokens` | `completion_tokens` plus the difference, up to `reasoning_tokens` (6 + 187 = 193) |
| total is larger, no `reasoning_tokens` | `completion_tokens` plus the difference |
| total is larger by exactly the cached tokens | `completion_tokens` (the cached part was left out of the prompt) |

The ledger, budgets, `x-meritorder-cost-usd` and translated replies use that count. A Chat Completions client on a
Chat Completions backend gets the provider's `usage` untouched. When a stream reports usage more than once, each
report that counts the prompt replaces the last. OpenRouter returns `usage.cost` without being asked; a response
without it is charged at the catalog price.

Some `anthropic-beta` features (such as 1M-token context) change pricing in ways the cost model doesn't track. List the
betas a backend may forward with `anthropic_betas: [...]` (prefix match; unset forwards everything).

These are computed costs. Reports → Bills checks them against each provider's own cost data
([Reporting](reporting.md#checking-costs-against-the-bills)).

## The savings ledger

One row per request, written asynchronously. It never holds prompt or response text.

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

How savings are calculated and reported: [Reporting](reporting.md).

## Data policy

Each backend can declare who receives its data and what your agreement says (`provider`, `zero_retention`,
`trains_on_data`, `hipaa`). Callers narrow where their requests go with `X-MeritOrder-Allowed-Providers` and
`X-MeritOrder-Zero-Retention`, and a team's `data_policy` applies to all its requests; headers can tighten it, never
loosen it. The full rules are in [Security](security.md#data-policy).

**HIPAA.** For protected health information, set `data_policy.hipaa: required` on the team and `hipaa: true` only on
backends a signed BAA covers. Every endpoint then routes only to covered backends, provider-run tools are refused, and
the gateway keeps no copy of the content. Setup per provider, what's refused and what's kept: [Speech and
HIPAA](speech-and-hipaa.md).
