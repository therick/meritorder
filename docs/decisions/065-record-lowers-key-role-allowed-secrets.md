# 065. A person's record lowers a key's role, never raises it; a saved configuration reads only allowed secrets

**Status:** Amended by [096](096-lead-keys-for-own-team.md)

## Context
An audit found two escalations: a lead's `user` key for someone not yet signed in became an admin key when that person
signed in as admin; and an admin saving config could point a backend's key source and `base_url` at any variable or
file.

## Decision
A key acts as the lower of its issued role and its person's record (`auth.lower_role`). The record decides the team;
disabling someone refuses all their keys, static ones included. Leads revoke only keys they could issue. A console-saved
config's secret fields may read only provider key variables or `MERITORDER_BACKEND_*`, their own variable, files under
`MERITORDER_SECRETS_DIR`, and `${NAME}` only for variables the shipped config uses; operators widen the lists with
`MERITORDER_CONFIG_SECRET_ENVS` and `MERITORDER_CONFIG_ENVS`. The YAML file on disk isn't checked.

**Rejected:**
- Checking only at minting: the record changes later.
- Promotions raising existing keys: the same path a lead used.
- A denylist of secret-looking names: missed webhook URLs.

## Consequences
Revisit if promotions should apply to held keys (reissue them).
