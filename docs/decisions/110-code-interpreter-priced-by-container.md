# 110. Code interpreter is priced by the container, one 20-minute session each, at the size the request asked for

**Status:** Accepted\
**Related:** [104](104-extra-billed-items-need-price.md)

## Context
Code interpreter is billed by the container and its memory, not the call, so [104](104-extra-billed-items-need-price.md)
left it out everywhere. The request names the size (`container.memory_limit`), and for a named container the provider
does.

## Decision
From OpenAI's pricing page (read December 8, 2026; 1 GB $0.03, 4 GB $0.12, 16 GB $0.48, 64 GB $1.92 per 20-minute
session), the shipped `openai` routes carry `code_interpreter: 30`, `code_interpreter_4g: 120`, `code_interpreter_16g:
480`, `code_interpreter_64g: 1920` (dollars per 1,000 containers). Each container a reply's `code_interpreter_call`
items name is charged one session at the size it ran at, looked up via `GET /v1/containers/{id}` with the route's key (3
seconds, cached until expiry). If the lookup fails, a container that may predate the request is charged at the dearest
priced size, tagged `usage: estimated`; one made for this reply at the requested size. Only ids matching
`^[A-Za-z0-9_-]{1,128}$` are looked up. The per-request limit counts a named container as 64 GB. Cut-off streams are
charged the hosted calls seen so far, tagged `usage: estimated`. No reply waits for a lookup; the ledger row does. Chat
Completions routes go without it.

**Rejected:**
- Per-minute charging: the reply doesn't say how long a container ran.
- Charging only the first reply using a container: later turns can extend it.
- Named containers as 1 GB, or always 64 GB: under-counts, or overcharges when the provider will say.
- Looking up before sending: a round trip on every turn.

## Consequences
**History:** the fourth audit moved charging from the declared size to the size the container ran at, closed the
`.`/`..` id path, and charged cut-off streams.
