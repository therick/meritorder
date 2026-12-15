# 061. Tools say the work is coding; the task's wording sets the level

**Status:** Accepted\
**Related:** [038](038-levels-from-the-work-not-length.md)

## Context
Any request with five tools or more (`agent_tools`) was level 4, so every task a coding agent did on `auto` was level 4
or 5, typo or redesign. A tool count says which client sent the request, not how hard the task is. Harness text
(CLAUDE.md in a system reminder, Codex's AGENTS.md) also leaked into the wording.

## Decision
- Tools (or code-like text) make a request `coding`, at `coding` (3). The wording of the last two prompts sets the
  level, hardest list winning: `hardest_words` (architecture, "design a/the", system design, proofs, codebase-wide
  refactors) → `hardest` (5); `hard_words` (race conditions, concurrency, security, migrations, performance, multi-file
  changes, symptoms like "under load" or flaky) raise by `hard_raise` (1) per distinct pattern, up to `hard_signals`
  (2); `simple_words` (tests, renames, typos, lint, docstrings, "explain", version bumps) → `simple` (2).
- A new prompt saying the last answer was wrong raises the task by `correction_raise` (1).
- Harness text is left out of the wording (`translate.person_text`): Claude Code's `<system-reminder>` blocks and
  command output, Codex's `<environment_context>` and AGENTS.md.
- `agent_by_tools: true` restores the old rule (off by default). The learned router still gets `rule:agent`.
- The level holds for the task, set at a boundary; a task harder than its wording goes up at the next boundary, never by
  length ([38](038-levels-from-the-work-not-length.md)). Feature version 4: retrain the learned router after upgrading.

Checked on the routing simulator (`scripts/routing_sim.py`, 2,000 tasks) before merging. An illustrative team of 10
developers (1,680 tasks a month): Opus 5.5 for everything $2,254, Sonnet 5.5 $1,127, Merit Order at the threshold $344,
with cost per success $335; under the old rule $1,047 and $1,072.

**Rejected:**
- A higher `agent_tools`: no count separates easy work from hard.
- A level from turns or edits so far: length by another name.
- A model call per task: costs more than many answers and adds latency.
- Raising mid-task on a fix loop: throws away the cache.
- Simple wording winning over hard: a level too low fails the task; too high only costs more.

## Consequences
Revisit if level-2 coding fails noticeably more than level 3, most tasks land at the default 3, or compaction summaries
keep raising tasks.
