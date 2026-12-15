# 003. No Envoy

**Status:** Amended by [042](042-gpus-on-your-own-kubernetes.md)

## Context
Envoy AI Gateway is a strong proxy layer, but all product logic (routing, shaping, sessions, budgets, ledger) would
still be Python, called over gRPC on every request.

## Decision
No Envoy. It would add a second system to operate and debug, assume Kubernetes, narrow the contributor pool, and solve a
performance problem we don't have. Merit Order runs behind whatever load balancer or ingress an organization already
uses. llm-d is supported inside your own cluster as a provisioner ([42](042-gpus-on-your-own-kubernetes.md)), not as an
Envoy plugin.

## Consequences
Revisit if large deployments ask for it: routing and shaping could be packaged as an Envoy external-processing service
without a rewrite.
