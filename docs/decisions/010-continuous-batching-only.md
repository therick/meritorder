# 010. Continuous batching only; async batch APIs out of scope

**Status:** Superseded by [045](045-provider-batch-apis.md)

## Context
The product is for day-to-day interactive use; vLLM and SGLang batch concurrent requests on their own.

## Decision
Continuous batching only; provider batch APIs (about 50% off for work that can wait hours) were out of scope.

## Consequences
Superseded by [45](045-provider-batch-apis.md), which builds the provider batch APIs. Continuous batching on GPUs is
unchanged.
