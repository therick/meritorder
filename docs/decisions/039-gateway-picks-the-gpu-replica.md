# 039. The gateway picks the GPU replica; eviction from vLLM's KV events, else estimated from its metrics

**Status:** Amended by [056](056-skypilot-plain-clusters-with-gate.md), [098](098-kv-events-only-through-gate.md)

## Context
Within a GPU deployment a session-blind load balancer picked the replica, so with N replicas a turn found its prefix
cache about one time in N. The router also treated GPU caches as warm for a fixed TTL, while vLLM keeps a prefix until
it needs the space.

## Decision
When replicas are addressable, the router prices each like a route, with its own load and the share of the session's
prefix it probably holds; moving off the session's replica needs the usual switch margin. Gone, not-ready or full
replicas are skipped; a draining deployment only takes sessions warm on it. The share held comes from vLLM's KV events
where enabled (the gateway sends `X-Session-ID`, vLLM 0.30+ tags blocks with it, the controller tracks each session's
blocks per replica), else an estimate from the replica's metrics, else the TTL. Behind a load balancer it's divided by
the replica count. Each GPU turn's expectation is checked against what vLLM reports it read from cache.

**Rejected:**
- Consistent hashing: ignores load and cache contents; scale-ups move sessions anyway.
- Tokenizing prompts in the gateway to match vLLM's block hashes: needs every tokenizer and an exact hash scheme.
- `kv_cache_report_mode: full`: about half a megabyte of events per turn at 100k tokens.
- Opening the events port by default: events carry token ids, which are prompt content.

## Consequences
Revisit if vLLM or SkyPilot gains steerable session-aware routing, or `meritorder_gpu_cache_turns_total` shows the
estimate often wrong.

**History:** since [56](056-skypilot-plain-clusters-with-gate.md) there's no SkyServe; the controller publishes each
cluster's address. Since [98](098-kv-events-only-through-gate.md) events leave a SkyPilot replica only through its gate,
and Kubernetes needs `kv_events_private_network`.
