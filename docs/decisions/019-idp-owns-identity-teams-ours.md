# 019. The IdP owns identity; Merit Order owns teams; user records decide team and role

**Status:** Amended by [065](065-record-lowers-key-role-allowed-secrets.md)

## Context
Enterprises expect Entra to be the source of truth for who exists and their groups, but budgets and model policy belong
to Merit Order.

## Decision
People are created at first sign-in; team and role come from mapped groups, and admins can pin exceptions. Each request
resolves team and role from the user record (cached for a minute), so moves and disables apply to existing keys. SCIM
(`/scim/v2`) applies Entra changes, deprovisioning included, as they happen.

## Consequences
Since [65](065-record-lowers-key-role-allowed-secrets.md) the record can lower a key's role but never raise it.
