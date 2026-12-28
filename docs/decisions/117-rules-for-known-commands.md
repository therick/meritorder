# 117. Rules for the output of known commands, read from the tool call

**Status:** Accepted\
**Related:** [016](016-rule-based-compression-first.md), [046](046-model-based-compression-llmlingua.md)

## Context
The general rules ([16](016-rule-based-compression-first.md)) find nothing to remove in 120 passing tests or one compiler
error reported 72 times: no two lines are the same. Tools such as rtk and tokrim shorten these well, on the developer's
machine, by knowing each command. The gateway sees the command too, in the tool call beside the result.

## Decision
Opt-in per team (`compression.commands`, on top of `compression.enabled`). When every part of a command is one we know,
runs of lines that only report a pass or a build step become a count, and diagnostics with the same message become one
line with every place (`commands.py`). A line must match a pattern in full to go; anything else stays. The output depends
only on the command and the text, so prompt caches hold. `MERITORDER_RAW=1` before a command turns every rule off for its
result: the way back to the full text, as the gateway stores none.

**Rejected:**
- A summary written for each tool: more removed, but a format we misread would lose something without a sign.
- Guessing the tool from the output: a log or a file that quotes a test run would be cut too.
- Keeping the full text for the agent to fetch: content in our stores, against [5](005-harness-owns-the-conversation.md).
- Bundling rtk: it has to run on the developer's machine.

## Consequences
77–95% off output full of passing tests or one repeated error; little off quiet output. An agent that wanted the list of
passing tests must run the command again. Whether agents do as well hasn't been measured, so it stays off by default.
Revisit when a [holdout](116-compression-measured-by-a-holdout.md) on real sessions shows it helps, or that agents often ask for the raw output.
