# 123. Laptops sign in through the gateway's console and hold an hour's token with a user's rights

**Status:** Accepted\
**Related:** [069](069-people-sign-in-with-accounts.md), [085](085-agents-sign-in-with-oauth.md)

## Context
`meritorder login` used the identity provider's device code and saved a 30-day key with the person's own role. For a company
that has three problems: many block device codes, because they are used for phishing; every laptop needs our CLI; and an
admin's coding agent holds admin rights, which a prompt injection can use.

## Decision
The gateway's OAuth server, built for MCP sign-in ([85](085-agents-sign-in-with-oauth.md)), gets a second scope,
`models`. A helper opens the console in the browser, the person signs in as always and allows the computer, and the helper gets
a one-hour token and one to renew it, until `auth.agent_sign_in_days`.

- **The role is always `user`.** Keys from device code and password sign-in are capped the same way; `--admin` asks for the
  person's own role.
- **The scope is fixed when the client registers** and shown on the approval page. An MCP sign-in still can't call models.
- **The helper is one file** using only Python's standard library, so a company can read, sign and push it.
- **After a renewal the earlier token works until it would have expired**, because several sessions share one sign-in. A renewal
  token used twice still ends the sign-in. MCP sign-ins keep the stricter rule.
- **Disabling someone ends the sign-in for good** at the next renewal.

**Rejected:**
- Each laptop holding the identity provider's tokens: every provider differs, and the gateway couldn't end a sign-in.
- Keeping device code as the default: blocked by many companies. It stays as `--device`.
- A compiled helper for each system: more to build, sign and trust than one readable file.

## Consequences
Browser sign-in needs SSO set up for the console. Laptops need Python 3.9 or later, which Windows doesn't include. Admin
commands take one more flag. The flow is tested against a real gateway and browser; the Entra part is the console's sign-in,
which passed on a real tenant.
