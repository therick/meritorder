# 036. Gemini's native API behind Chat Completions; thought signatures ride on the tool calls

**Status:** Accepted

## Context
Gemini's OpenAI-compatible endpoints flatten thought summaries, cached tokens and why a reply was blocked (a safety or
recitation stop should be a refusal `auto` retries elsewhere).

## Decision
Gemini's native API is one more converter at the backend (`api: gemini`, like `api: responses`), so the rest of the
gateway still deals with two formats. Gemini 3+ rejects a function call returned without its thought signature, so the
signature rides on the tool call as `extra_content.google.thought_signature` (Google's own compatible field). A call
without one is sent with Google's documented bypass value. Thinking levels are fitted to each model so an effort never
fails a request.

**Rejected:**
- A third gateway format: every format branch would need a Gemini case.
- The signature in the tool call id: signatures run to kilobytes; providers cap ids.
- Signatures in Redis: state for a gain only on clients that drop the field.
- Thinking blocks for Anthropic clients: Claude rejects signatures it didn't make.

## Consequences
Revisit if the bypass value costs measurable quality for Claude Code on Gemini, or Google stops accepting it.
