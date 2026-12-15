# 101. No caller is more than a share of a learned-router training run

**Status:** Accepted\
**Related:** [062](062-route-by-expected-total-cost.md)

## Context
The learned router is one model for the organization, trained on what clients do. One user's 1,500 requests each
followed by a raised floor moved another team's same-worded request from level 3 to 5 at full confidence, and passed the
held-out check.

## Decision
A user's requests are at most `routing.learned.max_user_share` (5%) of a training run and a team's at most
`max_team_share` (50%), of requests and of failure-labelled requests, applied in the query before the `train_requests`
cut, in training and in the held-out fifth. A capped caller keeps requests spread evenly over the period. The cap is
never under twice an equal share. The success predictor's fitted layer ([62](062-route-by-expected-total-cost.md)) uses
the same rows.

**Rejected:**
- Down-weighting instead of dropping: a second notion of size everywhere.
- A cap on requests alone: the attack still moved the level to 4.
- A fixed share whatever the caller count: small organizations couldn't train.
- A model per team: most teams lack the volume.

## Consequences
Small organizations get little from the cap; shadow mode is their check.
