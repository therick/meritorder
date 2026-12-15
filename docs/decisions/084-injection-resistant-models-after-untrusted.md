# 084. After untrusted content, route to the models that resist prompt injection best

**Status:** Accepted

## Context
The model that reads an injection decides most of what follows. On AgentDojo, Claude 3.5 Sonnet followed injected
instructions in 1.1% of attacks and GPT-4o in 47.7%; numbers aren't comparable across harnesses, but the direction is
consistent.

## Decision
Per team, `screening.untrusted_models` (globs). Screening runs before routing, so the request carrying untrusted text is
routed to models in both `allowed_models` and this list; a session on another model is routed afresh. A named model, or
one no listed model can take, goes where it would have, tagged `untrusted_route: unavailable`.

**Rejected:**
- Refusing what no listed model can take: agents would stop mid-task.
- A robustness score per model: no benchmark covers current models comparably.
- Re-appending the task after untrusted results: changes every request's tail.
