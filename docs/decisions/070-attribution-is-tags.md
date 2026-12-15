# 070. Attribution is tags: Claude Code's agent labels recorded as tags, 32 tags a request, and a capabilities answer for services

**Status:** Amended by [072](072-tiers-route-listing-data-policy.md)

## Context
Claude Code users want cost per subagent; services like Blackstart attribute every call to an org, project, story, run,
step and role and reconcile with our ledger, after a capability handshake.

## Decision
Tags, which already reach the ledger, reports and exports. Claude Code's headers become tags: `x-claude-code-agent-id` →
`cc_agent`, `x-claude-code-parent-agent-id` → `cc_parent_agent`, `x-claude-code-agent-type` → `cc_agent_type`,
`x-claude-code-request-class` → `cc_request_class`; `X-MeritOrder-Tags` and key tags win. A request may carry 32 tags
(was 10). `GET /v1/capabilities` answers the handshake: usage, cost (`x-meritorder-cost-usd` for non-streamed replies, a
lookup for streams), tags limits, `x-session-id`, embedding models, `/readyz`.

**Rejected:**
- A separate attribution header or `metadata` field: a second way to say the same.
- Stream cost in a final SSE event: can break strict clients.
- Reserving the `cc_` tags: clients may set them.

## Consequences
Route listing and data-policy enforcement, first reported as not offered, came with
[72](072-tiers-route-listing-data-policy.md).
