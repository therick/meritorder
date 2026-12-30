# 053. Claude's 1-hour cache from a session's second turn, priced at its own write price

**Status:** Amended by [060](060-one-hour-cache-credited-for-pauses.md) and [120](120-an-hours-marker-rewrites-the-cache.md)

## Context
Claude's prompt cache lasts 5 minutes; a 10-minute pause pays to rewrite the conversation (1.25x input). The 1-hour
cache costs 2x input per write. The ledger also priced every write at the 5-minute price, under-costing Claude Code's
own 1-hour writes.

## Decision
The four shipped Claude backends (Anthropic, Bedrock, Vertex AI, Foundry) set `cache_ttl_seconds: 3600`. Where the
client set no markers, the gateway's marker asks for an hour from a session's second turn; the first gets 5 minutes. A
client's own markers are left alone. Writes are priced by lifetime from Claude's usage
(`cache_creation.ephemeral_1h_input_tokens`) at the route's `cache_write_1h` (LiteLLM's price, or 2x input). Evals and
judged labels count no caching savings.

**Rejected:**
- An hour on every turn: a one-off request pays 2x for a cache nobody reads.
- Raising a client's 5-minute markers: the client chose them.

## Consequences
**History:** [60](060-one-hour-cache-credited-for-pauses.md) credits the hour with the pauses it bridges, from each
team's observed pauses.
