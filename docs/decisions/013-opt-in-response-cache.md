# 013. Opt-in response cache may store responses

**Status:** Accepted\
**Related:** [005](005-harness-owns-the-conversation.md)

## Context
Exact-match caching saves real money for chatbots, RAG and evals, and can't work without keeping the response.

## Decision
An exact-match response cache, the one exception to [5](005-harness-owns-the-conversation.md) for answers: off by
default, enabled per team or per request, scoped to a team or user, expired by TTL in Redis.
