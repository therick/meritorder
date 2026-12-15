# 074. Cheaper models as a budget runs out, not only a refusal at 100%

**Status:** Accepted

## Context
A used-up budget stops a team's agents mid-month with a 429, though most work would get done on cheaper models.

## Decision
`teams.<name>.budget_step_down` (off unless set): once any applicable budget (org, team, person, session) is `at` spent,
new `auto` and tier tasks are capped at `level`, above a client's floor too, never explored up. Named models are served
as asked. A task under way keeps its model. Requests are tagged `budget_step_down`. At 100% the refusal stays, unless
`grace_share` lets stepped-down requests exceed the team's and person's budgets by that share; the org budget and
session limit never bend.

**Rejected:**
- Stepping down named models: the client has reasons the gateway can't see.
- Moving running tasks: the cache rebuild can cost more than the step saves.
- Grace by default: a budget should mean what it says.
