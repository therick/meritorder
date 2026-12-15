# 048. Google Groups from the Cloud Identity API, as a service account with the Groups Reader role

**Status:** Accepted\
**Related:** [037](037-google-sign-in-requires-workspace-domain.md)

## Context
[37](037-google-sign-in-requires-workspace-domain.md) mapped Google teams from address lists because the Admin SDK
needed domain-wide delegation. A Workspace admin role can now be assigned to a service account itself.

## Decision
The Cloud Identity Groups API v1, as a service account with the Groups Reader role and scope
`cloud-identity.groups.readonly`; no delegation. `searchTransitiveGroups` (Enterprise and Cloud Identity Premium)
returns nested groups in one call; elsewhere it 403s and the gateway walks `searchDirectGroups` itself. Credentials: a
key file or environment variable, else the metadata server. Groups map with `team_from_groups` and `role_from_groups`,
keyed by group address; team by first matching group in config order, role the highest. Groups are read at sign-in and
every `refresh_seconds` (60); if Google is unreachable the last known groups stand for `keep_last_known_hours` (24),
then the email rules apply alone, with alerts.

**Rejected:**
- Directory API with delegation: lets the account act as any user.
- Directory API without delegation: only its own scopes, which keyless GKE tokens lack.
- Listing members of mapped groups: Enterprise only too, and the People page shows a person's groups.
- Groups only at sign-in, or dropping them at the first failure: removals wait, outages move budgets.

## Consequences
Sign-in and SCIM share one mapping function. Revisit if Google puts groups in ID tokens or quotas bite.
