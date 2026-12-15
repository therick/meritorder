# 007. SkyPilot for GPUs, provisioning as a plugin

**Status:** Amended by [042](042-gpus-on-your-own-kubernetes.md), [056](056-skypilot-plain-clusters-with-gate.md)

## Context
Merit Order needs to start GPUs across clouds, on spot, and on Kubernetes.

## Decision
SkyPilot handles how (multi-cloud placement, spot); our controller decides whether to run a model. Provisioning is a
plugin, so a Kubernetes-native option is another provisioner ([42](042-gpus-on-your-own-kubernetes.md)).

## Consequences
**History:** replicas were first scaled with SkyServe; since [56](056-skypilot-plain-clusters-with-gate.md) each replica
is a plain SkyPilot cluster.
