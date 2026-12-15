# 020. Quality scores are measured with graded tasks; judges only where nothing else works

**Status:** Superseded by [028](028-quality-from-published-benchmarks.md)\
**Related:** [030](030-measured-scores-on-published-scale.md)

## Context
Routing is only as good as its quality scores.

## Decision
Grade mechanically wherever possible (exact answers, hidden unit tests in a sandbox, the end state of a scripted tool
environment). The `frontier` suite adds hard work at levels 3–5. Open-ended work is graded by two judge models from
different families against rubric statements; both must agree. The eval suggests scores; an admin decides whether to
apply them.

## Consequences
Superseded by [28](028-quality-from-published-benchmarks.md) as the default source of scores. The suite still runs;
applying its suggestions writes models' `quality`, which routing uses only with `quality.source: config` (or until live
scores are first fetched).

**History:** [30](030-measured-scores-on-published-scale.md) moved measured scores to the published 1–5 scale with one
decimal, from hard tasks only; the 0–5 "ability" is gone.
