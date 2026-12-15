# 014. Open-weight catalog with prices from OpenRouter

**Status:** Accepted\
**Related:** [027](027-prices-are-live.md)

## Context
There are dozens of useful open-weight models (DeepSeek, GLM, Kimi, Qwen, MiniMax, MiMo, Mistral, Gemma, Nemotron, Muse,
gpt-oss) and their prices change often.

## Decision
`config/models-open.yaml` lists them with Hugging Face IDs (needed to self-host); the worker keeps prices, context
windows and output limits current from OpenRouter's public catalog ([27](027-prices-are-live.md)). A route with no known
price is never chosen by `auto`.

## Consequences
OpenRouter is one backend among many, not the system: it adds a fee, sends prompts through another company, and doesn't
count toward cloud commitments.
