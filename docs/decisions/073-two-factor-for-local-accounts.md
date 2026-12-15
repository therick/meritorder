# 073. Two-factor sign-in for local accounts: authenticator codes and recovery codes

**Status:** Accepted\
**Related:** [069](069-people-sign-in-with-accounts.md)

## Context
[69](069-people-sign-in-with-accounts.md) left two-factor for later; small teams on local accounts had only passwords.

## Decision
TOTP (RFC 6238: SHA-1, 6 digits, 30 seconds, one step of drift), turned on per person, asked at every password sign-in
in the console and `meritorder login`. Each code works once. Ten hashed recovery codes. A reset link keeps two-factor on
and asks for a code. The secret is sealed with `MERITORDER_AUTH_KEY` (AES-256-GCM) when set. Turning it on ends the
person's other sessions. QR codes from `qrcode-generator`, drawn as SVG squares.

**Rejected:**
- Passkeys first: need a relying-party setup and server library (can come next).
- SMS or email codes: Merit Order sends neither.
- A required `MERITORDER_AUTH_KEY`: the password hash already guards a database copy.
