# 076. What agents bring, limited in their model requests

**Status:** Accepted

## Context
Agents also load MCP servers and skills from the person's machine, which the gateway never sees, but every model request
lists the tools offered and the skills available.

## Decision
A team's `agent_tools` names allowed MCP servers, tools and skills as globs. The gateway reads them in the three
harnesses' forms (Claude Code's and Codex's `mcp__<server>__<tool>`, Codex namespaces, Claude Code's deferred tools,
skill lists in Claude Code, Codex `<skills_instructions>` and pi `<available_skills>`) and in enforce mode leaves out
what isn't allowed, deterministically so caches keep hitting. Shadow tags and lists only. The Tools page lists what
agents offer.

**Rejected:**
- Refusing the request: the agent would fail every turn.
- Rewriting tool calls in responses: an unoffered tool isn't called.
- Stopping a person's own `/skill`: their machine, their managed settings.
