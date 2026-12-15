# 062. Route by expected total cost to finish the task, a person's time included, by default; escalation inside a task opt-in

**Status:** Amended by [067](067-failure-cost-scaled-by-stakes.md)\
**Related:** [043](043-route-by-cost-per-success.md), [058](058-quality-scores-on-a-fixed-bar.md),
[059](059-own-traffic-as-routing-benchmark.md)

## Context
A cheap answer that must be redone saves nothing. Cost per success ([43](043-route-by-cost-per-success.md)) counts a
failure's tokens but not the person who notices it, and agent work fails in ways the gateway can see mid-task
([59](059-own-traffic-as-routing-benchmark.md)), yet a task kept its model to the end.

## Decision
- `routing.model_choice: expected_cost`, the default: an `auto` task goes to the lowest `E(m) = try(m) + (1 − P(m)) × (H
  + next attempt)`. H is `human_cost_usd`, per team, $1 by default, shown in Config → Routing and Controls. Escalations
  allowed per task: `routing.cascade.max_escalations` (0 by default, up to 2).
- `P(m)` (`success.py`): the benchmark prior ([58](058-quality-scores-on-a-fixed-bar.md)) at the task's difficulty,
  widened by the learned router's spread; opt-in (`routing.success.mode`), a fitted layer on the learned router's rows
  (calibration, per-model ability, team, repository and project offsets, triage features), used in `route` mode only if
  it beats the prior by two standard errors on paired Brier score.
- Repositories and projects are keyed 8-hex hashes, never paths.
- The cascade (`Router._escalate`, off by default) moves a task to a stronger model when tool results (failing tests,
  fix loops, corrections) make escalating cheaper by more than `switch_margin_usd`, at a human message or after
  `cascade.failures_now` (3) failures in a row. Never down, never for a named model, never past the team's models or 90%
  of a budget.
- Escalated requests are tagged `escalation` and `escalated_from`; `route_features` records `predicted`, `context` and
  `triage_features`.

On the simulator (2,000 tasks, $15 per failed attempt, `docs/routing-eval/scorecard.md`): $0.51 per finished task
against the threshold's $1.01, 97.9% finished against 97.5%. The cascade cost more than it saved, so it's off.

**Rejected:**
- Keeping the threshold as default: the uncalibrated prior already beats it.
- The simulator's $15 as default H: buys too much model on the prior.
- Independent failures ([43](043-route-by-cost-per-success.md)'s assumption): a retry would look as good as the first
  try.
- A bandit for escalation: harder to audit.
- Escalating at any tool result: a mid-loop swap rewrites the cache.

## Consequences
Revisit if the fitted layer beats the prior in most organizations, escalations rarely help, or the cascade pays on real
traffic.

**History:** [67](067-failure-cost-scaled-by-stakes.md) scales the person's cost by what the request puts at stake, and
counts the tie band and move margin on money.
