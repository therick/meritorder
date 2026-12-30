# How we measure routing

Text for the website, then [the method in detail](#the-method-in-detail): every assumption and its source. The latest
numbers are in [scorecard.md](scorecard.md); how routing works is in [routing](../guides/routing.md).

## Two ways to get routing wrong

A router can send work to a model that's too weak: the answer is wrong, and a person spends time finding out and asking
again. Or it can send work to a model that's stronger than it needs: the answer is right, and the bill is higher than it
had to be. Saving money and getting good answers pull against each other, so we measure both, together.

## Measuring before real traffic

Merit Order includes a routing simulator. It runs thousands of simulated tasks through the gateway's own routing code,
the same functions that route real requests, and prices every turn the way the providers bill it, prompt caching
included. No model is called and nothing is spent.

The tasks look like real work: coding-agent sessions from renaming a function to redesigning a service, with the tools,
turns, context growth and pauses that sessions have, and chat questions, writing and analysis. Some are worded
misleadingly, as people do ("quick fix" for something hard). Each task has a known difficulty, and each model's chance
of finishing it comes from public benchmark results: Epoch AI's ability scale, FrontierSWE and SWE-bench Verified. The
simulated difficulty is checked against those benchmarks: hard tasks are solved as often as each model solves
FrontierSWE.

For every way of routing (always one model, Merit Order's routing, and an oracle that knows which cheapest model would
have succeeded), we report:

- how many tasks get finished, and what each finished task costs;
- the time lost to failed attempts, and the total counting failed attempts. A failed attempt costs someone time: noticing
  it, asking again, waiting, cleaning up; here that time has a price per failed attempt, an assumption you can change;
- how often the choice was more model than needed, or less;
- how much it saves against always using one strong model.

## Measuring on real traffic

Simulated tasks can't tell you whether a level is right for your team's work. Merit Order can also explore: a small,
random share of task starts goes one level down or up, and the outcomes (tests passing or failing, corrections, retries)
say whether the level was right. The simulator can read that data back and score other routing policies on it,
weighting each task by how likely it was to be explored, again without spending anything.

## Guarding against regressions

Every change to Merit Order runs the simulator on a standard set of tasks. If the default routing gets more expensive
per finished task in total, counting failed attempts, or finishes fewer tasks, the change doesn't merge until someone decides,
on purpose, that the trade is worth it.

## What it can't tell

The simulator is as good as its assumptions. It trusts public benchmarks for how able each model is, so it can't catch a
model that does worse on your work than its scores say; it gives every model the same number of turns and the same
reply length; and it doesn't model rate limits or outages. Those are what the live measurement is for.

## The method in detail

The simulator is `src/meritorder/routing_eval.py`, run with `scripts/routing_sim.py`. Each turn is built as a real
request (Anthropic-format messages with the client's tools and headers) and given to `Router.decide`; the session is
kept as `Gateway.update_session` keeps it; pauses are counted by `pauses.py`; tool results are read by `outcomes.py`;
every turn is priced by `pricing.cost`. The backends are the shipped direct APIs (Anthropic, OpenAI, Gemini, xAI) and
OpenRouter, as objects that can't send anything. Only the outcome is simulated.

### The population

| Class | Difficulty (mean, spread) | Turns | Prompt at the start | Added per turn | Calibrated to |
|---|---|---|---|---|---|
| `coding-easy`: tests, renames, docs | 124, 8 | 4–14 | 16k–24k | 400–2,500 | SWE-bench Verified |
| `coding-medium`: features, bugs | 136, 9 | 12–40 | 18k–30k | 600–3,000 | SWE-bench Verified |
| `coding-hard`: multi-file, concurrency, migrations | 165.5, 8.45 | 30–90 | 20k–40k | 800–3,500 | FrontierSWE |
| `coding-very-hard`: architecture | 173, 8 | 60–160 | 24k–45k | 900–4,000 | harder than FrontierSWE |
| `chat-short`: a question on its own | 100, 10 | 1 | 40–250 | | everyone solves it |
| `chat`: writing, explaining | 120, 10 | 1–4 | 600–4,000 | 100–800 | MMLU-like |
| `analysis`: compare, plan, recommend | 154.8, 14.3 | 1–4 | 2k–20k | 200–1,500 | GDPval |

- Coding tasks come from Claude Code (16 tools, 75%; Messages API, `max_tokens` 32,000), a lighter agent with Codex
  CLI's 4 tools (15%; Responses API) or a chat client with the code pasted in (10%; Chat Completions).
- Some prompts are worded so the rules read them wrong: 30% of hard tasks are sold as small, 15% of easy ones name a
  hard topic, a quarter of analyses lack analysis words. 8% are ambiguous: the first attempt fails on any model.
- **The standard mix** is 70% coding, 30% chat. Coding follows SWE-bench Verified's annotated time to fix (OpenAI,
  August 2024: 196, 259, 42 and 3 of 500 tasks). Chat follows Chatterji et al., *How People Use ChatGPT* (NBER 34255,
  2025): 30% short questions, 50% writing, 20% analysis. `--mix` takes `easier`, `harder`, `coding-only`, `chat-only`
  or JSON shares.

### Success, and the evidence for it

```text
chance = sigmoid(0.25 × (a − d) + noise)
```

`a` is the model's ability for the task type (coding: FrontierSWE and FrontierCode; general: the Epoch Capabilities
Index); noise has a standard deviation of 0.5 in log-odds. The draw is shared: every model and strategy gets the same
luck on the same attempt.

- **Calibration.** The hard class reproduces Epoch's FrontierSWE fit (difficulty 165.48, slope 0.1507,
  `edi_scores.csv`) within 3 points for every model. The standard coding mix is within 7 points of a fit to Epoch's
  SWE-bench Verified runs (difficulty 130.9, slope 0.050). `check_calibration` checks both.
- **A failure** runs half again as long, with failing tests and fix loops, or (40% of the time) passes tests and is
  found wrong later. The person corrects in varied wording, tries up to three times, then gives up.
- **Pauses**: 10% of later turns after a 5–60 minute pause, 2% after more than an hour.
- **Caching** as providers bill it: Claude's 5-minute and 1-hour writes, a cache per model and backend, and a
  compaction at 160,000 tokens to a 30,000-token summary.

### Strategies and the scorecard

| Strategy | How it chooses |
|---|---|
| `always-opus`, `always-sonnet`, `always-cheapest` | Names one model on every request |
| `auto-threshold`, `auto-cost-per-success` | `auto` with each `model_choice` value; a new value on main becomes a strategy |
| `auto-threshold-escalate` | An example in-task cascade that exercises the escalation accounting |
| `auto-expected-cost-cascade` | Expected total cost with the router's own cascade (one escalation) |
| `oracle` | For each task, the model with the lowest total in hindsight: the lower bound |

A strategy not on main plugs in as a `routing_eval.Strategy` subclass (`--plugin module:attribute` or the
`meritorder.routing_strategies` entry point): `configure`, `route`, and optionally `escalate`.

The scorecard gives, per strategy and class: success within three attempts, model spend per finished task, time lost
to failed attempts (`--human-cost`, $15 by default), the total counting failed attempts, escalations, first attempts
too high or too low, savings against always-Sonnet and always-Opus, the router's estimate against what an attempt cost,
and 90% intervals from a paired bootstrap. Sensitivity runs vary the mix, the pause share (0, 10%, 30%), a 3-point
quality error, and the price per failed attempt ($0, $5, $15, $50).

### Replay of real task starts

`routing_sim.py replay` scores level policies (`served`, `one-down`, `one-up`, or a level map as JSON) on task starts a
team explored, read as JSON lines, CSV or Parquet with the `route_features` columns and a cost (or the ledger export).
Each matching row counts with weight 1 ÷ its arm's chance. `routing_sim.py export` writes such rows from a simulated
exploring run, and a test checks replay's one-level-down estimate against the simulator running it for real.

### What else it can't tell

The published scorecard predates [decision 120](../decisions/120-an-hours-marker-rewrites-the-cache.md): it let an hour's
marker read a 5-minute Claude cache, so it understates what Claude sessions on the direct backends cost.

Every model writes the same turns and reply lengths; cheap models look very good on SWE-bench-like work because their
published abilities are close to the strong ones'; there are no rate limits, outages, refusals, effort levels,
compression or response caching; people always notice a failure and never name a model.
