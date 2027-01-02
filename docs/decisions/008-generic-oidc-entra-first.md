# 008. Generic OIDC, Entra first

**Status:** Amended by [123](123-laptops-sign-in-with-short-tokens.md)\
**Related:** [037](037-google-sign-in-requires-workspace-domain.md)

## Context
Entra is the first customer need; others must follow without new code paths.

## Decision
Generic OIDC, with Entra first. Google and others are configuration on the same path. Harnesses get short-lived virtual
keys via a device-code login.

## Consequences
Google turned out to need a few provider-specific checks ([37](037-google-sign-in-requires-workspace-domain.md)).
