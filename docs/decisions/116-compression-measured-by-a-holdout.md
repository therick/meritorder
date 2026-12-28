# 116. Whether compression helps is measured by holding sessions out at random

**Status:** Accepted\
**Related:** [016](016-rule-based-compression-first.md), [046](046-model-based-compression-llmlingua.md),
[059](059-own-traffic-as-routing-benchmark.md)

## Context
The ledger prices the tokens compression removed. It can't see an agent running the command again, taking more turns or
getting the work wrong because of what was cut. Comparing requests tagged `compression` with the rest says nothing
either: only requests with large results get that tag, and those are different work.

## Decision
- **`compression.holdout`** per team (0 to 0.5, default 0): that share of sessions goes uncompressed, by every method.
- **The draw is by session**, a hash of team, person and session id: the same on every turn and gateway, with nothing
  stored. Subagents share their session's. Only sessions the client names take part; an id guessed from the first prompt
  would put every call of one template in one session.
- **Every request of the session** is tagged with its arm (`compression_arm`) and the share at the time
  (`compression_holdout`), whether or not anything was compressed. Clients and keys can't set either.
- **The report** (Reports → Compression, `GET /v1/reports/compression`, `meritorder usage --compression`) compares whole
  sessions: cost, turns, tokens, and the success of their tasks from the outcome signals. Sessions are chosen by when
  they began, weighted by the inverse of their arm's chance, with the session as the unit and 99% intervals.
- **No verdict** below 100 sessions in each arm, or while the interval includes no difference. "Helps" needs lower cost
  and success at most 2 points lower at the interval's low end.

**Rejected:**
- Drawing by request or task: the history would change mid-session and lose the prompt cache.
- Storing the draw: a hash gives the same answer without a lookup.
- Plain averages: one runaway session decides them. Each session counts up to the 99th percentile, and the plain
  averages must point the same way.
- 95% intervals: a report people open every day would find differences that aren't there.

## Consequences
Held-out sessions save nothing while it runs. Small effects need thousands of sessions. In simulated traffic without a
difference, about 2% of 1,000 reports gave a cost verdict. Success needs the learned router recording. Revisit if
real session costs are more skewed than that, or if outcome signals prove mostly noise.
