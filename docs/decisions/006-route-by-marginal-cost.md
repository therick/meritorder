# 006. Route by marginal cost, including cache rebuild cost

**Status:** Accepted

## Context
A running GPU's spare capacity is already paid for; moving a session re-pays for its whole context.

## Decision
Route by marginal cost: spare GPU capacity is nearly free, even for a better model than the task needs, and the router
counts the cache rebuild before moving a session.

## Consequences
Details in [Routing](../guides/routing.md).
