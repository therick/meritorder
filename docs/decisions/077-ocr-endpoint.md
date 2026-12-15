# 077. OCR: Mistral's API, priced per page, routed like embeddings

**Status:** Amended by [088](088-provider-neutral-endpoint-contracts.md)

## Context
Teams wanted document text back through the gateway that keeps their keys, budgets and data policy, with boxes, tables
and confidence when asked.

## Decision
`POST /v1/ocr` with Mistral's OCR request and reply as the wire format (LiteLLM's `/ocr` follows it too), plus a
multipart upload and `Accept: text/markdown` for the plain case. OCR models are their own kind, routed like embeddings
(cheapest healthy backend of the named model, never another model), priced per page from LiteLLM's list, pages counted
before sending where possible. Agents use `meritorder ocr` from the shell; its output counts as untrusted.

**Rejected:**
- Tesseract in the gateway: a model in the request path, far behind.
- Fetching URLs in the gateway: SSRF; URLs go to the provider as they are.
- An MCP tool: the agent would write the file as base64 through its output.

## Consequences
Since [88](088-provider-neutral-endpoint-contracts.md), OCR runs on any provider with standard declared options. Revisit
for bulk OCR (Mistral's batch API) or self-hosted OCR models.
