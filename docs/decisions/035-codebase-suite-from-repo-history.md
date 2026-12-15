# 035. A codebase suite: real changes from this repository's history, graded by their own tests

**Status:** Accepted

## Context
On `frontier`, the strongest models pass nearly every hard coding task. Its tasks are self-contained; real coding is
finding where a change belongs in a large codebase and not breaking anything.

## Decision
Each task is a commit from Merit Order's history: the repository before it (6,000–17,000 lines, 50–630 tests), an issue
describing the behaviour and the names the tests use, file tools, and pytest in a sandbox. Grading follows SWE-bench:
the commit's added or changed tests must pass, and so must every test that passed before. Snapshots share file texts,
stored once.

**Rejected:**
- SWE-bench itself: public, in training data, and libraries rather than service code.
- The commit's tests alone: a change that breaks something else would pass.
- Issues from commit messages: they give the answer away.
- Counting the model's edits to `tests/`: weakening a test would pass it.
- Only small tasks, or one family's tools: they can't separate the top or favor one family.

## Consequences
**History:** the repository became public with release 0.0.1, so a strong result from a model trained after that may be
memory, not skill ([Evals](../guides/evals.md#the-codebase-suite)).
