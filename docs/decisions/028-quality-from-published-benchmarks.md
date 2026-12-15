# 028. Quality scores come from published benchmarks, anchored to the best model

**Status:** Amended by [058](058-quality-scores-on-a-fixed-bar.md)

## Context
Our eval suite couldn't separate the strongest models: every Claude model passed the same 48 of 56 tasks. Published
suites, with hundreds of hard tasks run the same way for every model, do.

## Decision
By default the worker takes Epoch AI's data (CC BY 4.0, no key), which puts every model on one ability scale and every
benchmark on one difficulty scale. A score is a model's chance of solving a task as hard as the reference benchmark
(FrontierSWE), refined for coding by its coding results. The Artificial Analysis Intelligence Index is the alternative
source. `quality_override` always wins. A task type the source doesn't cover scores 0 ("unmeasured"), so `auto` doesn't
pick the model; requests naming it still work. Config scores apply only until live scores are first fetched, or with
`source: config`.

**Rejected:**
- A worst-to-best scale by default: adding a cheap model reshuffles everyone (kept as `scale: range`).
- Averaging raw scores across whatever benchmarks each model has: models tested only on easier ones scored too high.
- Whole-number scores: six models tied at 4.

## Consequences
**History:** the default scale was `best` (the best model is 5); since [58](058-quality-scores-on-a-fixed-bar.md) it is
`absolute`, a fixed bar.
