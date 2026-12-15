# 102. A quality refresh never takes a score away

**Status:** Accepted

## Context
Epoch's data is a zip of CSVs; a renamed file or column parses as fewer models, not an error, so a refresh could leave
models unscored and `auto` would stop picking them.

## Decision
When a refresh would leave a still-configured model without a score it had (per task type), it keeps its last score and
how it was derived; others update. The status lists `held`, and a warning alert, "Quality scores held", names them at
most every six hours. A model removed from config is dropped; a change of source, scale, anchor or reference starts
afresh.

**Rejected:**
- Refusing the whole refresh: freezes every score.
- A time limit on the hold: dropping silently after a week is the failure this fixes.
- Detecting a broken feed by size: a threshold to tune.

## Consequences
The warning stays until someone sets `quality_override`, fixes `benchmark_name`, or removes the model.
