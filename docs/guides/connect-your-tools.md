# Connect your tools

Point a tool's base URL at Merit Order and give it a key. The tool keeps speaking the API it already speaks, and Merit
Order translates when the chosen model speaks the other one. Claude Code, Codex CLI and pi each take one command.

```bash
meritorder login --gateway https://llm.example.com
meritorder setup claude-code     # or: setup codex, setup pi
```

| Tool | API it speaks | Gateway endpoint | Setup |
|---|---|---|---|
| Claude Code | Anthropic Messages | `/v1/messages` | `meritorder setup claude-code` |
| Codex CLI | OpenAI Responses, over WebSocket | `/v1/responses` | `meritorder setup codex` |
| pi | OpenAI Chat Completions | `/v1/chat/completions` | `meritorder setup pi` |
| OpenAI SDKs, Cursor, most tools | Chat Completions or Responses | `<gateway>/v1` | base URL and key |
| Anthropic SDKs | Anthropic Messages | `<gateway>` | base URL and key |

## Install the CLI

The `meritorder` command signs you in and writes each tool's config. Install it with [uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
uv tool install git+https://github.com/therick/meritorder     # from a clone: uv tool install .
```

Your gateway shows these steps with its own address filled in at `/help` ([the help page](help-page.md)).

Rolling it out to a company? People don't need the CLI, only one file:
[the sign-in helper](#the-sign-in-helper-for-company-laptops).

## Sign in or use a key

People sign in; keys are for machines. `meritorder login` signs you in and your tools get their credential from it.

```bash
meritorder login --gateway https://llm.example.com    # opens the browser; email and password where there's no SSO
meritorder use-key <key> --gateway https://llm.example.com   # a key an admin gave you
meritorder token                                      # print a credential that works now
```

| Sign-in | When | What's kept on the laptop |
|---|---|---|
| Browser | The gateway has SSO in the browser. The default there | A token for an hour, renewed without you for 30 days (`auth.agent_sign_in_days`) |
| Device code (`--device`) | A computer with no browser, or SSO without a browser sign-in | A 30-day key (`auth.oidc.key_ttl_days`) |
| Email and password | Local accounts | A 30-day key |

**Every one of these acts as a user, even for an admin**, because a coding agent can read it: text an agent picks up from a
web page shouldn't be able to change your gateway ([decision 123](../decisions/123-laptops-sign-in-with-short-tokens.md)).
For admin commands, `meritorder login --admin` saves a key with your own role; sign in again without it afterwards.

```mermaid
sequenceDiagram
    actor U as You
    participant CLI as meritorder CLI
    participant IdP as Entra, Google or OIDC
    participant G as Gateway
    U->>CLI: meritorder login
    CLI->>G: Opens the gateway's sign-in in your browser
    G->>IdP: Your organization's sign-in
    IdP-->>G: Who you are
    U->>G: Allow this computer
    G-->>CLI: A one-hour token and one to renew it
    Note over CLI,G: Later, for each tool: a fresh token, no browser
```

- **Where it lives.** `~/.config/meritorder/` (under `$XDG_CONFIG_HOME` when set), readable by you alone: `sign-in.json`
  after a browser sign-in, `api_key` for a key, and `credentials.json` with the gateway URL. Tools ask for the credential
  when they need it, so signing in again needs no change to their configs. The exception: after moving from a key to a
  browser sign-in, run `meritorder setup` again.
- **Signing out.** `meritorder-signin logout`, or My usage → Tools signed in as you, which also lists your other computers.
- **Which gateway and key a command uses.** `--gateway` and `--key` first, then `MERITORDER_URL` and
  `MERITORDER_API_KEY` from your shell, then what `meritorder login` saved. These commands never read a `.env` in the
  folder you run them in: a repository you cloned can't choose where your key goes.
- **`setup --key <key>`** saves that key to the key file when it differs from the one there.
- **Services and CI** use a key an admin makes: `meritorder keys create --user ci@example.com --tag project=checkout`,
  or an Entra token as the bearer token.

How sign-in, roles and keys work for admins: [Access and budgets](access-and-budgets.md).

### The sign-in helper, for company laptops

`src/meritorder/signin.py` is one file that needs only Python 3.9 or later, so IT can read it, sign it and push it with
their device management, as `/usr/local/bin/meritorder-signin` for example. Nobody has to install the CLI or run a login
command: the first time a tool needs a credential, the browser opens, and the person signs in and allows that computer.

```bash
meritorder-signin token --gateway https://llm.example.com   # what tools run: prints a token, and nothing else
meritorder-signin login | status | logout                   # the same, by hand
```

- **Several sessions at once** share one sign-in; only one of them renews it, and the others' tokens keep working.
- **Someone disabled** is cut off at once on the gateway that handles it, and within a minute on the others. Enabling
  them again doesn't bring the old sign-in back.
- **A company certificate authority** the system's Python doesn't know: `MERITORDER_CA_FILE=/path/to/ca.pem`.
- **Windows** needs Python on the laptop, and the helper hasn't been tried there yet.

**Claude Code for everyone.** Once you're signed in, this prints a `managed-settings.json` for your device management to push. Managed settings
win over a person's own:

```bash
meritorder setup claude-code --managed --gateway https://llm.example.com \
  --helper "/usr/local/bin/meritorder-signin token --gateway https://llm.example.com"
```

| System | Where it goes |
|---|---|
| macOS | `/Library/Application Support/ClaudeCode/managed-settings.json` |
| Linux and WSL | `/etc/claude-code/managed-settings.json` |
| Windows | `C:\Program Files\ClaudeCode\managed-settings.json` |

If you also use Claude's server-managed settings, put these there instead: they can take precedence over the file. Leave
out `forceLoginMethod` and `forceLoginOrgUUID`, which ask for a claude.ai sign-in.

## Claude Code

```bash
meritorder setup claude-code
```

Claude Code isn't tied to Anthropic: any gateway that speaks Anthropic's API can stand in through
`ANTHROPIC_BASE_URL`. Setup merges these into `$CLAUDE_CONFIG_DIR/settings.json`, or `~/.claude/settings.json`, and keeps
the old file as `settings.json.bak`:

| Setting | Value | Why |
|---|---|---|
| `env.ANTHROPIC_BASE_URL` | the gateway | Every request goes to Merit Order |
| `apiKeyHelper` | `meritorder-signin token`, or `cat ~/.config/meritorder/api_key` with a key | Your credential, read at request time |
| `model` | `auto` | New sessions let Merit Order choose |
| `env.CLAUDE_CODE_MAX_CONTEXT_TOKENS` | the gateway's window for that model | Otherwise Claude Code assumes 200,000 for `auto` and compacts early |
| `env.ANTHROPIC_CUSTOM_MODEL_OPTION`, `…_NAME` | `auto`, "auto (Merit Order)" | Adds `auto` to the `/model` picker |
| `env.CLAUDE_CODE_GATEWAY_HINT_HEADERS` | `1` | Claude Code labels side requests and compaction, which get lower levels |

`--model <name>` starts sessions on another model `/v1/models` lists for you; `--model none` keeps Claude Code's own
choice. For a Claude model name (`claude-…`), setup leaves out the window and picker settings, and removes earlier
ones: Claude Code already knows those models.

**Keep it in a separate profile.** Setup changes every session that uses that settings folder. To keep Merit Order
apart, for example from work on another account:

```bash
meritorder setup claude-code --config-dir ~/.claude-meritorder
CLAUDE_CONFIG_DIR=~/.claude-meritorder claude
```

**By hand**, without the CLI: set `ANTHROPIC_BASE_URL=<gateway>`, `CLAUDE_CODE_GATEWAY_HINT_HEADERS=1`, a key, and
`CLAUDE_CODE_MAX_CONTEXT_TOKENS` for a model name Claude Code doesn't know.

What to expect:

- **Billing.** With a Merit Order key, Claude Code doesn't use your claude.ai login: subscription limits don't apply,
  and each token is paid on the provider accounts behind the gateway.
- **Non-Claude models.** `auto` can send turns to GPT, Gemini or open models, translated. It works, but Anthropic
  doesn't support Claude Code on non-Claude models, so expect rough edges.
- **Cost display.** Claude Code guesses prices for a name it doesn't know (a request it showed as $0.038 cost
  $0.0096). The gateway's numbers (My usage, `meritorder usage`) are the real ones.
- **Reply length.** For an unknown model name Claude Code asks for up to 32,000 output tokens a reply.
  `CLAUDE_CODE_MAX_OUTPUT_TOKENS` raises it (128,000 at most); Merit Order lowers it to the chosen model's maximum.
- **Effort.** Claude Code sends its own reasoning effort (`/effort`), and a client's setting always wins.
- **Side requests.** Titles and summaries are capped at level 1 and compaction summaries at level 3. Subagents get
  their own routing within the session.
- **A startup line** `[claude-code:unrecognized_model] {"model":"auto"}` is informational.

## Codex CLI

```bash
meritorder setup codex
```

Setup adds a `meritorder` provider to `~/.codex/config.toml` (or `$CODEX_HOME`, or `--config-dir`) and keeps the old
file as `config.toml.bak`. Codex then speaks the Responses API over WebSocket: it sends each turn's new items only, and
the gateway rebuilds the rest from the connection. The lines it writes with a saved key (after a browser sign-in, `command` is
`meritorder-signin`):

```toml
model_provider = "meritorder"
model = "auto"
model_context_window = 1048576   # the gateway's window for that model

[model_providers.meritorder]
name = "Merit Order"
base_url = "https://llm.example.com/v1"
wire_api = "responses"
supports_websockets = true

[model_providers.meritorder.auth]
command = "cat"
args = ["/home/you/.config/meritorder/api_key"]
```

Everything else in the file is kept. A file laid out in a way setup can't edit safely is left alone; run
`meritorder setup codex --config-dir <an empty folder>` and copy the lines. With `--config-dir`, start Codex with
`CODEX_HOME=<folder> codex`.

Codex's own tools work on every backend: `apply_patch`, namespaced tools, tool search and local shell, plus web search
on Claude. A real Codex session hasn't been run through the gateway yet ([status](../reference/status.md)).

## pi

```bash
meritorder setup pi
```

Setup adds a "Merit Order" provider to `~/.pi/agent/models.json` (the old file kept as `models.json.bak`), listing
`auto` and every chat model you may use, each with its context window. pi sends its session id as `x-session-id`, so
sessions stay on the backend that holds their cache, and adds cache markers that survive translation. In pi, open
`/model` and pick "auto (Merit Order)".

## Shorter command output with rtk

[rtk](https://github.com/rtk-ai/rtk) is a separate, open source tool for your own machine. A hook in the agent runs
`cargo test` as `rtk cargo test`, and rtk prints a short summary in place of the full output: failures with their
assertion, passing tests as a count. Merit Order doesn't include it, and works with or without it.

| | rtk | [Merit Order's compression](caching-and-sessions.md#compressing-tool-results) |
|---|---|---|
| Runs | On your machine, before the agent reads the output | In the gateway, on each request |
| Covers | Shell commands it has a filter for | Large tool results from any tool, except file reads |
| The full output | Kept on your machine for a while, for failed runs and cut results, which end with a line such as `[full output: rtk recall 3f9a1c]` | Not kept: Merit Order stores no content |
| Turned on by | Each person, per agent | An admin, per team |

**Install** the Apache-2.0 edition, then set up your agent and restart it:

```bash
brew install rtk-ai/tap/rtk-oss
rtk init -g --agent claude         # Claude Code
rtk init --global --codex          # Codex CLI
rtk init --agent pi --global       # pi
rtk gain                           # later: what it has cut so far
```

Each `rtk init` changes that agent's own settings; add `--dry-run` to see how first. Other systems and agents:
[rtk's guide](https://github.com/rtk-ai/rtk/blob/develop/docs/guide/getting-started/supported-agents.md).

**Licenses.** The usual `rtk` download also holds a compression engine under the Business Source License (BUSL-1.1), and the
separate `rtk-proxy` is under it too. That license allows production use, but not offering them to others as a paid or
hosted product. `rtk-oss` has the same hooks and command filters without the engine
([editions](https://github.com/rtk-ai/rtk/blob/develop/docs/guide/resources/editions.md)). You don't need `rtk-proxy`
here: it changes API traffic, which is the gateway's job.

**Using both:**

- **Savings.** rtk shortens the output before Merit Order sees it, so our reports can't count what it saved. `rtk gain`
  shows it, as an estimate (bytes ÷ 4) of command output, not of your bill.
- **Test and build results** still count: Merit Order reads rtk's summaries for its
  [coding outcomes](routing.md#coding-outcomes).
- **Quality isn't proven.** rtk's published figures measure how much shorter the output gets, not whether agents finish
  their tasks as well. A cut result can cost an extra turn to recall. Compare the cost of whole tasks, not output size.

## SDKs and other clients

Any OpenAI-compatible client needs only the base URL `<gateway>/v1` and a key. The Anthropic SDK takes the gateway
itself; it sends the key as `x-api-key`, which the gateway accepts like `Authorization: Bearer`.

```python
from openai import OpenAI

client = OpenAI(base_url="https://llm.example.com/v1", api_key="<your key>")
reply = client.chat.completions.create(model="auto", messages=[{"role": "user", "content": "Summarize this thread"}])
```

```python
from anthropic import Anthropic

client = Anthropic(base_url="https://llm.example.com", api_key="<your key>")
reply = client.messages.create(model="auto", max_tokens=1024, messages=[{"role": "user", "content": "Summarize this thread"}])
```

**Model names.** `auto` lets Merit Order choose. A model's name or alias gets that model: `claude-sonnet-5-6`,
`anthropic/claude-sonnet-5.6` and `sonnet` all mean Claude Sonnet. Anything else is an error saying the model isn't
configured. `GET /v1/models` lists `auto` and every model you may use, with its context window.

Other endpoints (embeddings, batches, speech, images, rerank, OCR) are in
[Request flow](../reference/request-flow.md).

## Request headers

All optional. Most people never set one.

| Header | Effect |
|---|---|
| `X-Session-Id` | Groups requests into a session. pi sends it; Claude Code's and Codex's own session ids are used; otherwise inferred |
| `X-Route-Floor: coding:4` | Sets the `auto` level exactly ([Routing](routing.md)) |
| `X-Route-Hint: cheap` or `smart` | Moves the `auto` level one down or up |
| `X-MeritOrder-Priority: cost`, `balanced` or `speed` | How much more a faster route may cost: 2%, 20% or 100% |
| `X-MeritOrder-Tags: project=foo` | Cost-allocation tags for reports |
| `X-MeritOrder-Cache: on` or `off` | Use or bypass the response cache |
| `X-MeritOrder-Allowed-Providers: anthropic, bedrock` | Only these providers may receive the request ([Security](security.md)) |
| `X-MeritOrder-Zero-Retention: required` | Only providers stated as keeping nothing |
| `X-MeritOrder-HIPAA: required` | Only backends a BAA covers ([Speech and HIPAA](speech-and-hipaa.md)) |
| `X-MeritOrder-Backend: <name>` | Admins only: pin a backend, for testing |

A request's data-policy headers can tighten a team's policy, never loosen it.

**Reply headers** say what happened: `x-meritorder-model`, `x-meritorder-backend`, `x-meritorder-session`,
`x-meritorder-request-id` and `x-meritorder-floor` (the level). Replies that aren't streamed also carry
`x-meritorder-cost-usd`, `x-meritorder-baseline-usd` and `x-meritorder-savings-usd`. The full list is in
[Request flow](../reference/request-flow.md).

## Related

- [Quickstart](../quickstart.md): a gateway on your laptop in 5 minutes.
- [Concepts](../concepts.md): what `auto` does with your request.
- [Access and budgets](access-and-budgets.md): sign-in, teams, roles and spending limits.
- [Caching and sessions](caching-and-sessions.md): sessions, prompt caches and Codex's WebSocket transport.
