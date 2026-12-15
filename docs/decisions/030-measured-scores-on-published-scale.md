# 030. Measured scores on the same scale as published ones, from hard tasks only

**Status:** Accepted\
**Related:** [028](028-quality-from-published-benchmarks.md)

## Context
After [28](028-quality-from-published-benchmarks.md) routing used one-decimal published scores, while the Evals page
still showed whole levels beside a 0–5 sum of pass rates. Models looked measured when they weren't: two Gemini models
rate-limited on 32 and 36 of 56 tasks showed 100% passed, and an account out of credit (HTTP 402) counted as 16 wrong
answers.

## Decision
Per task type, a measured score is 5 × (the model's pass rate on level-4 and level-5 tasks ÷ the best measured model's),
with a 90% range, worked out together for every model's latest result. It needs at least 10 graded hard tasks; fewer
shows "too few". Scores are recomputed from stored results each time they're shown, with today's rules (so old 402s are
skipped). Applying writes `quality` (used with `source: config`) or `quality_override` (wins everywhere), and the dialog
says which changes routing.

**Rejected:**
- Fitting an Epoch-style ability scale to a few dozen tasks: mostly noise.
- Counting easy tasks: every model passes them, squeezing scores towards 5.
- Scaling each run on its own: a run of weak models would make the best of them a 5.
