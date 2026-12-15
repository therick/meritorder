# 037. Google sign-in: a Workspace domain is required, and email lists stand in for groups

**Status:** Amended by [048](048-google-groups-via-cloud-identity.md)

## Context
Google's issuer is the same for every Google account, so a valid token proves only that someone has one. Google's tokens
carry no groups.

## Decision
`hosted_domains` is required with the Google issuer and checked against the signed `hd` claim; the config won't load
without it. Teams and roles come from lists of addresses and domains, applied only to addresses the token marks
`email_verified`; a token with `email_verified` false is refused. Entra tokens lack that claim, so the lists never apply
to them. Google supports device login for `openid`, `email` and `profile`, which the CLI uses.

**Rejected:**
- Admin SDK Directory API with domain-wide delegation: a broad grant and a lookup per sign-in.
- Allowing any Google account when no domain is set: an easy mistake with a costly result.

## Consequences
Since [48](048-google-groups-via-cloud-identity.md) Google Groups are read through the Cloud Identity API; the email and
domain lists still apply beside them.
