# 088. Every endpoint is provider-neutral: one contract, declared capabilities

**Status:** Accepted

## Context
OCR shipped as Mistral's API with Mistral's options, and what each media model could take lived in adapter code. Merit
Order is a framework: no endpoint may depend on one provider.

## Decision
Each endpoint has one standard request and reply; the wire format is the API most clients send (OpenAI's, Mistral's for
OCR, Cohere's for rerank), with options whose meaning doesn't depend on the provider. `capabilities.py` declares per
kind and provider which options a model honors (`FEATURES`, `OPTIONS`); a model's `features` overrides. A route that
can't honor a requested option is skipped; with none left, a 400 names the option, provider and models that can. Nothing
is dropped. Provider-specific options go in `provider_options`, may only add, and naming a standard or gateway-set field
is refused by name. `/v1/capabilities`, `/v1/routes`, the Models page and the editor show features. OCR replies carry
normalized `bbox` (0 to 1) and optional `include_words`, from Mistral, Azure Document Intelligence or any chat model
that reads images and PDFs.

**Rejected:**
- A gateway-invented API: no client speaks it.
- Passing options through and letting providers fail: the caller can't tell which model would serve.
- Best effort with a warning: an incomplete reply looks complete.
