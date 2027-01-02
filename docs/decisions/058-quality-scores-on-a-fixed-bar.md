# 058. Quality scores on a fixed bar: a 5 is a fixed chance on the reference, not the best model you have

**Status:** Accepted

## Context
On the `best` scale a new frontier model lowered every other model's score, so the same request moved to dearer models
with each release (`tests/test_quality_drift.py`). Cost per success drifted the same way.

## Decision
`quality.scale: absolute` is the default: score = 5 × chance ÷ `quality.anchor`, clamped to 1–5. Default anchors are
Claude Fable 5.2's chances on November 12, 2026 (0.6994 coding, 0.7685 general), so no score changed on the day.
`apply_chances` reads a 5 as the anchor. Configs that set `best` or `range` keep them. Scores stored on another scale or
anchor are recomputed at config load (`config.live_section`).

**Rejected:**
- Epoch's ECI with fixed thresholds: equivalent, but a chance reads more plainly.
- Scores above 5: every check and the console assume 1–5.
- Re-anchoring each quarter: the drift again, slower.

## Consequences
Revisit if most traffic needs models above the anchor (raise it once, on purpose), or Epoch refits FrontierSWE.
