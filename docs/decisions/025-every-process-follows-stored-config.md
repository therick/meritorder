# 025. Every process follows the stored configuration

**Status:** Accepted

## Context
Budgets and safeguards edited in the console must reach everything that enforces them.

## Decision
Gateways, the worker (alerts) and the capacity controller (GPU budget, fleet caps) all load the newest stored version
and reload when it changes; the YAML file applies only until the first version is saved. A version that fails to load is
skipped and the last good one stays in effect.
