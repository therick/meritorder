# 085. Agents sign in to the MCP gateway with OAuth, approved in the console

**Status:** Accepted

## Context
MCP servers through the gateway took a Merit Order key in the agent's config, a long-lived secret that also reaches
models. Claude Code and Codex speak MCP's OAuth.

## Decision
The gateway is its own authorization server for `/mcp/<server>` (`oauth.py`): RFC 9728 and 8414 discovery, dynamic
client registration (RFC 7591), authorization code with PKCE (S256 only), refresh, revocation (RFC 7009), `iss` (RFC
9207). The person approves in the console. A grant (`oauth_grants`) stores hashed access (an hour) and refresh tokens
and acts like a key issued then; its tokens work only on `/mcp/<server>`. It lasts `auth.agent_sign_in_days` (30);
ending a person's sessions ends it.

**Rejected:**
- A Merit Order key as access token: keys reach models.
- Stateless signed tokens: no signing key always configured; revocation needs a list anyway.
- Stored client registrations: open registration fills a table; loopback URIs fit in the `client_id`.
- `https` redirect URIs: loopback keeps codes on the person's computer.
- A sliding lifetime: a stolen refresh token would never expire.
