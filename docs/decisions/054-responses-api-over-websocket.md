# 054. The Responses API over WebSocket: chained on the connection from memory, HTTP upstream; compaction written by the gateway

**Status:** Accepted\
**Related:** [005](005-harness-owns-the-conversation.md)

## Context
Codex CLI and OpenCode keep one WebSocket to `/v1/responses` and, from their second turn, send only new items with
`previous_response_id` and `store: false`. Through the gateway they fell back to HTTP and resent everything. OpenAI's
`POST /v1/responses/compact` and `/input_tokens` weren't answered.

## Decision
- **One pipeline.** `wss://<gateway>/v1/responses` takes `response.create` events and returns the SSE events; each turn
  goes through the same function as `POST /v1/responses` (key checked each turn, budgets, routing, sessions, ledger,
  stored mode). Codex's `session-id` header is a session header.
- **Chaining from memory, per connection.** For each `stream_id` the gateway holds the latest response's conversation in
  the connection's memory, dropped on close, replacement or a failed turn. A chained turn is rebuilt into the whole
  conversation, so `auto` routes each turn on its own. Anything else gets `previous_response_not_found`, which Codex
  answers by resending. Nothing is written, so [5](005-harness-owns-the-conversation.md) holds.
- **HTTP upstream**, OpenAI included.
- **Protocol:** `generate: false` warms up without a model call or ledger row; up to 32 streams; `background` refused;
  Codex's `response.interrupt` stops the response; no connection time limit; the handshake states the message size
  (`x-codex-websocket-max-message-bytes`).
- **Compaction by the gateway:** `/v1/responses/compact` returns OpenAI's shape, with the summary written by a routed
  model (`routing.request_class_levels.compaction`, tagged `compaction: responses`), encoded with a `mo1.` prefix and
  readable on any backend. OpenAI compaction items and `compaction_trigger` get a 400.
- **Input tokens** are the gateway's calibrated estimate.
- `meritorder setup codex` writes a `meritorder` provider into Codex's `config.toml`.

**Rejected:**
- Passing the WebSocket through to OpenAI: no other route or failover could continue.
- Requiring stored mode: Codex sends `store: false`.
- OpenAI's 60-minute connection limit: nothing at the gateway wears out; the key is checked every turn.
- Forwarding compaction to OpenAI: its item is unreadable elsewhere.

## Consequences
`websockets` is a dependency. Revisit if Codex enables remote compaction for custom providers or depends on steering.
