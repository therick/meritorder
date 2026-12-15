# 113. Live speech to text is OpenAI's Realtime transcription session, with turns the gateway owns

**Status:** Accepted\
**Related:** [054](054-responses-api-over-websocket.md), [088](088-provider-neutral-endpoint-contracts.md),
[111](111-hipaa-routing-and-team-policy.md)

## Context
A clinic streams a visit for up to two hours and wants text as it's spoken, on its own GPUs in business hours and
HIPAA-eligible APIs otherwise. A spot GPU can be taken back mid-visit; the client must not lose the visit, and each
provider must be paid only for what it heard.

## Decision
`wss://<gateway>/v1/realtime?intent=transcription` speaks OpenAI's Realtime API in transcription mode (GA
`session.update` and beta `transcription_session.update`, the input buffer and transcription events), as the standard
contract ([88](088-provider-neutral-endpoint-contracts.md), kind `realtime`). Adapters: OpenAI and Azure OpenAI
Realtime, vLLM's `/v1/realtime`, Amazon Transcribe Medical, Deepgram.
- **The gateway owns the turns:** its own VAD (OpenAI's `threshold`, `prefix_padding_ms`, `silence_duration_ms`), item
  ids and boundaries, stable across backends; only turns' audio is sent and paid for.
- **Routing:** the media rules, then a self-hosted backend with room, APIs by price per second, a full GPU last.
- **Failover keeps the socket:** untranscribed audio is held (`realtime.buffer_seconds`, 60) and replayed on failure or
  stall (`realtime.stall_seconds`); losses go out as `meritorder.transcription.gap`. `realtime.failover`: `tier` or
  `same_model`.
- **Billing** per backend by seconds sent, a ledger row a minute; `realtime.max_session_seconds` and the per-request
  limit hold for the session.
- Long turns are cut after `realtime.max_turn_seconds` (30); sessions return to a cheaper GPU at a turn boundary, not
  within `realtime.return_after_seconds` (120).
- `stream=true` on `/v1/audio/transcriptions` is a declared feature (`stream`).
- HIPAA ([111](111-hipaa-routing-and-team-policy.md)) applies at start and every failover.

**Rejected:**
- Passing the socket through: the provider's protocol would be the contract, and failover impossible.
- Provider turn detection: turns would change with the backend.
- Provider partial results: rewritten as they go.
- Billing by wall clock: providers bill audio sent.

## Consequences
Stopping reuses [54](054-responses-api-over-websocket.md)'s hook (close 1012; reconnect with the same
`X-MeritOrder-Session`). Revisit if vLLM's realtime semantics change.
