# 122. A cheap model picks which lines of long output to keep, and never rewrites them

**Status:** Accepted\
**Related:** [005](005-harness-owns-the-conversation.md), [046](046-model-based-compression-llmlingua.md),
[116](116-compression-measured-by-a-holdout.md), [121](121-only-cut-what-saves-a-quarter.md)

## Context
The rules remove only what is noise for any task. In a log where no two lines are the same they remove nothing, or the
middle. Which lines matter depends on the task, and a model that costs a twentieth of the one doing the work can read both.

Measured on January 1, 2027 with a prototype, a scripted agent on Claude Sonnet 5.6, Claude Haiku 5.5 picking, and three
made-up tasks in a row (find a cause in logs, fix a program, add a feature). Every session, on both sides, got all three
right. Costs include the picker's.

| | Agent prints output in full (7 pairs) | Agent shortens its own output (9 pairs) |
|---|---|---|
| Cost per session | $0.179 against $0.299: 40% less (95%: 36% to 44%) | $0.122 against $0.137: 11% less (6% to 16%) |
| Tool output removed (the rules alone) | 51% (16%) | 15% (0%) |
| Turns | 9.3 against 9.4 | 10.1 against 9.6 |
| Picker, per session | $0.008, 8 seconds | under $0.001, 2 seconds |

## Decision
Opt-in per team (`compression.lines`, off by default, the model named by the team). The model gets the task, what the agent
just said, the command and the numbered output, and answers with line ranges. The agent gets those lines as printed.

- **Shell commands only, and never source files, documents or diffs.** The agent can get the rest back by printing those
  lines or with `MERITORDER_RAW=1`, and nothing it edits from is cut. Output that comes back the same after a cut stays whole.
- **Decided once per tool call** and stored as line numbers, as in [46](046-model-based-compression-llmlingua.md). Late, failed or
  unreadable answers leave the output whole for good. Cuts under a quarter aren't made ([121](121-only-cut-what-saves-a-quarter.md)).
- **Only when the served model's input price is at least 5 times the picker's.** The picker reads everything once; the cut
  saves a share of one cache write and of later reads. At a 15% cut and five later turns that breaks even near 4 times.
- **Each pick is a request of the team** through the usual pipeline, so budgets, allowed backends and data policy apply. It
  carries the session's id, so the [holdout](116-compression-measured-by-a-holdout.md) counts it, and it's recorded as
  negative savings. Not used under HIPAA.

**Rejected:**
- Paraphrasing or summarizing: a wrong word can't be told from the original, and the text would have to be stored
  ([5](005-harness-owns-the-conversation.md)).
- Choosing by the output alone, so that equal outputs share a choice: another task needs other lines.
- Web pages and MCP results: not measured, and the agent can't ask for some of their lines.
- Running it with LLMLingua-2: two models on one result.

## Consequences
A request with new long output waits for the pick, 1.4 seconds on average in the test and 5 at most by default. The tasks
were small and made up, and only Sonnet was tested as the main model; real sessions may save less.

The built version was then run live on the same tasks, every one done right. Printing in full, sessions cost 31% to 43% less
(three sessions against two). With the agent shortening its own output, two pairs came out 17% dearer and 2% cheaper, too few
to confirm the 11%. Claude Haiku 5.5 sometimes gave its reasons before the line numbers (4 answers in 48), which the first
version refused; it's now told not to, and ranges at the end of an answer are accepted: 110 of 110 real outputs got a usable one.

Revisit when a holdout on real
traffic has a verdict.
