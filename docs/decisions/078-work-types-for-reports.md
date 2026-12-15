# 078. Work types for reports: each task labeled once, by rules or a local embedding model

**Status:** Accepted\
**Related:** [005](005-harness-owns-the-conversation.md)

## Context
Organizations want spend by kind of work (bug fixes, tests, reviews, features), how hard tasks turn out, and what agents
did, cheaply and without keeping prompts.

## Decision
Each task is labeled once at its start (sessions.is_task_boundary), and every request carries `task`, `work`, `work_by`
and `work_did` tags; Reports → Work counts tasks. The rules (default) read the subagent type, a slash command, then the
wording, at no cost. The embedding classifier compares the prompt's embedding with each type's examples, waiting at most
300 ms; its default is Model2Vec's potion-base-32M on `meritorder embedder` (no GPU, nothing leaves the machine), and
any routed embedding model works. Optional labels from a cheap model (off by default, required monthly cap) measure
agreement and teach the embedding classifier. Teams can add types (`teams[].classification.types`).

**Rejected:**
- An LLM labeling every task: cost, latency, prompts sent elsewhere.
- Storing prompts to classify later: against [5](005-harness-owns-the-conversation.md).
- A local transformer in the gateway: the request path stays free of models.

## Consequences
On 29 test prompts the embedding classifier named 79% right, the rules 55%. Revisit if a type that matters agrees under
about 70%.
