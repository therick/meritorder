# 079. Secrets in requests: redacted with a marker that's the same every turn, or new ones blocked

**Status:** Accepted\
**Related:** [071](071-screening-starts-in-shadow.md)

## Context
Agents read `.env` files and paste tokens, and everything goes to the provider on every later turn. Shadow screening
([71](071-screening-starts-in-shadow.md)) counted keys; teams asked for them not to leave.

## Decision
Per team, `screening.secrets: redact` replaces each secret in what goes upstream (system prompt, messages, tool calls
and results, embeddings, `count_tokens`, batch lines) with `[REDACTED:<kind>:<8 hex>]`, the hex from the secret's
SHA-256, so history stays byte-identical across turns and gateways. `block` refuses a request whose new messages carry
one and redacts the history. Patterns only: provider prefixes, private key blocks, URL passwords, JWTs, Azure keys and
SAS, and high-entropy values assigned to secret names. A 500 KB conversation costs about 1.5 ms a turn.

**Rejected:**
- Reversible redaction: the gateway would store secrets.
- Random markers: break the prompt cache.
- Blocking by default: stops the conversation.
- A detector model: the request path stays free of models.

## Consequences
`meritorder_secrets_redacted_total{kind="assigned_secret"}` shows how often generic values flag.
