# 082. Moderation: OpenAI's free endpoint on each task's first prompt; beside the call in shadow, before routing to act

**Status:** Amended by [094](094-moderation-skipped-is-not-pass.md)

## Context
Teams serving people outside engineering want to know when prompts ask for harm, and to send those only to suitable
models, without a guard model in the request path.

## Decision
Per team, each new prompt a person wrote (never tool results) goes to OpenAI's `omni-moderation-latest` (free with an
OpenAI key). The check is tied to the text, not the task start. In shadow it runs beside the model call. To act (`route`
to `safe_models`, or `refuse`) routing waits at most `wait_ms` (800 ms), once per task. A failed or late check lets the
request through, tagged.

**Rejected:**
- Moderating every request or tool results: nothing new from a person, or others' words.
- A local classifier: no model in the request path.
- Refusing on a failed check: an OpenAI outage would stop every team.

## Consequences
**History:** checks were first tied to the task start, which let a prompt sent beside a tool result skip `refuse` and
`route`.
