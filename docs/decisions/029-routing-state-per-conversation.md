# 029. Routing state per conversation, not per session id; context limits move work instead of failing it

**Status:** Accepted

## Context
Claude Code sends subagent turns and side requests (titles, summaries) under the main session's id. Sharing one routing
record let every subagent turn overwrite the main conversation's model, prefix hash and warm caches. Separately, a
session kept its model after the conversation outgrew the model's context window.

## Decision
Routing state is kept per thread: the session id plus the subagent id (`x-claude-code-agent-id`), and `/aux` for side
requests. Spend limits, the ledger and reports keep the session id, so a session's cost includes its subagents. Claude
Code's request class (`x-claude-code-request-class`) caps side requests at level 1 and compaction summaries at 3,
configurable. A conversation that no longer fits moves to a model with room at the same floor, mid-task included; a
provider's "too long" sends `auto` to a bigger window, and the client sees Anthropic's wording ("prompt is too long"),
which is what Claude Code compacts on.

**Rejected:**
- Relying on prefix hashes alone: every switch between main conversation and subagent looks like compaction.
- Sending subagents to the cheapest model: Claude Code's own settings do that when wanted, and some subagents do the
  hard part.
- Refusing too-long requests at the gateway: the token count is an estimate.
