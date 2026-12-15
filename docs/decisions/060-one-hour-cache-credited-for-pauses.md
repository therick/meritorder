# 060. The 1-hour cache credited with the pauses it bridges, from each team's observed pauses

**Status:** Accepted\
**Related:** [053](053-claude-one-hour-cache.md)

## Context
[53](053-claude-one-hour-cache.md) priced the hour's writes but not what the hour saves: a turn after a 5–60 minute
pause rewrites a 5-minute cache. A new Claude Haiku session looked about 5% cheaper on OpenRouter, so it went there
whatever the pauses.

## Decision
Every gateway counts its sessions' later turns per team and those 5–60 minutes after the previous (`pauses.py`), halves
counts every 7 days, and saves them each minute (setting `session_pauses`). A team's share is its own, shrunk towards
the organization's, shrunk towards a prior of 0.10, each by 100 turns. `Router.estimate` adds that share of a rebuild
(cached tokens × (write − read)) to later turns on routes whose cache lasts under an hour; not to hour routes, GPUs or
batches.

**Rejected:**
- A fixed share in config: pauses differ by team and drift.
- A full pause distribution: only the 5–60 minute band matters.
- Per-session shares: too few turns, and the decision is at the start.

## Consequences
At the prior, a new Haiku session at 30,000 tokens starts on the direct backends ($0.0060 vs $0.0064); a team that
rarely pauses goes back to OpenRouter. Revisit if measured shares are far from the prior, or providers change cache
lifetimes.
