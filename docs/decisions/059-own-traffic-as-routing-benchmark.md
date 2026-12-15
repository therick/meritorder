# 059. Your own traffic as the routing benchmark: exploration opt-in per team, coding outcomes from tool results, a two-sided report

**Status:** Accepted

## Context
Whether a level is right for an organization's work, and whether a newly cheap model does as well, only its own traffic
can say. The learned router can't tell a whole level is wrong, and outcomes by level are confounded without
randomization.

## Decision
- **Coding outcomes** (`outcomes.py`) from the agent's next request: edits, test and build runs and their verdicts, fix
  loops, turns to the end, corrections. Only counts, flags and rule names are kept. Label weights: corrected 0.7, tests
  failing at the end 0.5, build broken 0.4, fix loop 0.3; tests passing cancel the last two. About 20 µs a turn.
- **Exploration**, off by default per team (`teams.<name>.exploration`): 4% of eligible task starts, half a level down
  and half up, only where no cache is warm. Never for a named model, `X-Route-Floor`, capped side requests, batches,
  evals, outside the team's models, past 90% of a budget, or into a per-request refusal. Explored requests are tagged
  `explore` and `explore_from`.
- **Canaries:** the worker (every 15 minutes) notices a model newly cheapest or newly qualifying at a level; exploring
  teams give it 20% of the level's task starts until it has 30 (or 14 days).
- **The report** (Reports → Levels, `GET /v1/reports/levels/outcomes`): success by arm, inverse-propensity weighted
  (Hájek). A recommendation needs 200 task starts a side and a difference clear at 90%. An admin applies it to
  `routing.level_map`, or the worker does with `routing.benchmark.auto_apply`.

**Rejected:**
- Exploration on by default: knowingly sends work to weaker and dearer models.
- Exploring mid-task or with a warm cache: the rebuild costs more than the information.
- Bandits: adaptive propensities are harder to read and audit.
- An LLM to read tool output: a regex per runner costs microseconds.

## Consequences
Revisit if applied recommendations make outcomes worse, 4% doesn't reach 200 starts per arm in a quarter, or coding
signals prove mostly noise for one client.
