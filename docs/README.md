# Merit Order docs

Merit Order is a self-hosted LLM gateway that lowers what you spend on LLMs without changing how people work. Your
tools keep their own API; each request goes to the cheapest model and backend that is good enough for it, and the
ledger shows what that saved.

![Your tools send requests to the Merit Order gateway, which levels the work, keeps the models that qualify, and picks the cheapest route among your GPUs and provider APIs](img/overview-merit-order.svg)

New here? Run the [Quickstart](quickstart.md), then read [Concepts](concepts.md).

## Read in this order

| Doc | What you'll learn |
|---|---|
| [Quickstart](quickstart.md) | **Start here.** From clone to a routed request in 5 minutes, then Claude Code on it |
| [Concepts](concepts.md) | Levels, scores, the cheapest qualifying route, context windows, GPUs, with real numbers; glossary |
| [Connect your tools](guides/connect-your-tools.md) | Claude Code, Codex CLI, pi and the SDKs; sign-in and keys; request headers |
| [Feature sheet](feature-sheet.md) | Each way it saves money with a worked example, and how it compares |
| [Routing](guides/routing.md) | How a model and backend are picked: levels, scores, marginal and switching cost, the learned router |
| [Caching and sessions](guides/caching-and-sessions.md) | Sessions, prompt caches, compression, the Responses API's stored mode |
| [GPUs](guides/gpus.md) | When your GPUs start and stop, break-even, overflow to APIs |
| [Speech and HIPAA](guides/speech-and-hipaa.md) | Medical and dental visit transcription end to end, on HIPAA-eligible backends |
| [Access and budgets](guides/access-and-budgets.md) | Sign-in, people and teams, keys, roles, budgets and safeguards |
| [Security](guides/security.md) | Data policy, request screening, moderation, audit, the MCP gateway |
| [Set up on one server](guides/setup-one-server.md) | Six steps, each with a check: HTTPS, sign-in, a limit, a first answer |
| [Set up on Azure](guides/setup-azure.md) | Eight steps on AKS with Entra, Foundry and Key Vault; not yet tried on a real cluster |
| [Deployment](guides/deployment.md) | Docker Compose or Kubernetes, configuration, secrets, scaling |
| [Roll out to a company](guides/enterprise-rollout.md) | Eight steps, from terms and sign-in to a pilot and then everyone, with a gate after each |
| [The help page for your people](guides/help-page.md) | The page on your gateway to send around, as a link or a PDF |
| [Operations](guides/operations.md) | Alerts, backup and restore, upgrades and rollback, what to do when something fails |
| [Reporting](guides/reporting.md) | Spend and savings by user, team, project and day; bills; exports |
| [Evals](guides/evals.md) | Model quality from benchmarks or your own graded tasks |
| [Architecture](reference/architecture.md) | The processes, the stores, and what each one owns |
| [Request flow](reference/request-flow.md) | One request start to finish; every endpoint and header; batches |
| [How it decides](reference/how-it-decides.md) | Every routing and scaling rule as diagrams, with the thresholds |
| [Status](reference/status.md) | What's verified, and what still needs live accounts |
| [Live checks](reference/live-checks.md) | How to run each check 0.2.0 waits for: setup, commands, what passes |
| [Decisions](decisions/README.md) | What was decided, why, and what's still open |

Outside docs/: [README](../README.md), [ROADMAP](../ROADMAP.md), [CONTRIBUTING](../CONTRIBUTING.md),
[SECURITY](../SECURITY.md) and [CHANGELOG](../CHANGELOG.md).

## Where to go

| If you want to… | Go to |
|---|---|
| Try it on your laptop | [Quickstart](quickstart.md) |
| Set it up for real, step by step | [On one server](guides/setup-one-server.md), [on Azure](guides/setup-azure.md) |
| Send people something to read | [The help page](guides/help-page.md) |
| Roll it out to a company | [Roll out to a company](guides/enterprise-rollout.md) |
| Point Claude Code, Codex or pi at it | [Connect your tools](guides/connect-your-tools.md) |
| Know why a request went where it did | [Concepts](concepts.md), then [How it decides](reference/how-it-decides.md) |
| Run it for a team | [Deployment](guides/deployment.md), [Access and budgets](guides/access-and-budgets.md) |
| Keep it running, upgrade it, restore it | [Operations](guides/operations.md) |
| Cap spend | [Access and budgets](guides/access-and-budgets.md) |
| Run open models on your GPUs | [GPUs](guides/gpus.md) |
| Keep data with certain providers, or handle PHI | [Security](guides/security.md), [Speech and HIPAA](guides/speech-and-hipaa.md) |
| Show finance what it saved | [Reporting](guides/reporting.md) |
| Decide whether to adopt it | [Feature sheet](feature-sheet.md), [Status](reference/status.md) |

> [!NOTE]
> **Pre-production: version 0.1.0.** Most of Merit Order is tested only against mocks of each provider's API.
> These docs describe `main`; what the 0.1.0 images don't have yet is under [Unreleased](../CHANGELOG.md#unreleased).
> [Status](reference/status.md) lists what has been checked live; 0.2.0 comes once the rest is
> ([ROADMAP](../ROADMAP.md#020-the-live-checks)).

## Six ideas behind the design

1. **Marginal cost, not list price.** A GPU that's already running is paid for this hour, so its spare capacity is
   nearly free. Use it, even for a better model than the task needs.
2. **Moving a session costs money.** Prompt caches live on the backend. The router counts the rebuild before it
   moves anything.
3. **The harness owns the conversation.** The gateway keeps routing metadata, never content, except where a team opts
   in: the response cache, the Responses API's stored mode, and batch files held sealed until they're sent.
4. **APIs are the floor, GPUs an optimization.** Every self-hosted model should also have an API route, so a GPU is
   never a single point of failure. The console warns about any that doesn't.
5. **Clone and run.** `docker compose up` gives a working gateway: on mocks with no keys, on real providers with one.
   GPUs, sign-in and Kubernetes are opt-in layers.
6. **Every cost sits next to its switch.** Anything that spends money shows what it costs and can be capped or
   stopped from the console.
