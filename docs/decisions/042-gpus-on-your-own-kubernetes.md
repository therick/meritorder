# 042. GPUs on your own Kubernetes cluster: KServe or llm-d, over plain HTTP, priced per node type

**Status:** Accepted\
**Related:** [039](039-gateway-picks-the-gpu-replica.md)

## Context
Teams on Kubernetes have GPU nodes they pay for anyway and want open models served there.

## Decision
`provisioner: kubernetes`, two ways to run vLLM. **KServe:** an `InferenceService` (`serving.kserve.io/v1beta1`) in
Standard mode with KServe's autoscaler off and `minReplicas` = `maxReplicas`; each pod's address is published so
gateways in the cluster keep sessions on their pod. **llm-d:** a Deployment of vLLM pods labelled for an `InferencePool`
the team installed; llm-d's endpoint picker routes by prefix cache, so the gateway's replica affinity
([39](039-gateway-picks-the-gpu-replica.md)) is off there unless set. Both run the same `vllm serve` as SkyPilot. The
controller calls the Kubernetes API with httpx and its own ServiceAccount (namespaced Role); gateways get no rights.
Prices are configured per node type and a replica pays its GPUs' share of the node. Quota refusals, image pull errors, a
missing Secret or a crash loop stop a start at once; waiting for a GPU node doesn't.

**Rejected:**
- KServe's `LLMInferenceService`: still `v1alpha1`, and brings routing pieces up per model.
- Creating the InferencePool and picker ourselves: more permissions and charts to keep in step.
- KServe's Hugging Face runtime: different paths and flags than every other deployment.
- The official Kubernetes client: large, for a handful of calls.
- KServe's or KEDA's autoscaler: scales on load, not on whether GPUs pay; two controllers would fight.
