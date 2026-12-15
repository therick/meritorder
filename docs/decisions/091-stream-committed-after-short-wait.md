# 091. A stream is committed to after a short wait for content

**Status:** Accepted

## Context
The gateway held every stream until its first content so early failures could fail over unseen. A model reasoning 90
seconds before writing looked like a dead connection, and 60-second idle timeouts closed it: failed, paid for, often
resent.

## Decision
The wait for content is limited to `routing.stream_commit_seconds` (10) from the backend's `200`. Then the gateway
commits: headers and what came so far go out, then a keepalive whenever the client has had nothing for
`routing.stream_keepalive_seconds` (15) (an SSE comment, or Anthropic's `ping`). Before the commit, errors and empty
streams fail over as before; after it, failures are reported in the stream and refusals aren't retried. A stream counts
as a success for the circuit breaker only when its reply ends properly (finish reason, `message_stop`, `[DONE]`);
in-stream errors and cut-offs count against the backend.

**Rejected:**
- Headers as soon as the backend answers: no failover after a `200`, where overloads arrive.
- Keepalives without committing: headers go with the first byte anyway.
- Committing only after a backend event: silent reasoners are the case that needs it.
- Passing reasoning to `/v1/responses` clients: it would be stored and chained across providers.

## Consequences
A backend failing more than 10 seconds into a silent stream is no longer failed over from. Revisit if late overloads in
silent streams become common.
