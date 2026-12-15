# 093. An embedding tier stays on the model it first resolved to

**Status:** Accepted

## Context
The default `embed` tier was the cheapest priced embedding model, recomputed at every load, so a price refresh could
silently switch models whose vectors don't compare.

## Decision
The worker records what each embedding tier without a `model` first resolves to (`tier_pins`, kept with stored prices),
and the tier stays there while that model is configured. When the cheapest differs, or the pinned model's backends are
off, an alert names `tiers.<name>.model` as the way to move it. `meritorder prices` does the same in the prices file.

**Rejected:**
- Requiring `model` on embedding tiers: a config that stops loading is worse.
- Pinning in the config document: the gateway would rewrite the operator's file.
- Failing over to the next cheapest: the silent switch again.
