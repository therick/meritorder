# 120. Moving a warm 5-minute Claude cache to an hour is priced as a full rewrite

**Status:** Accepted\
**Related:** [053](053-claude-one-hour-cache.md), [060](060-one-hour-cache-credited-for-pauses.md), [119](119-the-cheaper-cache-lifetime.md)

## Context
The gateway asked for 5 minutes on a session's first turn and an hour from its second, assuming the second read what the
first wrote. It doesn't. Measured on December 30, 2026 with 6,300-token prompts on Bedrock (Sonnet 5.6, Haiku 5.5, Opus
5.5), and on Anthropic and Vertex AI through OpenRouter (Haiku 5.5): every turn that went from a 5-minute marker to an
hour's read nothing and wrote the whole prompt again, at 2x input. Going from an hour to 5 minutes read the cache as
usual (Bedrock and Anthropic). A 35,000-token Sonnet session's second turn cost $0.142.

## Decision
A session records which of its caches were written for an hour. `Router.lifetime` still prices a backend both ways and
takes the cheaper, but counts the hour as a full rewrite unless the warm cache is an hour's already. The first turn gets
5 minutes, since it may be the only one. The routing simulator bills it the same way.

At one pause in ten and 2,000 new tokens a turn, a warm 100,000-token Sonnet session moves to an hour at about 20 turns.
One whose cache ran out, and is rebuilt anyway, does from about 9.

**Rejected:**
- An hour from the first turn: a one-off request pays 2x for a cache nobody reads.
- Never an hour: a long session that pauses would keep paying for rebuilds.

## Consequences
Most sessions stay on 5 minutes, and a new session is priced alike on every backend with the same list price. Sessions
saved before this have no record, so they count as 5-minute caches. A client's own markers are left alone.
