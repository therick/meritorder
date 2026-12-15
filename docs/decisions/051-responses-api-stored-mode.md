# 051. The Responses API's stored mode: opt-in per team, the gateway holds the conversation, sealed, for a retention the operator sets

**Status:** Amended by [054](054-responses-api-over-websocket.md), [111](111-hipaa-routing-and-team-policy.md)\
**Related:** [005](005-harness-owns-the-conversation.md)

## Context
Responses API clients can send only new input and point at `previous_response_id` or a `conversation`. The gateway
refused both (400), so those clients didn't work. Microsoft Agent Framework and Semantic Kernel for Python chain by
default; the OpenAI Agents SDK, LangChain, LlamaIndex and others chain when asked; Codex CLI chains only over its
WebSocket transport. Holding conversations is what [5](005-harness-owns-the-conversation.md) avoids, so it must be a
team's choice with a retention someone chose.

## Decision
- **Opt-in per team:** `stored_responses: {enabled, retention_days, readers}`. `retention_days` is required, no default,
  counted from a chain's last turn. Past it, content is unreadable at once and deleted within a minute. Turning it off
  deletes what the team held. `store` defaults to true in such a team; `store: false` stays stateless.
- **The gateway holds the conversation.** A chained turn is rebuilt from what was stored into a stateless request, so
  `auto` routes each turn on its own, failover sends everything, and budgets, the ledger, sessions and the learned
  router work as usual. Input is stored before compression.
- **The provider's own chain** is used only on a backend with `api: responses` and `responses_store: true` (off by
  default), when the previous turn ran on that backend and model; otherwise the whole conversation is sent. The gateway
  deletes the provider's copy when it deletes its own.
- **Sealed at rest:** each item sealed with AES-256-GCM under `MERITORDER_RESPONSES_KEY`, with the key's id and
  associated data naming kind, id, owner and team. Old keys in `MERITORDER_RESPONSES_OLD_KEYS` still open; the worker
  reseals 500 values a minute.
- **Scoped:** only the owner and team roles named in `readers` can read or chain; only the owner deletes. Disabling
  someone deletes what they stored.
- **The API as OpenAI has it:** `store`, `previous_response_id`, `conversation`, `background`; `GET`/`DELETE
  /v1/responses/{id}`, `cancel`, `input_items`; `/v1/conversations`. Background responses are polled and marked failed
  after `background_timeout_seconds` if their gateway stops.

**Rejected:**
- Forwarding `previous_response_id` to OpenAI: `auto` and failover couldn't move a turn.
- A default retention: content kept because nobody decided.
- Retention per response from creation: a long chain would lose its first turns.
- Snapshots per turn: storage grows with the square of the chain.
- Redis: evicts under pressure and isn't backed up.
- Admins reading everyone's: roles are about spend, not conversations.

## Consequences
This is the one place the gateway holds conversation content. Config → Teams shows the switch, retention, readers,
counts and sealed size, never content. Revisit if teams need content in their own store (a bucket, a KMS-wrapped key).
