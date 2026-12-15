# 002. Our own backend adapters; no LiteLLM dependency

**Status:** Accepted\
**Related:** [027](027-prices-are-live.md)

## Context
LiteLLM converts everything to the OpenAI format internally, which is lossy for `cache_control`, thinking signatures and
other provider fields, and prompt caching is the biggest savings lever. It has had supply-chain incidents, has a large
dependency tree, and keeps SSO in a commercially licensed directory.

## Decision
Our own adapters. Almost every backend speaks the Anthropic or OpenAI format, so pass-through plus one pair of
translators covers them in a few thousand lines we control. The rest of what LiteLLM offers (keys, budgets, spend,
routing, UI) we'd replace anyway. We still use LiteLLM's MIT-licensed price list, fetched as data by the worker and
never imported as code ([27](027-prices-are-live.md)), and read its code as a reference for provider quirks.

## Consequences
A niche provider can be reached by running LiteLLM yourself as an OpenAI-compatible backend. Revisit if keeping adapters
current with provider API changes becomes a significant burden.
