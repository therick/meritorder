# 038. Levels come from the work; a long context only rules out models too small for it

**Status:** Amended by [061](061-tools-say-coding-wording-sets-level.md)

## Context
The classifier raised coding a level past 60,000 tokens and gave plain text level 3 past 20,000, so most Claude Code
sessions on `auto` became level 5 because they were long, not hard. The rules were word lists in code nobody could see.

## Decision
The level comes from the request's wording, its tools, and the client's `X-Route-Floor` or `X-Route-Hint`; length never
raises it. A long context rules out models whose window can't hold the prompt plus the requested reply (`max_tokens`,
capped at the model's output limit), within 95% for the estimate; the cheapest left at the level wins. If nothing has
room, the largest window gets it and the provider decides. The reason names the rules and matched word and the models
ruled out; the ledger keeps it (`route_reason`). The rules are config, `routing.levels`, validated on save (levels 1–5,
compiling patterns that don't match empty text, no misspelt keys). One length rule stays: plain text under 400 tokens in
all is level 1; it can only lower.

**Rejected:**
- Higher thresholds or length as one signal: long sessions still climb, and pay on every turn.
- Judging short questions by the newest message alone: a short follow-up would drop to level 1.
- A bigger-window model below the level: the level is the quality bar.
- A general rule language: fixed shapes can be validated and shown as a table.

## Consequences
The console shows each request's reason (Reports → Requests, Dispatch) and the rules (Reports → Levels).
