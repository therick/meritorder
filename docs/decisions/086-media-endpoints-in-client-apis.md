# 086. Media endpoints, each in the API its clients speak, routed like embeddings

**Status:** Amended by [088](088-provider-neutral-endpoint-contracts.md),
[113](113-live-transcription-realtime-sessions.md)

## Context
Services need speech to text, OCR, rerank, images and speech, each with its own credentials, prices and data terms;
without the gateway they'd hold provider keys outside budgets and policy.

## Decision
One endpoint per kind in the API its clients already speak: OpenAI's for transcription (`/v1/audio/transcriptions`),
speech and images, Cohere's for rerank. A model has a kind (`transcription`, `speech`, `image`, `rerank`) and is routed
by the embeddings rule (never another model; cheapest healthy backend with fallback; the kind's name is its tier).
`media.py` holds the shared parts (key, team, data policy, budgets, worst-case limit, fallback, ledger, response cache).
Prices are in the provider's unit, from LiteLLM's list, kept in `units`. A provider whose API differs is translated at
the backend.

**Rejected:**
- Passing paths through unrouted: no fallback, budget or policy.
- One generic endpoint with `kind`: no client speaks it.
- Converting everything to tokens: providers don't bill that way.
- Fetching audio or images from URLs: the gateway never fetches what a caller points at.
