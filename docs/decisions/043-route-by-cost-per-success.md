# 043. Route by expected cost per success, opt-in, with chances read from the scores

**Status:** Amended by [058](058-quality-scores-on-a-fixed-bar.md), [062](062-route-by-expected-total-cost.md)\
**Related:** [030](030-measured-scores-on-published-scale.md)

## Context
The threshold treats a model at the level as good enough and one a tenth below as useless, so level-5 coding went only
to Claude Fable ($8/$40 per million tokens) though Gemini 4 Carbon solves 61% of FrontierSWE-hard tasks to Fable's 70%
for about a fifth of the price.

## Decision
`routing.model_choice: cost_per_success`, opt-in. A model's chance at each level is read back from its score on Epoch's
logistic ability scale. Expected cost = try + (1 − chance) × redo cost ÷ redo chance, the redo on the threshold's pick.
A model under `min_success_chance` (0.6) is never picked. Models without a chance, `X-Route-Floor` and named-model
substitution use the threshold. Measured scores (`quality.source: config`) get chances from
`quality.measured_best_rate`.

**Rejected:**
- Cost ÷ chance, retrying the same model: a nearly free model at 10% would always win.
- Redoing failures on the best model: hardly any model below the level could win.
- Published chances instead of scores: would ignore overrides and mis-rate trivial work.
- Our own per-level pass rates: too few tasks ([30](030-measured-scores-on-published-scale.md)).
- A dollar price on a person's time: no defensible number then ([62](062-route-by-expected-total-cost.md) later adds
  one).

## Consequences
**History:** since [58](058-quality-scores-on-a-fixed-bar.md) a 5 stands for `quality.anchor`, a fixed chance.
[62](062-route-by-expected-total-cost.md) builds `expected_cost` on top and makes it the default; cost per success stays
an option.
