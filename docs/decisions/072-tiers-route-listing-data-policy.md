# 072. Named tiers, a route listing, and a caller's data policy

**Status:** Amended by [111](111-hipaa-routing-and-team-policy.md)\
**Related:** [070](070-attribution-is-tags.md)

## Context
Blackstart asks for a tier (`frontier`, `standard`, `cheap`, `embed`), never a model, and its data policy decides which
providers may get which data and whether only zero-retention endpoints may. `/v1/capabilities`
([70](070-attribution-is-tags.md)) reported both as missing.

## Decision
- `tiers`: a chat tier is `auto` at a fixed level (frontier 5, standard 3, cheap 1); an embedding tier is one model (by
  default the cheapest priced). A model's own name wins over a tier's; the ledger records the tier name.
- Each backend has a `provider` (from its address unless set) and the operator's `zero_retention` and `trains_on_data`;
  unset is unknown, never guessed. Your own GPUs are zero-retention.
- `X-MeritOrder-Allowed-Providers` and `X-MeritOrder-Zero-Retention: required` leave out routes the policy forbids;
  nothing left is `403 data_policy` with each route's reason.
- `GET /v1/routes` lists each tier's candidates, providers, prices, data facts and availability within the caller's
  team.

**Rejected:**
- Guessing retention from the provider: it depends on the contract.
- A per-team policy in the gateway: the caller has one (since added for HIPAA,
  [111](111-hipaa-routing-and-team-policy.md)).
- Tiers as aliases: a tier's point is that the gateway chooses.
