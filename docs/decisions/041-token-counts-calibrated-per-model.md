# 041. Token counts: an estimate by content, calibrated per model from what replies report

**Status:** Accepted

## Context
Routing needs a prompt's size before it picks a model. Four characters a token ran low on code, quartered Chinese, and
counted a screenshot's base64 as tens of thousands of tokens.

## Decision
One estimate per request by what the text is made of (letters, digits, symbols, whitespace, case changes, multi-byte
characters), with images, PDFs and audio counted the way each provider counts them. Every reply's reported prompt size
corrects it: a running ratio per model, weighted by size, bounded, leaning on the model's family until it has replies.
The router counts in each candidate's tokens. Ratios survive reloads and restarts.

**Rejected:**
- Each provider's tokenizer: Claude's and Gemini's aren't available offline; counting APIs cost a round trip.
- `tiktoken`: a new dependency for one family; calibration gets close without it.
- Fixed ratios per vendor: tokenizers change with model versions.
- Learning from small prompts: mostly the provider's fixed text.
