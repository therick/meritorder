# 103. SCIM and sign-in meet on the object ID; where they don't, an email match can only take access away

**Status:** Accepted

## Context
SCIM keys a person by `externalId` and sign-in by the token's `oid`; Entra's default mapping sends `mailNickname`, so
people got two records and deactivation hit the wrong one. SCIM groups matched role mappings by display name, which a
group's owner chooses.

## Decision
The setup maps `objectId` to `externalId`, and with an Entra issuer a non-GUID `externalId` raises an alert. SCIM groups
count by `externalId` only. Where records weren't joined, they're matched by email in one direction: deactivating or
lowering the SCIM record disables or lowers the others, revokes keys and ends sessions; nothing is enabled, raised or
moved by the match. A first sign-in is refused when a disabled record has the token's address.

**Rejected:**
- Refusing a non-GUID `externalId`: would stop provisioning for unseen setups.
- Keying SCIM by email: addresses change, and Entra doesn't mark them verified.
- Letting the match raise roles or re-enable: a chosen address could take another's access.

## Consequences
Checked against a real Entra tenant (8 Dec 2026): with `objectId` mapped, provisioning and sign-in met on one record.
