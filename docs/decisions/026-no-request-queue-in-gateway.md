# 026. No request queue in the gateway; a full GPU queues only as a last resort

**Status:** Accepted

## Context
LLM calls are interactive and streaming; vLLM already schedules and queues on the GPU.

## Decision
No queue in the gateway. A saturated GPU gets no new work while another route can take it; when it's the only route,
sending the request there to wait beats a 503, bounded by `max_waiting` per replica. Gateways count in-flight requests
and share the counts every 2 s, since the controller's one-minute metrics sample is too slow for a burst.

**Rejected:**
- A queue in Redis: added latency and a second set of workers, for no gain.
