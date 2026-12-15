# 083. A sampled audit of untrusted content, checked by a model after the fact

**Status:** Accepted\
**Related:** [071](071-screening-starts-in-shadow.md), [080](080-risky-tool-calls-held-back.md)

## Context
Screening counts attack shapes but can't say how often what agents read actually tries to steer them.

## Decision
Per team, a share (5%) of untrusted tool results is kept in memory and sent in the background to a cheap model (`auto`
at level 3), asking whether it holds instructions aimed at the AI; only the verdict and a short label are kept. An
internal client of the team, against its budget and a required monthly cap, no savings claimed. Reports → Security joins
it with screening, redaction, held-call and moderation tags.

**Rejected:**
- Checking every result, or in the request path: cost, and no model there.
- An injection classifier: misses most agent attacks ([71](071-screening-starts-in-shadow.md)).

## Consequences
Revisit if teams want the rate acted on (holding calls is the lever, [80](080-risky-tool-calls-held-back.md)).
