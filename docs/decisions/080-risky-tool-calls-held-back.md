# 080. Risky tool calls are held back in the answer, not refused in the next request

**Status:** Accepted\
**Related:** [081](081-decode-base64-hex-before-screening.md)

## Context
Screening sees a tool call only after the agent ran it. The only place to stop a call is the answer that makes it.

## Decision
Per team, `screening.tool_calls` reads each answer in the backend's format before translation (one reader for Claude
Code, Codex and pi). A tool call is held until its arguments are complete, checked with screening's rules, and a risky
one is replaced with text saying what was held and why; an answer left with no call ends as a normal turn.
`after_untrusted` holds calls only after the session read untrusted content; `always` holds every risky call. Text is
never held. Codex's `apply_patch` is read for the files it writes ([81](081-decode-base64-hex-before-screening.md)).

**Rejected:**
- Refusing the whole answer: the agent retries or loses the turn.
- Asking the person to approve: the gateway has no channel to them.

## Consequences
Revisit if `meritorder_tool_calls_blocked_total` shows calls people meant being held.
