# 094. Moderation that may not see a prompt doesn't wave it through

**Status:** Accepted

## Context
Moderation sent every prompt to its backend whatever the data policy or `allowed_backends` said. Not sending it fixes
that, but then one header could switch moderation off.

## Decision
When the prompt may not go to the moderation backend, nothing is sent and the request is tagged `moderation: skipped`.
`refuse` refuses it (403, `data_policy:`); `route` treats the task as flagged (`safe_models` only); `shadow` changes
nothing. A failed or late check still lets the request through. Moderation reads every unchecked message a person wrote,
not only the last.

**Rejected:**
- Letting it through tagged: the bypass.
- A config error when `allowed_backends` excludes the moderation backend: a stored config that won't load takes the
  gateway down.
- Moderating batches and media here: not covered; they need their own check.
