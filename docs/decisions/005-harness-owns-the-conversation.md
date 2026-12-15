# 005. The harness owns the conversation; no content stored

**Status:** Amended by [051](051-responses-api-stored-mode.md)\
**Related:** [013](013-opt-in-response-cache.md), [046](046-model-based-compression-llmlingua.md)

## Context
Harnesses already resend history and compact it. Storing conversations would make the proxy a retention, eDiscovery and
breach liability.

## Decision
The gateway stores routing metadata only (hashes, timestamps, backends), never conversation content. Rule-based
compression is deterministic so it stays cache-safe; model-based compression
([46](046-model-based-compression-llmlingua.md)) stores where it cut, never the text.

## Consequences
Two opt-in exceptions: the response cache holds answers ([13](013-opt-in-response-cache.md)), and the Responses API's
stored mode holds conversations for a team that turns it on ([51](051-responses-api-stored-mode.md)).
