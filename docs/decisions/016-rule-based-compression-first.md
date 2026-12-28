# 016. Deterministic, rule-based compression first

**Status:** Accepted\
**Related:** [046](046-model-based-compression-llmlingua.md)

## Context
Compression must give identical output every turn or it breaks provider caching (and, on recent Claude models, edited
history can invalidate thinking).

## Decision
Deterministic rules: strip ANSI codes and trailing spaces, collapse blank and repeated lines, keep head and tail of huge
outputs, and the first failures between them. Never on the results of file-reading tools (`skip_tools`), which an agent edits from. No stored state, no ML
dependency.

## Consequences
A model-based compressor (LLMLingua-2) behind a content-hash cache came later:
[46](046-model-based-compression-llmlingua.md).
