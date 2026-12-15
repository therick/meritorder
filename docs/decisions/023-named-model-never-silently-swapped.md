# 023. A named model is never silently swapped; substitution is opt-in and never to a weaker model

**Status:** Accepted\
**Related:** [067](067-failure-cost-scaled-by-stakes.md)

## Context
Harnesses and apps that name a model depend on its behavior, especially with tools.

## Decision
When a named model has nowhere to run, the default is a 503 explaining why per route and suggesting `auto`. With
`substitute_unavailable`, the request goes to a model at least as good for the task (never weaker) and the response
names the replacement. `auto` sessions move, mid-task included, when their model's routes are stopped, saturated or over
capacity.

## Consequences
A substituted request is routed at the original's score rounded up to a whole level
([67](067-failure-cost-scaled-by-stakes.md)).
