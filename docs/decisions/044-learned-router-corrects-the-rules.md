# 044. A learned router that corrects the rules' level from outcomes, opt-in, proven in shadow mode first

**Status:** Amended by [052](052-judged-labels-for-learned-router.md),
[061](061-tools-say-coding-wording-sets-level.md), [101](101-caller-share-of-training-capped.md)\
**Related:** [038](038-levels-from-the-work-not-length.md)

## Context
The level rules ([38](038-levels-from-the-work-not-length.md)) are visible word lists, but a listed word raises a task
whatever it's about, and hard work in other words isn't recognized. The gateway sees what happens after each answer.
Published routers (RouteLLM, Arch-Router, RouterBench, IRT-Router) and comparisons (RouterArena, LLMRouterBench, "The
Routing Plateau") find routers mostly learn which models are stronger overall.

## Decision
A learned model corrects the rules' level rather than replacing it. Difficulty = the rules' level plus feature weights,
trained as an item-response model: work of difficulty d sent to a model scoring q shows a failure signal with
probability sigmoid(slope × (d − q) + intercept). Features never hold text: hashed words and word pairs of the first and
last 2,000 characters (keyed, 65,536 buckets) and named facts (rules fired, tool count, size, depth, request class,
client). Labels are what follows an answer: the same request again, a raised `X-Route-Floor` or `X-Route-Hint: smart`, a
stopped answer, asking again in a new session, a refusal. Corrections average to zero. Six fits on different halves give
the confidence. Training is pure Python (`meritorder router train` or the worker); a model is used only if it beats the
rules on the newest fifth by more than twice the standard error. `routing.learned.mode`: off by default, `shadow`, or
`route` when confidence ≥ `min_confidence` (0.8). The rules decide when there's no model, it's stale (`max_age_days`,
rules changed), unsure, or failing. Inference is about 0.4 ms at p99.

**Rejected:**
- RouteLLM: needs preference pairs this traffic lacks, and an ML runtime.
- Arch-Router: a GPU model on the request path for what the rules already do.
- Embeddings with kNN: an ML runtime or prompts sent elsewhere, and embeddings invert to text.
- Per-model success rates: traffic covers only picked models.
- Diagonal Laplace confidence: overstated spread several times over.
- Training in the gateway: CPU-bound Python would hold up requests.

## Consequences
Revisit if the shadow report shows the rules failing more where the learned router disagrees, signals are too rare, or
the rules change so often models are mostly stale.

**History:** judged labels, first rejected, were built as [52](052-judged-labels-for-learned-router.md) on the terms set
here. [61](061-tools-say-coding-wording-sets-level.md) moved features to version 4 (retrain after upgrading).
[101](101-caller-share-of-training-capped.md) caps any caller's share of a training run.
