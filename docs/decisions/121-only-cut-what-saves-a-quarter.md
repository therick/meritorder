# 121. A long result is cut only when that takes out at least a quarter of it

**Status:** Accepted\
**Related:** [016](016-rule-based-compression-first.md), [116](116-compression-measured-by-a-holdout.md), [117](117-rules-for-known-commands.md)

## Context
Anything over `max_chars` (24,000) lost its middle, however little that saved. An agent that sees the gap often reads what
was in it, and that turn sends the whole conversation again.

Measured on January 1, 2027 with a scripted agent, Claude Haiku 5.5 and made-up tasks, half the sessions uncompressed:

- **Finding a cause in logs of about 24,500 characters** (21 sessions a side; the agent told to print files whole, the
  line it needed put where the cut falls): each cut took out about 9%. Compressed sessions took 5.5 turns against 4.2
  and cost 21% more (95% interval: 9% to 31%).
- **Fixing a program with long test output** (16 a side): the rules for commands took out 36%. Cost 9% less (19% less to
  1% more).
- **The agent free to run what it liked** (18 a side): it shortened its own output with `tail` and `grep`, and the rules
  found almost nothing.
- Results were as good on both sides: 56 of 62 perfect on each.

Others found the same. GitHub's Copilot team [saw agents reopen what a filter had cut](https://github.blog/ai-and-ml/github-copilot/how-we-make-ai-coding-more-cost-efficient-without-sacrificing-task-quality/),
and now leaves `cat` and `git diff` alone and shortens test and build output only when that saves a lot. In
[a study of 2,848 Claude Code runs](https://arxiv.org/abs/2607.12161), taking out 38% of tool output made tasks cost
6.8% more.

## Decision
The cut to `max_chars` is made only when it takes out at least a quarter of the result (`MIN_CUT_SHARE`): from 32,000
characters at the default. Shorter results keep every line. The other rules are unchanged.

**Rejected:**
- Never cutting, as Copilot does for `cat`: results of 100,000 characters and more do reach the gateway, from MCP tools and
  agents that don't limit them. Worth another look if holdouts show that large cuts cost more too.
- The same bar for the rules for commands: nothing measured shows they cost turns.
- A setting: `max_chars` already moves the point where it starts.

## Consequences
The same log task again: nothing was cut, and both sides took 4.2 turns (5 a side). Claude Code limits a command's output
to 30,000 characters, so at the default this cut no longer touches it. A cut of more than a quarter isn't shown to pay: in
20 sessions with logs twice as long, only 3 were cut. A session under way during the upgrade may miss its cache once.
