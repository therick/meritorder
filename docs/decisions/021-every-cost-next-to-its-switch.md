# 021. Every cost is visible next to the switch that controls it

**Status:** Accepted

## Context
A gateway that starts cloud GPUs on its own has to be easy to overrule.

## Decision
The console shows where each GPU runs, for how long and at what cost, with stop, pin and stop-all controls that act
within seconds and are logged with who and why. Organization safeguards (org and GPU budgets, fleet caps, a per-request
ceiling) are hard limits that bind admin pins too.

## Consequences
Limits are config (versioned, reviewable); stops and pins are runtime controls (immediate, expiring), because an
emergency shouldn't wait on a config review.
