# 069. People sign in to the console with an account (a password here, or SSO), not a pasted key; keys are for harnesses and services

**Status:** Amended by [073](073-two-factor-for-local-accounts.md), [085](085-agents-sign-in-with-oauth.md)

## Context
The console's only sign-in was a pasted API key kept in `localStorage`, readable by any script on the page, and a small
team without an identity provider had no way to sign in as themselves.

## Decision
- **Sessions:** a random token in an `HttpOnly`, `SameSite=Strict` cookie (`__Host-` over HTTPS), stored as its SHA-256
  hash, lasting `auth.session_hours` (12). The person's record is read each request; sign-out ends it on the gateway.
- **Local accounts:** email and password, scrypt (N=2^17, r=8, p=1). People join by one-time invite links from an admin
  or lead (or `meritorder accounts create --link`). Passwords need 12 characters (`auth.local.min_password_length`), no
  composition rules. Failed sign-ins limited per address (10 in 15 minutes) and client (30 a minute); at most four
  hashes at once, 64 waiting. `auth.local.enabled: false` turns passwords off.
- **Keys are for machines.** The console still takes one but trades it for a session tied to the key.
- **The first admin:** `meritorder accounts create you@example.com --role admin`, or the setup key signs in once.
- **Cross-site:** cookie-authenticated changes need the `x-meritorder-console` header and a same-host `Origin`. The
  proxy APIs don't accept the cookie.
- **SSO in the browser:** OIDC authorization code with PKCE (S256), nonce and single-use state; Google needs a separate
  Web client.
- `meritorder login` uses device code with SSO, else email and password.
- After a security review: passwords only for accounts invited by email; a lead's link sets at most a user; changing
  someone's access withdraws their link; a reset revokes keys from the old password; tokens in bodies, not URLs.

**Rejected:**
- Keeping the key in `localStorage` beside passwords: the weaker way stays.
- A JWT cookie: can't be ended without a lookup anyway.
- argon2id: a native dependency; scrypt ships with Python.
- Email for invites and resets: needs SMTP and sender reputation.
- SAML: most providers speak OIDC.

## Consequences
Two-factor came with [73](073-two-factor-for-local-accounts.md); agents' OAuth sign-in with
[85](085-agents-sign-in-with-oauth.md).
