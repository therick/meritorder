# Evals: measuring model quality

`auto` sends each request to the cheapest model good enough for it. "Good enough" comes from each model's **quality
scores**, 1–5 per task type (coding, general), compared with the floor the classifier gives the request. By default
the scores come from published benchmarks. Your own eval runs check them against your work, and can override them.

```mermaid
flowchart LR
  epoch["Epoch AI data<br/>(default, no key)"] --> src{"quality.source"}
  aa["Artificial Analysis<br/>(needs a key)"] --> src
  cfg["quality in the config"] --> src
  src --> scale["quality.scale"]
  scale --> score["score per task type<br/>1 to 5"]
  ovr["quality_override"] --> score
  score --> route["auto routing"]
  run["eval run"] -- "Apply as quality" --> cfg
  run -- "Apply as override" --> ovr
```

> [!WARNING]
> **Evals spend real money.** Every run shows its estimate first, asks you to confirm, and stops starting tasks at a
> spending cap. One model's run of the `codebase` suite is estimated at $10 to $587. See [Cost](#cost).

## Quality scores from published benchmarks

Published suites, run the same way for every model, separate the strongest models where a handful of tasks can't. The
worker refreshes them every `quality.refresh_hours` (24). The Models page shows each score's source and how it was
worked out. A source that can't be reached keeps the last scores and warns. A refresh that would take a score away from
a configured model keeps that model's last score and raises "Quality scores held"
([decision 102](../decisions/102-quality-refresh-never-drops-score.md)).

```yaml
quality:
  source: epoch          # epoch | artificial_analysis | config
  scale: absolute        # absolute | best | range
  anchor: {coding: 0.6994, general: 0.7685}   # absolute: the chance on the reference that scores 5
  reference: {coding: FrontierSWE, general: FrontierSWE}
  evidence: {coding: [FrontierSWE, FrontierCode]}
  fallback: {coding: [Terminal Bench, GSO-Bench, MirrorCode]}
```

| Source | What it is |
|---|---|
| `epoch` (default) | [Epoch AI's benchmarking data](https://epoch.ai/benchmarks), CC BY 4.0, no key. A model's score is its chance of solving a task as hard as the **reference** benchmark (FrontierSWE) |
| `artificial_analysis` | The [Artificial Analysis](https://artificialanalysis.ai) Intelligence Index for every task type (free key in `ARTIFICIAL_ANALYSIS_API_KEY`) |
| `config` | The `quality` written on each model, for example applied from your own runs |

**How Epoch scores work.** Epoch places every model on one ability scale (its Capabilities Index, fitted across about
40 benchmarks) and every benchmark on the same scale by difficulty. For coding, a model's own results on the
**evidence** benchmarks (FrontierSWE, FrontierCode) set its ability where they exist; a score from general ability alone
is marked * on the Models page. A model with neither falls back to older coding suites (Terminal Bench, GSO,
MirrorCode), which predict the evidence benchmarks less well than the index does (2.6 vs 2.2 points of error across 16
models).

**Scales.** `absolute` (default): a 5 is a fixed chance, the **anchor** (0.6994 for coding and 0.7685 for general, what
Claude Fable 5.2 solved on 12 November 2026); others score in proportion, so a new model changes nobody else's score
(decision 58). `best`: the best model scores 5, the rest in proportion. `range`: the weakest scores 1, the best 5.
Scores never go below 1. A harder reference spreads models further apart: against Remote Labor Index, Opus 5.5 would
score 2.8 and level-3 work would go only to Fable.

**Models without data.** A model the source doesn't cover isn't picked by `auto` for that task type (shown as "–"),
because an unmeasured guess would otherwise win on price. Naming it still works, and `quality_override: {coding: 4.5}`
puts it back, winning over every source. Models are matched to the data by `benchmark_name`, then route ids (without
provider prefixes), `hf_id`, then aliases that aren't patterns. Set `benchmark_name: "Claude Opus 5.5"` when none
match. Until a source has been fetched, the configured scores stand.

## Offline vs live

Evals measure models. Routing is measured separately, and neither way spends anything:

| | Offline: the routing simulator | Live: the outcome report |
|---|---|---|
| Answers | Which strategy costs least per finished task, on a known population | Whether each level is right for *your* work |
| Work | Simulated tasks calibrated to Epoch's FrontierSWE and SWE-bench Verified ([routing](routing.md#how-we-measure-routing)) | Your task starts, a few explored a level up or down |
| Success | Drawn from published ability vs task difficulty | Outcome signals: failing tests, corrections, resends |
| Cost | None | Only the explored starts' differences |
| Command | `uv run python scripts/routing_sim.py run` | Reports → Levels, `GET /v1/reports/levels/outcomes` |

The simulator's `replay` mode scores other level policies on explored task starts exported from the gateway
([replay](../routing-eval/how-we-measure.md#replay-of-real-task-starts)).

**The regression check.** CI runs `scripts/routing_sim.py check` on 1,000 standard tasks (seed 7) with prices frozen in
`tests/fixtures/routing_eval_prices.json`. It fails when the cost per finished task (model spend plus $15 per failed
attempt) is more than 5% above `tests/fixtures/routing_eval_baseline.json`, when the success rate drops more than 2
points, or when any task class of 20+ tasks spends more than 10% above the threshold strategy (decision 67). To accept
a change on purpose, run `uv run python scripts/routing_sim.py check --update`, commit the new baseline, and say in the
pull request why the numbers moved. To move the frozen prices, copy `config/prices.json` over the fixture in the same
commit.

## Running one

Only admins start, cancel and apply runs.

```bash
uv run meritorder eval --models claude-sonnet,claude-opus,claude-fable          # shows the estimate and cap, asks first
uv run meritorder eval --models ... --only 'c5-*,a5-*' --repeat 3               # level-5 code and agent tasks, 3 times each
uv run meritorder eval --models ... --apply                                      # also write the scores into the config
```

**From the console:** Models → **Evals** → *Run an eval…*. Pick models and suites, read the estimate, set the cap,
confirm, start. The worker runs queued runs one at a time against the gateway like any client. When it finishes,
*Apply scores…* shows what would change and writes a new config version (roll back from Config → History; needs
Postgres):

- **Write as quality** (default): each model's `quality`, used only with `quality.source: config`. Also writes
  `quality.measured_best_rate`, which lets [cost per success](../reference/how-it-decides.md#threshold-or-cost-per-success)
  turn measured scores into chances.
- **Write as override**: `quality_override`, which wins over every source within seconds. Remove it in Config → Models.

The CLI needs Docker for code tasks, an admin key (`--key`, `MERITORDER_API_KEY` or the saved login) and the gateway
(`--gateway`, `MERITORDER_URL`, else `http://localhost:8080`). CLI runs are recorded on the gateway and show on the
Evals page.

| Option | Default | What it does |
|---|---|---|
| `--models` | every chat model with a live route | Models to run |
| `--suite` | `starter,frontier` | Built-in suites (`starter`, `frontier`, `codebase`), directories or YAML files |
| `--only` | all tasks | Task id patterns, e.g. `c5-*,g4-*` |
| `--repeat` | 1 | Runs per task: less luck, proportional cost |
| `--concurrency` | 4 | Tasks at once |
| `--judges` | `claude-opus,gpt-sol,gemini-carbon` | Judge models; each answer gets the two from other families |
| `--sandbox` | `docker` | `none` skips tasks that run model-written code |
| `--max-cost` | 1.5 × the estimate | The spending cap in USD |
| `--yes` | off | Don't ask; the estimate, warning and cap still apply |
| `--apply` | off | Write the scores as each model's `quality` |
| `--out` | none | Save scores and results as JSON |
| `--show-failures` | 3 | Failed tasks listed per model |

```mermaid
stateDiagram-v2
  [*] --> queued: console
  [*] --> running: CLI
  queued --> running: worker claims it
  queued --> cancelled: cancel
  running --> cancelling: cancel
  cancelling --> cancelled: tasks under way finish
  running --> done: all tasks ran, or the cap was reached
  running --> failed: an error, or the worker stopped
```

Eval traffic goes through the gateway with its usual budgets and limits, tagged `eval=<suite>-<time>` (Reports →
Breakdown → **Tag**). It counts as spend but not as savings: its baseline is the model it ran. It bypasses the response
cache. Console runs use a temporary key for the person who started them, revoked at the end (12 hours at most).

## How each model is run

A comparison is fair only if nothing but the model differs:

- **No output limit.** No `max_tokens`, so each model writes up to its own maximum (128,000 for current Claude and GPT
  models). A reply that fills it fails as *cut off*. If the per-request cost limit stops one first, it's *not graded*.
- **The same effort.** The effort `auto` uses for the task's level (`routing.effort_by_floor`: low for 1–2, medium for
  3, high for 4–5), not each model's default. A task can set its own.
- **One route per model.** Each runs on its first live route (its own provider's API in the shipped config), not
  whichever reseller is cheapest that minute. Judges too.
- **Each model in its own API.** Agent tasks talk to Claude over Messages, as Claude Code does, so thinking carries
  between tool calls. Others use Chat Completions; Gemini's thought signatures go back with each turn.
- **Answers are kept**: the first 60,000 characters, the agent's tool calls, and each judge's verdict per rubric point.

## The suites

| Suite | What's in it |
|---|---|
| `starter` | 24 short tasks, levels 1–5: facts, arithmetic, one tool call, small code questions. Strong models max it out |
| `frontier` | 32 hard tasks, levels 3–5: 12 code tasks with 14–48 hidden tests each, 6 multi-step tool tasks, 14 general tasks (multi-hop questions over 6k–45k-word documents, logic grids, combinatorics, 3 judged pieces) |
| `codebase` | 26 real changes to Merit Order from its own history, levels 4–5. Graded like SWE-bench. Not run by default |

They live in `src/meritorder/evals/`. Models → Evals → **Tasks** shows every task: its prompt, tools, hidden checks,
reference answer and how each model did. Levels mean what the classifier means: 2 is simple coding or general work, 3
ordinary coding or analysis, 4 hard coding, 5 the hardest (system design, proofs, codebase-wide refactors). Tools and
context length don't change the level (decision 61).

### The codebase suite

`frontier`'s tasks are self-contained, so the strongest models solve nearly all of them. `codebase` asks what real work
asks: find where a change belongs in a large codebase, fit its conventions, break nothing.

Each task is one commit (22 to 1,100 lines, median about 200; 18 at level 5). The model gets the repository as it was
before (6,000–17,000 lines of Python, 50–630 tests) and an issue describing the behaviour wanted and the names the tests
call, never how. It works through `list_files`, `read_file`, `search`, `edit_file`, `write_file`, `delete_file`,
`apply_patch`, `shell` (read-only copy) and `run_tests`. Then `tests/` is replaced by the commit's tests, graded by:

- **fail_to_pass**: tests the commit added or changed, which fail before and pass after.
- **pass_to_pass**: every other test that passed before and after (50–630). Breaking any fails the task.

Flaky tests are left out. Nine of 35 candidate commits were dropped (too small, several features squashed together,
mostly UI, or tests that pin internal structure). Each issue is checked against its tests by GPT-6.1 Sol, a reviewer
from a different family than the one that drafted them; still, read a lead by the drafting family with that in mind.

The tasks predate the public repository (0.0.1), so snapshots live in `src/meritorder/evals/envs/fixtures/codebase/`.
To add one, put its commit in `suites/codebase/<id>/task.yaml`, run `uv run python scripts/build_codebase_suite.py <id>`
(needs a clone with that history), write the issue, and run `scripts/review_codebase_tasks.py <id>`.

Its sandbox: the repository's pinned packages on `python:3.12-slim` (built once, about a minute), 1 GB, 1 CPU, 256
processes, 10 minutes per test run, 60 seconds per `shell` command, no network. At most two run at once
(`MERITORDER_EVAL_SANDBOXES`).

## Four kinds of task

| Kind | The model gets | Graded by |
|---|---|---|
| `answer` | One prompt | Mechanical checks: an exact `Final answer: …`, a number, JSON fields, a tool call, writing constraints |
| `code` | A precise spec for a Python module | Hidden unit tests in a sandbox; all must pass |
| `agent` | A goal and tools | A scripted environment, then a check of the end state |
| `judged` | Open-ended work | Two judges from other families, against a rubric and a reference answer; both must agree every point is met |

**The judges.** Claude Opus 5.5, GPT-6.1 Sol and Gemini 4 Carbon. Each answer is graded by the two whose family isn't
its model's, blind, at high effort, against checkable statements ("states the outage lasted 47 minutes"). The learned
router's judged labels use the same panel ([routing](routing.md#judged-labels)).

**The sandbox.** Model-written code runs in a throwaway `python:3.12-slim` container: no network, read-only apart from a
small `/tmp`, unprivileged, no capabilities, 512 MB, 1 CPU, 64 processes, 30 s per task (`timeout`) and 10 s CPU per
test (`per_test_timeout`). Forbidden imports are checked in the syntax tree. Without Docker these tasks are skipped. The
Compose worker has no Docker access, so console runs there skip code tasks: run them with `meritorder eval` on a
machine with Docker, and the results land on the same page.

## From results to scores

Measured scores use the same 1–5 scale, relative to the best measured model (like `quality.scale: best`):

- **Score** = 5 × the model's pass rate on **hard tasks** (levels 4 and 5) ÷ the best model's, one decimal, at least 1.
  Easy tasks don't count: every model passes them.
- **Range**: the 90% confidence range. 13 of 15 gives about 3.3–4.8; `--repeat` narrows it.
- **Too few**: under **10 graded hard tasks** for the task type. `frontier` has 10 coding and 13 general; `starter` 5 of
  each, so it needs `--repeat 2`.
- **Warning**: the score routing uses is outside the measured range. Whether to override is up to you.

Each model's latest result counts task by task (the newest run that graded each task), so re-running skipped tasks fills
them in. Scores are recomputed every time they're shown. Applied scores also reach the learned router; eval traffic
itself is never recorded for it.

**Skipped, not failed:** no sandbox or judges, a judge without a verdict, 429 or 5xx after retries, a lost connection,
402, 401 or 403 from the provider, 404, or a reply the cost limit stopped. Re-run them with `--only`. Rate limits are
waited out (up to 10 minutes); a budget 429 (`x-meritorder-limit: budget`) skips at once; 500, 502 and 504 are tried
three times. A wrong answer is never retried. If the gateway rejects the run's key, the run stops and keeps what it
graded.

Beside each score: **median time** (and p90), **turns / tools** per task, **output** tokens, **per solve** (cost ÷
tasks passed) and **cut off** replies.

The built-in suites can't yet separate the strongest models on coding: on 11 November 2026, Opus 5.5 and Sonnet 5.5
passed 15 of 15 hard coding tasks, Haiku 5.5 14 and Fable 5.2 13, all within each other's ranges. That's why routing
uses published benchmarks by default. Your evals are best at catching a model that does much worse on your work.
Measured scores on real models are not yet a verified result ([status](../reference/status.md)).

## Writing your own tasks

The best suite is your own work. A suite is a directory of task directories, or a YAML file of `answer` tasks.

```yaml
# my-suite/c4-invoice-rounding/task.yaml
id: c4-invoice-rounding
task: coding          # or general
level: 4
kind: code            # answer | code | agent | judged
prompt_file: prompt.md
code: {tests: tests.py, timeout: 30, per_test_timeout: 10}   # hidden tests: top-level test_* functions; forbid: [re] bans imports
reference: reference.py                                       # a correct solution, never sent to models
```

| Kind | Fields |
|---|---|
| `answer` | `prompt`, `checks` (see `grade` in `src/meritorder/evals/runner.py`); end with `Final answer: …` and check it with `final`, `final_number` or `final_one_of` |
| `agent` | `env: module:Class`, `env_args`, `max_turns` (30); environments subclass `meritorder.evals.envs.Env` |
| `judged` | `rubric` (concrete statements), `reference_answer` |
| Any | `effort`, `max_tokens` (built-in tasks set none); `generate: module:function` only for Merit Order's own generators |

Run it with `meritorder eval --suite ./my-suite` or `--suite starter,frontier,./my-suite` (task ids must be unique). The
gateway's API takes built-in suites by name only and never reads a path. Check tasks offline first: `tests/evals/`
shows how (references pass, deliberately wrong solutions fail).

> [!TIP]
> **Public tasks leak** into training data, this repository's suites included. Keep a private suite for the decisions
> that matter, and refresh it.

## Cost

**Nothing starts without saying how much.** The console and `meritorder eval` show the estimate by model, a warning that
real runs have cost up to three times as much, and what's left of the organization's monthly budget.

- **Confirmation.** In the console, runs of $1 or more need an explicit "I understand". The CLI asks `[y/N]`, and at
  $10 or more wants `yes` typed out. `--yes` skips the question, not the warning or the cap.
- **A cap on every run.** No new task starts once the run has spent it (default 1.5 × the estimate, rounded up to a
  dollar; `--max-cost` or "Spending cap"). The API refuses a run without `max_cost_usd`.
  `POST /v1/admin/evals/estimate` returns the estimate without starting anything.
- **Budgets apply.** Organization and personal budgets and the per-request cap count eval traffic like any other.

The estimate counts each task's prompt and a typical reply per model, plus judging, and follows agent tasks turn by turn
with the context growing, priced at each turn's context size (Claude Haiku 5.5 costs five times as much above 100,000
tokens). Reasoning models often write far more, so treat it as a guide. At $40 per million output tokens, Fable's full
128,000 is $5.12.

The `codebase` suite is by far the dearest: a big task runs 60–90 turns and reaches 300,000 tokens of context. One
model's run of the suite is estimated at about $10 (DeepSeek V4.1 Flash), $19 (Haiku), $84 (Sonnet), $96 (GPT-6.1
Sol), $168 (Opus), $303 (Fable) and $587 (GPT-6 Astra).
