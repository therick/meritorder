# 109. Structured output is a chat model's declared capability, and a schema no model gives is refused

**Status:** Accepted

## Context
A request with a JSON schema could go to any model; one that ignores it answers in prose, one that refuses fails at the
provider.

## Decision
Each chat model has `structured_output`: `schema`, `json` or `none`, from OpenRouter's `supported_parameters` and
LiteLLM's `supports_response_schema`, or config; unset is unknown and never rules out. Under `auto` and tiers models
known not to give it are ruled out while one that may can run. A named model known not to give it, or a request no
allowed model may serve, gets a 400 naming the option and the models that can. Translation carries the schema to every
API (Claude's `output_config.format`, `response_format`, `text.format`, Gemini's `responseJsonSchema`); Claude gets a
closed schema where that's all it lacks, else the schema as an instruction. OpenRouter requests asking for it carry
`provider.require_parameters: true`.

**Rejected:**
- Sending a named model the request anyway: a reply without the schema looks complete.
- Per-route values: Claude platforms all take it; OpenRouter is handled by `require_parameters`.
- JSON mode as an empty schema for Claude: it could only write `{}`.
