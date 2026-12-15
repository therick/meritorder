# 111. HIPAA: routing by the operator's word, a team policy no header loosens, and no copy kept

**Status:** Accepted\
**Related:** [072](072-tiers-route-listing-data-policy.md)

## Context
Teams transcribing medical and dental visits need every call carrying PHI to go only to services a signed BAA covers.
[72](072-tiers-route-listing-data-policy.md)'s policy was per request, so one forgotten header could leak a visit, and
the gateway kept content of its own (caches, samples, provider error text).

## Decision
- `hipaa: true | false` on a backend (unset: not eligible), never inferred; `batch.hipaa` separately, since coverage is
  per service.
- `teams.<name>.data_policy` (`allowed_providers`, `zero_retention`, `hipaa`) applies to every request;
  `X-MeritOrder-HIPAA: required` adds it to one. Headers only tighten.
- `datapolicy.effective_headers` writes the combined policy into the headers right after authentication on every path;
  routing also calls `policy_for(team, headers)`.
- Under HIPAA nothing is kept and what would keep content is refused: no response cache, stored responses refused
  (`store: false` sent), no samples, model compression or text features, provider-run tools refused, provider error text
  withheld. A HIPAA team that enables the cache, stored responses or judged labels fails validation.
- Routing hashes are keyed BLAKE2b for HIPAA requests (`MERITORDER_FEATURE_KEY`).
- HIPAA batches are tagged `data_policy: hipaa` and deleted after `batches.hipaa_retention_days` (1) rather than
  `retention_days` (7).
- `/v1/routes`, `/v1/capabilities` and the console show eligibility.

**Rejected:**
- Inferring eligibility from the address: coverage depends on account and service.
- Self-hosted as eligible by default: its infrastructure may not be covered.
- A header that loosens the team policy: one client bug reaches an uncovered backend.
- Silently disabling a HIPAA team's cache: settings would lie.
- Keying every request's hashes: every session would get a new id on upgrade.

## Consequences
Revisit if providers publish machine-readable BAA coverage.
