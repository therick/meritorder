# 098. KV events leave a SkyPilot replica only through its gate

**Status:** Accepted

## Context
With `serve.kv_events`, vLLM's unauthenticated ZeroMQ socket was open next to the gate; each `BlockStored` event carries
token ids and session ids, so anyone reaching the replica could read prompts.

## Decision
On SkyPilot, vLLM publishes on a Unix socket in its container (`ipc://`); the gate reads it with a minimal
standard-library ZeroMQ subscriber and streams it on `GET /meritorder/kv-events` to callers with the deployment's key.
The task opens only the gate's port. On Kubernetes there's no gate, so `kv_events` is refused until
`kv_events_private_network: true` says a NetworkPolicy limits the port to the controller. A static server's vLLM is
yours to fence.

**Rejected:**
- A private-network flag on SkyPilot too: the gate can carry it, so no firewall to get right.
- pyzmq in the gate: depends on which Python runs it.
- CURVE encryption: vLLM has no option for it.
- A gate sidecar or a NetworkPolicy written by Merit Order: the controller can't check enforcement.
