# 046. Model-based compression: our own LLMLingua-2 service, each result decided once, cuts stored by content hash

**Status:** Accepted\
**Related:** [005](005-harness-owns-the-conversation.md), [016](016-rule-based-compression-first.md)

## Context
The rules ([16](016-rule-based-compression-first.md)) don't shorten prose (web pages, docs). LLMLingua-2 drops about
half of such text cheaply, but isn't deterministic across versions or hardware, and a result compressed differently
later would miss the provider's prompt cache.

## Decision
Opt-in per team (`compression.model`), on top of the rules, tool results only. Each result is decided once, the first
time a gateway sees it, by the team's deadline, and the decision is stored in Redis under a hash of text, team, model,
rate and guard version (`SET NX` and read-back; first writer wins). The decision is the character ranges to drop, so
Redis holds no content. A result not decided by the deadline, or already sent undecided, stays as is. A guard sends only
prose; code, JSON, logs, tables and file readers' results stay, and words with digits, paths, identifiers, quotes and
negations are never cut. The service is `meritorder compressor` (the `compressor` extra, its own image, a Compose
profile and Helm component, off by default) on llmlingua 0.2.2. Savings are their own cause
(`savings_compression_model`).

**Rejected:**
- A generic HTTP endpoint: nothing standard serves LLMLingua-2's word labels; ours is a documented API.
- The model in the gateway: torch and up to 2.2 GB in every gateway.
- Storing compressed text: content in Redis, against [5](005-harness-owns-the-conversation.md), and llmlingua alters
  kept text.
- Recompressing older history: would break the cache just built.

## Consequences
Measured: about a third of prose removed at the default rate, 5–13% of a web page or doc, nothing from logs, code or
JSON; XLM-RoBERTa large is too slow on CPU for the 1-second deadline. Whether agents still succeed hasn't been measured.
Revisit if they fail more on compressed results.
