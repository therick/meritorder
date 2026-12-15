# 067. A failure costs what the request puts at stake; the tie band and the margin for moving are counted on money

**Status:** Accepted\
**Related:** [062](062-route-by-expected-total-cost.md)

## Context
[62](062-route-by-expected-total-cost.md) charged every failure the full H ($1). The prior's chances are FrontierSWE's,
read down to level 1, so it bought strong models for trivial work: "What's the capital of Portugal?" went to GPT-6.1
Terra at $0.015 a try instead of GLM-5.3 Flash at $0.00038. On the scorecard [62](062-route-by-expected-total-cost.md)
spent more than the threshold on five of seven task classes. The tie band and move margin were shares of the expected
total, person's cost included.

## Decision
- **Stakes** (`success.stakes`): a request risks `H × stakes`, `stakes = (1/3)^(5 − level) × min(1, prompt tokens /
  8,000)`, counted at level 5 after a correction. A third per level sits between SWE-bench's fourfold time growth and
  halving, and did best on the simulator.
- **Money in the bands** (`Candidate.spend`): the tie band is the priority's premium of the cheapest route's money;
  moving a session must save 10% of its current route's money plus $0.01.
- The reason states the stakes; `route_features.predicted` records `stakes` and `human_cost`.
- Fixes from the same audit: a human message carries a task on only if it's a correction or same-kind work at no higher
  level (`Router.carries_on`); a substituted model is routed at its score rounded up to a level; an escalation's charge
  is taken once.
- The CI check (`scripts/routing_sim.py check`) runs 1,000 tasks and fails when a class of 20+ tasks spends more than
  10% above the threshold (`CLASS_TOLERANCE`).

Scorecard (2,000 tasks, seed 1), model spend per finished task:

| Class (tasks) | Threshold | Decision 62 | Decision 67 (default) |
|---|---|---|---|
| Easy coding (559) | $0.053, 100% | $0.094, 100% | $0.027, 100% |
| Ordinary coding (740) | $0.30, 100% | $0.41, 100% | $0.22, 100% |
| Hard coding (128) | $13.29, 81.2% | $5.03, 79.7% | $4.90, 80.5% |
| Very hard coding (10) | $54.12, 60% | $17.77, 60% | $17.55, 60% |
| Short questions (159) | $0.000026, 100% | $0.0014, 100% | $0.000026, 100% |
| Chat (278) | $0.0027, 100% | $0.025, 100% | $0.0022, 100% |
| Analysis (126) | $0.043, 82.5% | $0.095, 89.7% | $0.033, 86.5% |
| All (2,000) | $1.01, 97.5% | $0.51, 97.9% | $0.40, 97.7% |

In total, counting failed attempts, it costs $3.08 per finished task: less than the threshold ($3.63) and always-Sonnet
($3.40), but $0.20 more than [62](062-route-by-expected-total-cost.md), almost all on analysis. The cascade still
doesn't pay for itself.

**Rejected:**
- The threshold wherever only the prior speaks: gives up level 5.
- A margin gate over the threshold's pick: stops level-5 gains too.
- Correcting the prior at low levels: cost per success and reports read it too.
- Per-level person's cost in config: factors nobody has measured.

## Consequences
Revisit if the fitted layer routes in most organizations, failed analyses cost more than the models they'd have needed,
or a measured time per failure replaces the third.
