# 104. What a provider bills on top of tokens needs a price on the route, or isn't sent

**Status:** Amended by [107](107-openai-search-prices-shipped.md), [110](110-code-interpreter-priced-by-container.md)

## Context
OpenAI's hosted tools (web search, code interpreter, image generation, file search) are charged per call on top of
tokens, and Claude's `inference_geo: us` (×1.1) and `speed: fast` multiply token prices; all were costed at plain token
prices.

## Decision
`price.hosted_tool_per_1k: {tool: dollars per 1,000 calls}`: hosted-tool calls in the reply are counted by tool and
charged, a code interpreter's calls in one container once. A hosted tool with no price on the route isn't sent there;
`x-meritorder-dropped-tools` names it. Where charged tools are sent the gateway sets `max_tool_calls: 50`, giving the
per-request limit a worst case. Remote MCP and tool search pass free; any other hosted tool needs a price.
`price.option_multipliers: {option: {value: factor}}`: a request with `inference_geo` or `speed` goes only to routes
declaring the value, prices multiplied; with none, a 400 names the option. `service_tier: priority` is refused. A
`price` setting only these keeps the live token prices.

**Rejected:**
- Refusing requests with an unpriced hosted tool: Codex sends `web_search` every turn.
- Dropping `inference_geo`: it's a data-residency request.
- Shipping prices: they vary, and a wrong shipped price looks checked.
- No tool-call cap: the limit wouldn't be one.

## Consequences
No multipliers are shipped; [107](107-openai-search-prices-shipped.md) ships two tool prices.
