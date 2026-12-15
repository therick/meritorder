# 075. An MCP gateway: servers registered once, reached with a Merit Order key, tools pinned

**Status:** Amended by [085](085-agents-sign-in-with-oauth.md), [090](090-mcp-gateway-rewrites-every-answer.md)\
**Related:** [071](071-screening-starts-in-shadow.md)

## Context
Each person wiring MCP servers with their own tokens leaves no record of what agents call and no say over tools. Tool
traffic is where attacks land (rug pulls, descriptions addressing the model, keys in arguments).

## Decision
`mcp.servers` registers servers with the gateway's credential (or `forward`); `/mcp/<server>` proxies Streamable HTTP.
Callers use their Merit Order key, never sent on. A team's `mcp.servers` and `mcp.tools` globs filter tool lists, not
only calls. Tool definitions are hashed on first sight; with `pinning: enforce` a changed tool is hidden until an admin
approves it. `secrets: block` refuses calls with keys and replaces keys in results. Refusals are tool results with
`isError`. Server sessions are bound to their opener. Calls are logged without arguments or results. `mcp.tool_limits`
caps a person's calls per server/tool glob per minute, hour or day.

**Rejected:**
- One endpoint joining all servers: the gateway would become an MCP server with its own sessions.
- OAuth brokering to upstream servers: a token store, worth it once `forward` isn't enough.
- Running stdio servers in the gateway: others' code next to its credentials.
- A detector on tool results: fixed rules first ([71](071-screening-starts-in-shadow.md)).
