# Roll out to a company

Eight steps from an empty cluster to everyone's coding tools, with what to check before each next one. The details live in
the other guides; this page is the order, the decisions and the gates.

> [!WARNING]
> **Nobody has run Merit Order in production yet**, and there has been no outside security review. What has been tried
> against real services, and what hasn't, is on the [status page](../reference/status.md). Plan a pilot, not a launch.

| Step | Who | Gate to the next one |
|---|---|---|
| [1. Terms, data rules, providers](#1-terms-data-rules-and-providers) | Legal, security, procurement | Written answers |
| [2. Deploy](#2-deploy) | Platform | A restore and a rollback have worked |
| [3. Sign-in](#3-sign-in) | Identity | Someone removed from the group is out |
| [4. Providers and overflow](#4-providers-and-overflow) | Platform | A stopped provider goes unnoticed |
| [5. Teams, budgets, limits](#5-teams-budgets-and-limits) | Finance, team leads | A test person hits their limit |
| [6. Laptops](#6-laptops) | IT | A clean laptop works with no typing |
| [7. Pilot](#7-pilot) | Everyone above | The numbers below |
| [8. Run it](#8-run-it) | Platform, support | |

## 1. Terms, data rules and providers

- **Use the company's own API or cloud accounts** (Anthropic API, Foundry, Bedrock, Vertex AI, Azure OpenAI), paid by use. That's
  what Merit Order is built for.
- **Claude Team or Enterprise seats are something else.** With a gateway key, Claude Code doesn't use the person's claude.ai
  login: seat allowances don't apply, and this use doesn't show in Claude's own admin console. If you want to send those logins
  through a gateway, get Anthropic's answer in writing first. This isn't legal advice.
- **Other models in Claude Code** work (`auto` may pick them), but Anthropic doesn't support it. Decide whether the pilot allows
  it; `allowed_models: ["claude-*"]` keeps to Claude.
- **Who may receive prompts:** write the list of providers and regions, and whether zero data retention is required. Some
  models need 30-day retention at the provider, so a zero-retention rule leaves them out.
- **What the gateway keeps:** who, when, model, tokens and cost, never the prompt, unless you turn on a feature that stores
  content ([data policy](security.md#data-policy)). Tell people what is recorded, and ask your works council or privacy office
  where that applies.

## 2. Deploy

Use Kubernetes with managed Postgres and Redis: [topology](deployment.md#topology-production), and
[Azure](deployment.md#azure-aks) for the services to choose and a values file to copy.

- At least 2 gateways, 1 worker, in the company network. Only `/scim` needs to be reachable from the internet.
- Secrets from your secret store. Set `MERITORDER_AUTH_KEY`, `MERITORDER_PUBLIC_URL` and, to limit where requests can go,
  `MERITORDER_UPSTREAM_HOSTS` and `networkPolicy.egress`.
- [Verify the image](deployment.md#verifying-an-image) and pin its digest.
- **Load balancer timeouts:** a long answer streams for minutes. Set them as
  [described](deployment.md#timeouts-on-azure) before anyone uses it.

**Gate:** restore a backup into a scratch database, roll one version back ([how](operations.md#upgrade-and-roll-back)), and run a
[load test](deployment.md#load-test) at the number of sessions you expect. It costs nothing.

## 3. Sign-in

1. [Connect Entra](access-and-budgets.md#signing-in-with-entra), with **Assignment required: Yes**, and
   [SCIM](access-and-budgets.md#scim-provisioning). Map `department` and `costCenter` too if you charge back.
2. Map groups to teams and roles. Keep admins to a few people.
3. Close the other ways in:

```yaml
auth:
  oidc: {require_provisioned: true}
  local: {only: [break.glass@example.com], require_two_factor: true}
  keys: {max_days: 90, allow_admin_role: false, known_people_only: true}
```

4. Make the [emergency account](access-and-budgets.md#emergency-access) and sign in with it. Then remove the static admin key.

```bash
kubectl -n meritorder exec -it deploy/mo-meritorder-gateway -- meritorder accounts create break.glass@example.com --role admin
```

Admins who use `meritorder login --admin` in a terminal need "Allow public client flows" on the Entra application.

**Gate:** take a test person out of the Entra group. Their console session and tools must stop once Entra's next provisioning run
arrives (up to about 40 minutes). `meritorder stop user` works within seconds.

## 4. Providers and overflow

Give each important model at least two places to run, and say which comes first:

```yaml
routing:
  backend_order: [foundry-claude, bedrock*, anthropic]
backends:
  foundry-claude: {discount_pct: 10}   # your agreement, if you have one
```

- **Ask for quota early.** Cloud accounts often start with little or none for the newest models, and it can take days.
- Prefer workload identity over keys ([Azure](deployment.md#azure-aks)).
- `meritorder check` lists which models can run with the credentials it finds. Then send one request to each.

**Gate:** `meritorder stop backend foundry-claude --minutes 10` while someone works. They should notice nothing, and Reports →
Requests should show the other provider.

## 5. Teams, budgets and limits

Start with one rule for everyone and few exceptions ([settings for every team](access-and-budgets.md#settings-for-every-team)):

```yaml
safeguards: {org_budget_usd_month: 20000}
team_defaults:
  tags: {cost_center: none}            # so nobody can name their own
  user_budget_usd_month: 200
  max_session_usd: 25
  rate_limits: {user_rpm: 60}
team_rules:
  allowed_backends: ["*", "!openrouter*"]
```

The numbers are examples. Set yours after a week of the pilot, from Reports → Overview.

- Budgets bind in the gateway. Set a spending limit at each provider as well.
- Send alerts to a channel someone reads: `MERITORDER_ALERT_WEBHOOK_URL`, and a team's own with `alert_webhook_env`.
- Keep the configuration in Git, and apply it with
  [`meritorder config`](access-and-budgets.md#the-configuration-in-git).

**Gate:** give a test person a $1 limit and use it up. The message must tell them what to do next.

## 6. Laptops

Push two files with your device management (Intune, Jamf):

1. The [sign-in helper](connect-your-tools.md#the-sign-in-helper-for-company-laptops), one Python file.
2. Claude Code's `managed-settings.json`, which `meritorder setup claude-code --managed` prints.

People type nothing: the browser opens the first time a tool needs a sign-in. For Codex and pi, `meritorder setup` writes each
person's settings. Python 3.9 or newer must be on the laptop, and the helper hasn't been tried on Windows yet.

Settings pushed this way apply to every Claude Code session on that laptop. Push them only to the pilot's device group.

Then fill in **Config → Help page** and send people `https://<your gateway>/help`: how to start, what is recorded, what each
message means and who to ask ([the help page](help-page.md)).

**Gate:** a clean laptop, a person who has read only that page, and a first answer within five minutes.

## 7. Pilot

| Stage | Who | How long | Go on when |
|---|---|---|---|
| 1 | 5 to 10 people who will complain | 2 weeks | No lost work, and every refusal was explained |
| 2 | One department | 4 weeks | The bill matches, support is quiet |
| 3 | Everyone, a department at a time | | |

Look at these every week:

| Question | Where | Worry when |
|---|---|---|
| Does it work? | Share of 5xx answers ([alerts](operations.md#alerts)) | Above 1% |
| Is the cost right? | Reports → Bills | More than 2% from the invoice |
| Does it save? | Reports → Breakdown, by team and by model | Savings come from one team or one model only |
| Is the work as good? | Ask people, and Reports → Levels | They switch the model by hand |
| What gets refused? | Reports → Refused | The same reason for several people |

These limits are starting points, not measurements. Begin with named models if quality worries you, and turn on `auto` for volunteers.

Before stage 3, with a database as large as you expect in a year, check that the worker's cycle and the reports stay quick. That
hasn't been measured at a whole company's volume.

## 8. Run it

- **On call:** the [alerts](operations.md#alerts) and a page for [each thing that fails](operations.md#when-something-fails).
- **An incident:** [kill switches](security.md#kill-switches) stop a person, team, model, provider or everything. Practice once.
- **Support:** ask people for the `x-meritorder-request-id` or the time. Reports → Refused has the reason.
- **Auditors:** the [audit trail](security.md#audit-trail) records changes and refusals, and can be sent to your SIEM.
- **The way back:** remove the pushed Claude Code settings, and people sign in with their own accounts again. They need those
  accounts to exist. Write down who decides this, and
  [what you lose](operations.md#let-people-work-without-it).

## What isn't there yet

Know these before you commit:

- Postgres and Redis sign-in with Entra or IAM: a password and an access key are needed.
- Approval of a configuration change by a second admin. Use the file in Git, where a review does this.
- Team leads changing their own team's settings. Admins do it.
- Separate provider keys for each team.

## Related

[Deployment](deployment.md) · [Access and budgets](access-and-budgets.md) · [Security](security.md) ·
[Connect your tools](connect-your-tools.md) · [Operations](operations.md) · [Status](../reference/status.md)
