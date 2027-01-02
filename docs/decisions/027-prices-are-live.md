# 027. Prices are live, never typed in

**Status:** Accepted\
**Related:** [006](006-route-by-marginal-cost.md), [099](099-price-outliers-held-a-day.md)

## Context
`auto` compares prices on every request, and prices change without notice (OpenRouter's overnight; Gemini 4 Carbon and
Argon double on December 1, 2026). Typed prices are right only on the day they're typed.

## Decision
The worker refreshes prices every `prices_refresh_minutes` (15): OpenRouter routes from OpenRouter's catalog, direct
provider APIs (Anthropic, OpenAI, Bedrock, Vertex, Azure, Foundry, Mistral) from LiteLLM's price list, including
long-prompt tiers (Claude Haiku 5.5 above 100K tokens, GPT-6.x above 272K). Gateways reload only when a price or model
limit changes. Every change is reported; a maker's list price that disagrees with OpenRouter's raises an alert; a list
that can't be fetched keeps its last prices and alerts. OpenRouter requests record what OpenRouter billed.

A `price:` in the config remains for what no list knows (a negotiated discount) and is shown as an override. Self-hosted
routes' `price:` is the API-equivalent rate the shadow price scales ([6](006-route-by-marginal-cost.md)).

**Rejected:**
- Scraping pricing pages: fragile, each differs.
- Trusting a single list without a cross-check.

## Consequences
The Models page shows each route's price source and when it was last checked. Suspicious jumps are held
([99](099-price-outliers-held-a-day.md)).
