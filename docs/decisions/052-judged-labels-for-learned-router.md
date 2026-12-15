# 052. Judged labels for the learned router: sampled in flight, replayed in the background, metered as the team's own

**Status:** Accepted\
**Related:** [005](005-harness-owns-the-conversation.md), [044](044-learned-router-corrects-the-rules.md)

## Context
The learned router's labels ([44](044-learned-router-corrects-the-rules.md)) are weak and one-sided: most answers get no
signal, and a missing signal isn't a success. A judge reading an answer next to a stronger model's says whether it was
good enough either way.

## Decision
Off by default, per team (`teams.<name>.judged_labels`), only while the learned router records. An admin sets the sample
rate (1%), the stronger model (`auto` at level 5), the judges (the evals' panel) and a monthly cap with no default. A
request is sampled while its prompt is in memory; the replay runs in the background and is dropped if it can't start
within `window_seconds`. Only the verdict is stored, on the `route_features` row. Replay and judging are requests of an
internal client (`judged-labels:<team>`) within the team's models and budgets, tagged `judged_label`, never savings,
never training rows. The judge is the first of the panel from neither answer's family, sees both answers in random
order, and says whether each was good enough. Verdicts are weighted by their agreement with outcome signals (Youden's
J). Before turning it on, the console shows the expected monthly cost (it can run three times higher) and wants an
explicit "I understand" above $1 a month; the worker alerts at 80% and 100% of the cap.

**Rejected:**
- Storing prompts to replay later: content at rest, against [5](005-harness-owns-the-conversation.md).
- A judge grading one answer alone: it misses mistakes it would make too.
- The preference as the label: preferring one doesn't mean the other failed.
- Two judges, or both orders: double cost for a weighted label.

## Consequences
Reports → Learned router shows labels, cost, agreement and order bias. Revisit if verdicts don't agree with what people
do (J near zero) or cost much more than estimated.
