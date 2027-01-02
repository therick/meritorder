# The help page for your people

Every gateway has a page to send to the people who use it: `https://<your gateway>/help`. It fits on a few screens and has
your gateway's own address filled in:

- how to start with Claude Code, Codex, pi or another app, with commands to copy
- how to check that it works, and which model to use
- what is recorded about them, and who can see it
- what each message means ("monthly budget of…") and what to do
- who to ask

**It can be read without signing in,** because people need it before they can. It shows no names, models or budgets. Someone who
is signed in to the console in the same browser also sees their own limit, team and models there.

**As a PDF:** open the page and choose **Save as PDF**. It has every tool one after another, the date and the page's address, and
never the personal part. Send the link where you can: the page stays current, a PDF doesn't.

## Make it yours

On **Config → Help page**, or in the configuration:

```yaml
help:
  company: Acme                     # the title reads "AI tools at Acme"
  contact: ai-help@example.com      # or an https:// link, or words: "#ai-help on Slack"
  note: Company code only. Ask before using client data.
  laptops: managed                  # default: self
  tools: [claude-code]              # default: claude-code, codex, pi, other
```

| Setting | What it does |
|---|---|
| `laptops: managed` | For when IT has put the [sign-in helper and settings](connect-your-tools.md#the-sign-in-helper-for-company-laptops) on everyone's laptop: for Claude Code, the page only says to open it and sign in |
| `tools` | Only these are shown. Leave out what you don't support |
| `install` | The command that installs `meritorder`, if you have your own package. Default: with `uv`, from `console.source_url` |
| `enabled: false` | No page |

What the page says about stored text follows your settings. If a team uses a feature that keeps prompts or answers, it says so.

Set `MERITORDER_PUBLIC_URL`, so the page always shows the right address. With [separate hosts](deployment.md#separate-hosts),
it's in the `signIn` and `console` groups.

## A message to send

> **Subject:** Your AI tools have a new address
>
> From Monday, Claude Code goes through our own gateway. You sign in with your work account, and nothing else changes in how you
> use it. It takes about five minutes to set up: https://llm.example.com/help
>
> The same page says what is recorded and who to ask.
