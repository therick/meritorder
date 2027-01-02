# 126. Who may sign in, and what keys may do

**Status:** Accepted\
**Related:** [069](069-people-sign-in-with-accounts.md), [073](073-two-factor-for-local-accounts.md), [103](103-scim-and-sign-in-share-oid.md), [123](123-laptops-sign-in-with-short-tokens.md)

## Context
An audit for a large company found that single sign-on decided who someone was, not whether they belonged here. Anyone in the
Entra tenant could sign in. SCIM enabled people an admin had disabled. An Entra token sent straight to the API left no record, so
that caller couldn't be seen or disabled. Keys could be made without an end, for anyone. And the gateway believed any caller's
`X-Forwarded-Host`.

## Decision
- **Two gates at sign-in, both off by default:** `auth.oidc.required_groups` and `auth.oidc.require_provisioned`. They apply to
  the console, `meritorder login` and identity tokens used as bearer tokens. If the token can't list the groups, it's refused.
- **The first use of a bearer token makes a record**, with the same checks as a sign-in.
- **An admin's decision to disable someone outranks the directory.** The record says who disabled them.
- **Disabling someone on the People page ends their keys**, so enabling them later doesn't bring back a key that leaked. A
  [stop](125-kill-switches-reach-every-gateway.md) is the way to pause someone. SCIM's deactivation only refuses them, because a
  wrong directory sync must be reversible.
- **`auth.keys` limits new keys for admins too**: how long they last, whether they may be admins, and for whom.
- **`auth.local.only`** names the emergency accounts that keep a password beside SSO. With `auth.local.require_two_factor`, a
  password alone acts as a user.
- **`MERITORDER_PUBLIC_URL`** lists the gateway's addresses. Request headers can only choose among them.

**Rejected:**
- Turning the gates on by default: small teams sign in with no groups at all.
- Ending all of a person's earlier login keys when they sign in again: it signs out their other computers. Only the key this
  computer had is ended.
- Refusing a password without two-factor: the person needs to sign in to turn it on.

## Consequences
`required_groups` is checked at sign-in, so a key or a laptop's sign-in outlives someone leaving the group, until it ends or SCIM
disables them. `meritorder keys create` on the server isn't bound by `auth.keys`: whoever can run it has the database.
