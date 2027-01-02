# 057. Codex CLI's tools on every backend: custom tools as one-string functions, hosted tools left out where there's no equivalent

**Status:** Amended by [104](104-extra-billed-items-need-price.md)

## Context
Codex CLI through the gateway kept only plain function tools when a turn went to Claude, Kimi or Qwen: namespaced tools,
`tool_search`, and custom tools (`apply_patch`, Code Mode's `exec`) vanished, and `additional_tools` items were read as
empty messages. Followed: OpenAI's Responses API reference and Codex CLI's source (`codex-rs`).

## Decision
- **Every callable tool becomes a function tool** (`formats/responses_tools.py`): a custom tool takes one string,
  `input`, with its grammar in the description; a namespaced tool is `namespace__name`; deferred tools are sent up
  front.
- **Calls go back as the client's items** (a private `TOOLS_KEY` maps functions to tools; no backend sees it), streamed
  as `response.custom_tool_call_input.delta`.
- **History is deterministic** (same bytes every turn), so caching holds.
- **A backend with `api: responses`** gets tools as they came, `additional_tools` merged into `tools`.
- **Hosted tools:** Claude gets live web search as its server tool (`web_search_20250305`; not on Bedrock). Everything
  else is left out and named in `x-meritorder-dropped-tools`, Codex's cached-only search included.
- **Routing** counts translated tools like any request's.

**Rejected:**
- Mapping cached-only search to live search: the user chose not to read live pages, and it costs $10 per 1,000 searches.
- Provider-specific Chat Completions search plugins: each is one provider's field.
- `web_search_20260209`: newer models only, not on Vertex AI.
- Passing Responses bodies through to OpenAI untranslated: compression, cache shaping and failover work on Chat
  Completions.

## Consequences
Revisit if Codex gives `apply_patch` to unknown models, or Chat Completions providers take tool grammars.
